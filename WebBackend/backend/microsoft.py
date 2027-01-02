# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Microsoft sign-in and the Xbox Live -> Minecraft token exchange.

The normal path is OAuth 2.0 Authorization Code with PKCE (S256) against an
approved Microsoft app (`MS_CLIENT_ID`, optional secret, tenant and redirect
URI). The backend builds the browser URL, stores only the hashed OAuth state
and an encrypted verifier, and exchanges the one-time code on the callback.

The legacy fallback uses Botcraft's public client id with the device-code flow.
It needs no Azure app or redirect URI, but it is phishable and is allowed only
for private self-hosting behind `MS_ALLOW_BOTCRAFT_CLIENT_ID=true`. Refresh
tokens from that client are refreshed on login.live.com.

Nothing in this module logs or includes a token, code or verifier in an
exception message.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from .config import BOTCRAFT_CLIENT_ID

PUBLIC_CLIENT_ID = BOTCRAFT_CLIENT_ID
AUTHORITY_HOST = "https://login.microsoftonline.com"
DEVICE_CODE_URL = AUTHORITY_HOST + "/consumers/oauth2/v2.0/devicecode"
TOKEN_URL = AUTHORITY_HOST + "/consumers/oauth2/v2.0/token"
LIVE_REFRESH_URL = "https://login.live.com/oauth20_token.srf"
DEFAULT_SCOPE = "XboxLive.signin offline_access"
DEFAULT_VERIFICATION_URI = "https://www.microsoft.com/link"

XBL_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
MC_LOGIN_URL = "https://api.minecraftservices.com/authentication/login_with_xbox"
MC_PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"

XSTS_ERRORS = {
    2148916233: "this Microsoft account has no Xbox profile; create one at https://xbox.com",
    2148916235: "Xbox Live is not available in this account's country",
    2148916236: "this account needs adult verification",
    2148916237: "this account needs adult verification",
    2148916238: "this is a child account; add it to a Microsoft family first",
}


class AuthError(RuntimeError):
    """An authentication failure with a message safe to show to the end user."""


class InvalidGrant(AuthError):
    """The refresh token is expired or revoked: the user must sign in again."""


@dataclass(frozen=True)
class DeviceCode:
    device_code: str
    user_code: str
    verification_uri: str
    message: str
    expires_in: int
    interval: int


@dataclass(frozen=True)
class MsaToken:
    access_token: str
    refresh_token: str
    expires_in: int
    # "pkce": approved app token, refreshed on the v2 tenant endpoint.
    # "v1": legacy Botcraft public client token, refreshed on login.live.com.
    source: str = "v1"


@dataclass(frozen=True)
class MinecraftProfile:
    mc_token: str
    expires_in: int
    uuid: str
    name: str


def _short(value: object, limit: int = 300) -> str:
    text = str(value).replace("\n", " ").strip()
    return text[:limit]


