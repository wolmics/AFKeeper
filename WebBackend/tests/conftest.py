# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import plans  # noqa: E402
from backend.config import Config  # noqa: E402
from backend.main import create_app  # noqa: E402
from backend.microsoft import (  # noqa: E402
    AuthError,
    DeviceCode,
    InvalidGrant,
    MinecraftProfile,
    MsaToken,
    pkce_challenge,
)

ORIGIN = {"Origin": "http://frontend.test"}
ADMIN_NAME = "admin"
ADMIN_PASSWORD = "correct horse battery staple"
SETUP_TOKEN = "test-setup-token"
USER_PASSWORD = "player-password-123"

PROFILES = {
    "code-alice": ("uuid-alice", "Alice"),
    "code-bob": ("uuid-bob", "Bob"),
    "refreshed-alice": ("uuid-alice", "Alice"),
    "refreshed-bob": ("uuid-bob", "Bob"),
}


class FakeMicrosoft:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.refresh_sources: list[str] = []
        # Which test identity the next flow signs in as.
        self.identity = "code-alice"
        self.challenges: dict[str, str] = {}
        self.exchange_redirects: list[str | None] = []

    def build_authorization_url(
        self, *, state: str, code_challenge: str, redirect_uri: str
    ) -> str:
        self.calls.append("authorize")
        self.challenges[self.identity] = code_challenge
        return "https://login.microsoftonline.example/authorize?" + urlencode({
            "client_id": "test-client-id",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "redirect_uri": redirect_uri,
        })

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str | None = None
    ) -> MsaToken:
        self.calls.append("exchange")
        self.exchange_redirects.append(redirect_uri)
        identity = code.removeprefix("code:")
        if self.challenges.get(identity) != pkce_challenge(code_verifier):
            raise AuthError("PKCE verification failed")
        if identity not in PROFILES:
            raise AuthError("unknown test authorization code")
        return MsaToken(
            access_token=identity,
            refresh_token="rt:" + identity,
            expires_in=3600,
            source="pkce",
        )

    async def request_device_code(self) -> DeviceCode:
        self.calls.append("device_code")
        return DeviceCode(
            device_code="dev:" + self.identity,
            user_code="TEST-CODE",
            verification_uri="https://www.microsoft.com/link",
            message="To sign in, open the link and enter the code.",
            expires_in=900,
            interval=1,
        )

    async def poll_device_code(self, device_code: str) -> MsaToken | None:
        self.calls.append("poll")
        identity = device_code.removeprefix("dev:")
        if identity.startswith("pending"):
            return None
        if identity not in PROFILES:
            raise AuthError("unknown test device code")
        return MsaToken(
            access_token=identity,
            refresh_token="rt:" + identity,
            expires_in=3600,
            source="v1",
        )

    async def minecraft_profile(self, access_token: str) -> MinecraftProfile:
        if access_token not in PROFILES:
            raise AuthError("unknown test access token")
        uuid, name = PROFILES[access_token]
        return MinecraftProfile(
            mc_token="mc:" + access_token,
            expires_in=86400,
            uuid=uuid,
            name=name,
        )

    async def refresh(self, refresh_token: str, source: str = "v1") -> MsaToken:
        self.calls.append("refresh")
        self.refresh_sources.append(source)
        if refresh_token == "rt:revoked":
            raise InvalidGrant("sign-in expired")
        code = refresh_token.removeprefix("rt:")
        if code not in PROFILES:
            raise AuthError("unknown test refresh token")
        return MsaToken(
            access_token="refreshed-" + code.removeprefix("code-"),
            refresh_token="rt2:" + code,
            expires_in=3600,
            source="pkce" if source == "pkce" else "v1",
        )

    async def aclose(self) -> None:
        pass


class FakeBotServer:
    def __init__(self) -> None:
        self.connected = True
        self.features = {"low-health-disconnect"}
        self.mc_version = "26.2"
        self.capabilities = {
            kind: plans.capabilities_for(kind) for kind in plans.KINDS
        }
        self.snapshot: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.fail_next: str | None = None

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    async def request(
        self, message_type: str, bot_id: str | None, data=None, timeout=None, login_id=None
    ) -> dict:
        self.requests.append((message_type, bot_id, data or {}))
        if self.fail_next:
            message, self.fail_next = self.fail_next, None
            return {"reply_to": "x", "ok": False, "error": message}
        if message_type == "bot.start":
            self.snapshot[bot_id] = {
                "bot_id": bot_id,
                "kind": data["kind"],
                "mc_version": self.mc_version,
                "capabilities": plans.capabilities_for(data["kind"]),
                "host": data["host"],
                "port": data["port"],
                "state": "connecting",
            }
        elif message_type == "bot.stop":
            self.snapshot.pop(bot_id, None)
        return {"reply_to": "x", "ok": True}


