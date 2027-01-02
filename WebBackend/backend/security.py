# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Token encryption, opaque session tokens and small request-rate limiting."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from collections import defaultdict, deque

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_VERSION = b"\x01"
_NONCE_SIZE = 12

# scrypt parameters for website passwords. N=2^14 needs 16 MiB per hash; that
# is intentionally slow for guessing and still fine for interactive logins.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024


class DecryptionError(RuntimeError):
    """Stored ciphertext is corrupt or was encrypted for a different record."""


def new_token(nbytes: int = 32) -> str:
    """URL-safe random token; this is what goes into cookies."""
    return base64.urlsafe_b64encode(os.urandom(nbytes)).rstrip(b"=").decode()


def token_hash(token: str) -> str:
    """Hash stored in the database, so a DB leak cannot be replayed as a session."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str) -> str:
    """Return a self-describing scrypt hash: scrypt$N$r$p$salt$digest."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _b64(salt), _b64(digest)
    )


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time password check. Malformed hashes fail closed."""
    try:
        scheme, n_raw, r_raw, p_raw, salt_raw, digest_raw = encoded.split("$", 5)
        if scheme != "scrypt":
            return False
        n, r, p = int(n_raw), int(r_raw), int(p_raw)
        if not (2**12 <= n <= 2**18 and 1 <= r <= 16 and 1 <= p <= 4):
            return False
        salt = base64.b64decode(salt_raw, validate=True)
        expected = base64.b64decode(digest_raw, validate=True)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError, binascii.Error):
        return False
    return hmac.compare_digest(candidate, expected)


# Verifying against this for unknown users keeps the response time similar to
# a wrong password, which makes account enumeration by timing much harder.
DUMMY_PASSWORD_HASH = hash_password("dummy-password-not-used")


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


class SecretBox:
    """AES-256-GCM for refresh and Minecraft tokens at rest.

    `aad` binds a ciphertext to one row (the account id), so swapping two
    encrypted values in the database makes decryption fail instead of silently
    authenticating the wrong account.
    """

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("SecretBox key must be 32 bytes")
        self._aead = AESGCM(key)

    def seal(self, plaintext: str, aad: str) -> bytes:
        nonce = os.urandom(_NONCE_SIZE)
        ciphertext = self._aead.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
        return _VERSION + nonce + ciphertext

    def unseal(self, blob: bytes, aad: str) -> str:
        if len(blob) <= len(_VERSION) + _NONCE_SIZE or not blob.startswith(_VERSION):
            raise DecryptionError("stored secret has an unknown format")
        nonce = blob[1 : 1 + _NONCE_SIZE]
        ciphertext = blob[1 + _NONCE_SIZE :]
        try:
            plaintext = self._aead.decrypt(nonce, ciphertext, aad.encode("utf-8"))
        except InvalidTag as error:
            raise DecryptionError("stored secret could not be authenticated") from error
        return plaintext.decode("utf-8")


class RateLimiter:
    """In-process sliding window. Good enough for one backend process."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_s: int = 600) -> bool:
        if self.count(key, window_s) >= limit:
            return False
        self.hit(key)
        return True

    def count(self, key: str, window_s: int = 600) -> int:
        """Hits in the window, without adding one."""
        hits = self._hits.get(key)
        if hits is None:
            return 0
        now = time.monotonic()
        while hits and now - hits[0] > window_s:
            hits.popleft()
        if not hits:
            del self._hits[key]
        return len(hits)

    def hit(self, key: str) -> None:
        self._hits[key].append(time.monotonic())

    def clear(self, key: str) -> None:
        self._hits.pop(key, None)