def pkce_challenge(verifier: str) -> str:
    """S256 code challenge for a PKCE verifier."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class MicrosoftAuth:
    def __init__(
        self,
        *,
        client_id: str = "",
        client_secret: str = "",
        tenant: str = "consumers",
        redirect_uri: str = "",
        scope: str = DEFAULT_SCOPE,
        legacy_device: bool = False,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.tenant = tenant or "consumers"
        self.redirect_uri = redirect_uri
        self.scope = scope
        self.legacy_device = legacy_device or not client_id
        self._http = http or httpx.AsyncClient(timeout=30.0)

    @property
    def authority(self) -> str:
        return f"{AUTHORITY_HOST}/{self.tenant}/oauth2/v2.0"

    @property
    def token_url(self) -> str:
        return self.authority + "/token"

    def build_authorization_url(
        self, *, state: str, code_challenge: str, redirect_uri: str
    ) -> str:
        if not self.client_id or self.legacy_device:
            raise AuthError("this server is not configured for browser sign-in")
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": self.scope,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return self.authority + "/authorize?" + urlencode(params)

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str | None = None
    ) -> MsaToken:
        """Exchange a one-time authorization code and PKCE verifier for tokens."""
        data = {
            "client_id": self.client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri or self.redirect_uri,
            "code_verifier": code_verifier,
            "scope": self.scope,
        }
        if self.client_secret:
            data["client_secret"] = self.client_secret
        body = await self._post_form(self.token_url, data)
        error = body.get("error")
        if error:
            if error == "invalid_grant":
                raise AuthError(
                    "the Microsoft sign-in expired or was already used; start again"
                )
            raise AuthError(
                f"Microsoft sign-in failed: {error}: {_short(body.get('error_description', ''))}"
            )
        return self._msa_from_response(body, source="pkce")

    async def request_device_code(self) -> DeviceCode:
        """Ask Microsoft for a device code (legacy Botcraft public app only)."""
        body = await self._post_form(
            DEVICE_CODE_URL, {"client_id": PUBLIC_CLIENT_ID, "scope": self.scope}
        )
        device_code = body.get("device_code")
        if not device_code:
            raise AuthError("Microsoft returned no device code: " + _short(body))
        return DeviceCode(
            device_code=str(device_code),
            user_code=str(body.get("user_code") or ""),
            verification_uri=str(body.get("verification_uri") or DEFAULT_VERIFICATION_URI),
            message=str(body.get("message") or ""),
            expires_in=int(body.get("expires_in") or 900),
            interval=max(1, int(body.get("interval") or 5)),
        )

    async def poll_device_code(self, device_code: str) -> MsaToken | None:
        """Check a pending legacy device sign-in.

        Returns None while the user has not finished signing in yet. Raises
        AuthError when the code expired, was declined or another error occurred.
        """
        data = {
            "client_id": PUBLIC_CLIENT_ID,
            "scope": self.scope,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
        }
        body = await self._post_form(TOKEN_URL, data)
        error = body.get("error")
        if error in {"authorization_pending", "slow_down"}:
            return None
        if error == "expired_token":
            raise AuthError("the Microsoft sign-in expired; start again")
        if error in {"authorization_declined", "access_denied"}:
            raise AuthError("the Microsoft sign-in was declined")
        if error == "bad_verification_code":
            raise AuthError("the Microsoft sign-in code is not valid; start again")
        return self._msa_from_response(body, source="v1")

    async def refresh(self, refresh_token: str, source: str = "v1") -> MsaToken:
        """Refresh a stored MSA token using the client that issued it."""
        if source == "pkce":
            if not self.client_id or self.legacy_device:
                raise InvalidGrant(
                    "this server no longer has the Microsoft app that issued this sign-in; "
                    "the account has to sign in again"
                )
            data = {
                "client_id": self.client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": self.scope,
            }
            if self.client_secret:
                data["client_secret"] = self.client_secret
            body = await self._post_form(self.token_url, data)
            return self._msa_from_response(body, source="pkce")

        data = {
            "client_id": PUBLIC_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "redirect_uri": "https://login.microsoftonline.com/common/oauth2/nativeclient",
        }
        body = await self._post_form(LIVE_REFRESH_URL, data)
        return self._msa_from_response(body, source="v1")

    def _msa_from_response(self, body: dict, source: str) -> MsaToken:
        error = body.get("error")
        if error:
            description = body.get("error_description", "")
            if error == "invalid_grant":
                raise InvalidGrant(
                    "Microsoft rejected the stored sign-in (expired or revoked); "
                    "the account has to sign in again"
                )
            raise AuthError(f"Microsoft sign-in failed: {error}: {_short(description)}")
        access_token = body.get("access_token")
        if not access_token:
            raise AuthError("Microsoft returned no access token")
        return MsaToken(
            access_token=access_token,
            refresh_token=body.get("refresh_token", ""),
            expires_in=int(body.get("expires_in", 3600)),
            source=source,
        )

    async def minecraft_profile(self, msa_access_token: str) -> MinecraftProfile:
        """Exchange an MSA token for a Minecraft token and read the player profile."""
        body = await self._post_json(
            XBL_URL,
            {
                "Properties": {
                    "AuthMethod": "RPS",
                    "SiteName": "user.auth.xboxlive.com",
                    "RpsTicket": "d=" + msa_access_token,
                },
                "RelyingParty": "http://auth.xboxlive.com",
                "TokenType": "JWT",
            },
        )
        xbl_token = body.get("Token")
        if not xbl_token:
            raise AuthError(f"Xbox Live authentication failed: {_short(body)}")

        body = await self._post_json(
            XSTS_URL,
            {
                "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl_token]},
                "RelyingParty": "rp://api.minecraftservices.com/",
                "TokenType": "JWT",
            },
            allow_401_details=True,
        )
        if body.get("_status") == 401:
            xerr = body.get("XErr")
            raise AuthError("XSTS authorization failed: " + XSTS_ERRORS.get(xerr, _short(body)))
        xsts_token = body.get("Token")
        if not xsts_token:
            raise AuthError(f"XSTS authorization failed: {_short(body)}")
        try:
            user_hash = body["DisplayClaims"]["xui"][0]["uhs"]
        except (KeyError, IndexError, TypeError) as error:
            raise AuthError("XSTS response had no user hash") from error

        body = await self._post_json(
            MC_LOGIN_URL, {"identityToken": f"XBL3.0 x={user_hash};{xsts_token}"}
        )
        mc_token = body.get("access_token")
        if not mc_token:
            if "invalid app registration" in str(body.get("errorMessage", "")).lower():
                raise AuthError(
                    "Mojang has not enabled this server's Microsoft app (MS_CLIENT_ID) "
                    "for Minecraft sign-in yet"
                )
            raise AuthError(f"Minecraft login failed: {_short(body)}")
        expires_in = int(body.get("expires_in", 86400))

        profile = await self._get_json(MC_PROFILE_URL, mc_token)
        if not profile.get("name"):
            raise AuthError(
                "This account does not own Minecraft: "
                + _short(profile.get("errorMessage", profile))
            )

        return MinecraftProfile(
            mc_token=mc_token,
            expires_in=expires_in,
            uuid=str(profile.get("id", "")),
            name=str(profile["name"]),
        )

    async def _post_form(self, url: str, data: dict) -> dict:
        try:
            response = await self._http.post(
                url, data=data, headers={"Accept": "application/json"}
            )
        except httpx.HTTPError as error:
            raise AuthError(f"cannot reach Microsoft: {error}") from error
        return self._json(response)

    async def _post_json(self, url: str, payload: dict, allow_401_details: bool = False) -> dict:
        try:
            response = await self._http.post(
                url,
                content=json.dumps(payload),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except httpx.HTTPError as error:
            raise AuthError(f"cannot reach Xbox services: {error}") from error
        body = self._json(response, allow_error_body=allow_401_details)
        if allow_401_details and response.status_code == 401:
            body["_status"] = 401
        return body

    async def _get_json(self, url: str, bearer: str) -> dict:
        try:
            response = await self._http.get(
                url, headers={"Authorization": "Bearer " + bearer, "Accept": "application/json"}
            )
        except httpx.HTTPError as error:
            raise AuthError(f"cannot reach Minecraft services: {error}") from error
        if response.status_code == 401:
            raise AuthError("Minecraft rejected the access token")
        return self._json(response)

    @staticmethod
    def _json(response: httpx.Response, allow_error_body: bool = False) -> dict:
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if response.status_code >= 400 and not allow_error_body:
            code = body.get("error") if isinstance(body, dict) else None
            if code:
                # The OAuth error payload is useful; make sure no request
                # parameters (which could contain codes or verifiers) are echoed.
                return body
            raise AuthError(
                f"service returned HTTP {response.status_code}: {_short(response.text)}"
            )
        if not isinstance(body, dict):
            raise AuthError("unexpected non-object response from Microsoft")
        return body

    async def aclose(self) -> None:
        await self._http.aclose()