@pytest.fixture
def fake_microsoft() -> FakeMicrosoft:
    return FakeMicrosoft()


@pytest.fixture
def fake_botserver() -> FakeBotServer:
    return FakeBotServer()


def generous_registration(monkeypatch) -> None:
    """Let people who register in a test have as much as an admin."""
    monkeypatch.setattr(plans, "DEFAULT_LIMITS", plans.ADMIN_LIMITS)


@pytest.fixture
def app(monkeypatch, tmp_path, fake_microsoft, fake_botserver):
    config = Config(
        env="test",
        public_url="http://testserver",
        frontend_url="http://frontend.test",
        db_path=str(tmp_path / "test.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="bot-token",
        cookie_secure=False,
        allowed_origins=("http://frontend.test",),
        auth_start_rate_limit=10_000,
        password_change_rate_limit=10_000,
        supervisor_interval_s=3600,
        ms_client_id="test-client-id",
        ms_redirect_uri="http://testserver/api/auth/microsoft/callback",
        registration_enabled=True,
        admin_setup_token=SETUP_TOKEN,
    )
    generous_registration(monkeypatch)
    return create_app(config, microsoft=fake_microsoft, botserver=fake_botserver)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def start_microsoft(client: TestClient, mode: str = "link", identity: str | None = None) -> dict:
    """Start linking; `identity` picks who signs in at Microsoft.

    Signs in a website user first when the browser has none.
    """
    if identity is not None:
        client.app.state.microsoft.identity = identity
        if client.get("/api/me").status_code == 401:
            sign_up(client, identity)
    start = client.post("/api/auth/microsoft/start", json={"mode": mode})
    assert start.status_code == 200, start.text
    return start.json()


def callback_state(flow: dict) -> str:
    query = parse_qs(urlparse(flow["authorization_url"]).query)
    return query["state"][0]


def callback(client: TestClient, flow: dict, identity: str | None = None, **params):
    """Call the PKCE callback for a flow; returns the raw response."""
    who = identity if identity is not None else client.app.state.microsoft.identity
    query = {"state": callback_state(flow), "code": "code:" + who}
    query.update(params)
    return client.get(
        "/api/auth/microsoft/callback", params=query, follow_redirects=False
    )


def complete_microsoft(
    client: TestClient, flow: dict, identity: str | None = None
) -> dict:
    """Finish a started flow the way its browser would; returns the polled flow."""
    if flow.get("auth_mode") == "device":
        done = client.get(f"/api/auth/microsoft/{flow['flow_id']}")
        assert done.status_code == 200, done.text
        return done.json()
    response = callback(client, flow, identity)
    assert response.status_code in {302, 303, 307}, response.text
    assert f"ms_flow={flow['flow_id']}" in response.headers["location"], response.headers["location"]
    done = client.get(f"/api/auth/microsoft/{flow['flow_id']}")
    assert done.status_code == 200, done.text
    return done.json()


def sign_up(client: TestClient, code: str) -> None:
    """Sign in the website user of a test identity, registering it first."""
    payload = {"username": f"{code}", "password": USER_PASSWORD}
    response = client.post("/api/auth/register", json=payload)
    if response.status_code == 409:
        response = client.post("/api/auth/login", json=payload)
    assert response.status_code == 200, response.text


def login(client: TestClient, code: str) -> dict:
    """Sign in and link a Minecraft account like the browser would."""
    sign_up(client, code)
    flow = start_microsoft(client, identity=code)
    done = complete_microsoft(client, flow, code)
    assert done["status"] == "complete", done
    return done


def setup_admin(
    client: TestClient,
    username: str = ADMIN_NAME,
    password: str = ADMIN_PASSWORD,
    setup_token: str = SETUP_TOKEN,
    ) -> dict:
    response = client.post(
        "/api/auth/setup",
        json={
            "username": username,
            "password": password,
            "setup_token": setup_token,
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def sign_in(
    client: TestClient, username: str = ADMIN_NAME, password: str = ADMIN_PASSWORD
) -> dict:
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def create_invited(client: TestClient, username: str, **fields) -> dict:
    response = client.post(
        "/api/admin/users",
        json={"username": username, "max_accounts": 3, "max_bots": 3, "max_smart_bots": 0, **fields},
        headers=ORIGIN,
    )
    assert response.status_code == 201, response.text
    return response.json()


def token_from_url(url: str, param: str = "invite") -> str:
    values = parse_qs(urlparse(url).query).get(param)
    assert values, f"no {param} token in {url!r}"
    return values[0]


def accept_link(client: TestClient, url: str, password: str = USER_PASSWORD) -> dict:
    param = "reset" if "reset=" in url else "invite"
    token = token_from_url(url, param)
    response = client.post(
        f"/api/auth/invites/{token}",
        json={"password": password},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def session_token(client: TestClient) -> str:
    token = client.cookies.get("bs_session")
    assert token
    return token
