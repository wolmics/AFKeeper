# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import asyncio

import pytest

from backend.accounts import ensure_mc_token
from backend.db import Database, now
from backend.errors import ReauthRequired
from backend.microsoft import InvalidGrant
from backend.security import DecryptionError, SecretBox, token_hash


def test_secretbox_roundtrip_and_aad_binding():
    box = SecretBox(b"k" * 32)
    blob = box.seal("refresh-token", "acc_1")
    assert blob != b"refresh-token"
    assert box.unseal(blob, "acc_1") == "refresh-token"

    with pytest.raises(DecryptionError):
        box.unseal(blob, "acc_2")


def test_secretbox_wrong_key_fails():
    blob = SecretBox(b"a" * 32).seal("secret", "acc")
    with pytest.raises(DecryptionError):
        SecretBox(b"b" * 32).unseal(blob, "acc")


def test_token_hash_is_stable_and_not_the_token():
    token = "abc123"
    assert token_hash(token) == token_hash(token)
    assert token_hash(token) != token
    assert len(token_hash(token)) == 64


def make_db(path, refresh_token="rt:code-alice", expires_in=-10):
    db = Database(str(path))
    db.init()
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO users(id, created_at) VALUES('usr_1', ?)", (now(),)
        )
        connection.execute(
            """
            INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token,
                token_source, mc_token, mc_token_expires_at, created_at, updated_at)
            VALUES('acc_1', 'usr_1', 'uuid-alice', 'Alice', ?, 'v1', ?, ?, ?, ?)
            """,
            (
                SecretBox(b"k" * 32).seal(refresh_token, "acc_1"),
                SecretBox(b"k" * 32).seal("mc:old", "acc_1"),
                now() + expires_in,
                now(),
                now(),
            ),
        )
    return db


def test_ensure_mc_token_refreshes_and_rotates_refresh_token(tmp_path, fake_microsoft):
    db = make_db(tmp_path / "t.db")
    box = SecretBox(b"k" * 32)

    token = asyncio.run(
        ensure_mc_token(db, box, fake_microsoft, "acc_1", margin_s=600)
    )
    assert token == "mc:refreshed-alice"
    assert "refresh" in fake_microsoft.calls

    with db.connect() as connection:
        row = connection.execute("SELECT * FROM accounts WHERE id = 'acc_1'").fetchone()
    assert box.unseal(row["refresh_token"], "acc_1") == "rt2:code-alice"
    assert row["mc_token_expires_at"] > now()


def test_invalid_grant_marks_account_for_reauth(tmp_path, fake_microsoft):
    db = make_db(tmp_path / "t.db", refresh_token="rt:revoked")
    box = SecretBox(b"k" * 32)

    with pytest.raises(ReauthRequired):
        asyncio.run(ensure_mc_token(db, box, fake_microsoft, "acc_1"))

    with db.connect() as connection:
        row = connection.execute("SELECT * FROM accounts WHERE id = 'acc_1'").fetchone()
    assert row["reauth_required"] == 1

    # And the API refuses to start a bot until the user signs in again.
    with pytest.raises(ReauthRequired):
        asyncio.run(ensure_mc_token(db, box, fake_microsoft, "acc_1"))


def test_valid_cached_token_is_not_refreshed(tmp_path, fake_microsoft):
    db = make_db(tmp_path / "t.db", refresh_token="rt:code-alice", expires_in=3600)
    box = SecretBox(b"k" * 32)

    token = asyncio.run(ensure_mc_token(db, box, fake_microsoft, "acc_1"))
    assert token == "mc:old"
    assert fake_microsoft.calls == []
