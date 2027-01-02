# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Microsoft sign-in security tests for the step 5 auth service."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import Config
from backend.main import create_app
from backend.microsoft import (
    PUBLIC_CLIENT_ID,
    AuthError,
    InvalidGrant,
    MicrosoftAuth,
    pkce_challenge,
)
from backend.security import SecretBox, token_hash
from conftest import (
    ORIGIN,
    callback,
    callback_state,
    complete_microsoft,
    session_token,
    sign_up,
    start_microsoft,
)


def make_config(tmp_path, **overrides) -> Config:
    base = dict(
        env="test",
        public_url="http://testserver",
        frontend_url="http://frontend.test",
        db_path=str(tmp_path / "auth.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="bot-token",
        cookie_secure=False,
        allowed_origins=("http://frontend.test",),
        auth_start_rate_limit=10_000,
        password_change_rate_limit=10_000,
        supervisor_interval_s=3600,
        ms_client_id="approved-client-id",
        ms_redirect_uri="http://testserver/api/auth/microsoft/callback",
        registration_enabled=True,
    )
    base.update(overrides)
    return Config(**base)


@pytest.fixture
def pkce_client(tmp_path, fake_microsoft, fake_botserver):
    app = create_app(
        make_config(tmp_path), microsoft=fake_microsoft, botserver=fake_botserver
    )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def legacy_client(tmp_path, fake_microsoft, fake_botserver):
    config = make_config(
        tmp_path, ms_client_id="", ms_allow_botcraft_client_id=True
    )
    app = create_app(config, microsoft=fake_microsoft, botserver=fake_botserver)
    with TestClient(app) as client:
        yield client


def rows(client: TestClient, sql: str, params: tuple = ()) -> list[dict]:
    connection = sqlite3.connect(client.app.state.config.db_path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    finally:
        connection.close()


def test_microsoft_is_not_a_website_login(pkce_client):
    for body in ({"mode": "login"}, {"mode": "link"}, {}):
        response = pkce_client.post("/api/auth/microsoft/start", json=body)
        assert response.status_code in {401, 422}
    sign_up(pkce_client, "code-alice")
    assert pkce_client.post(
        "/api/auth/microsoft/start", json={"mode": "login"}
    ).status_code == 422
    assert rows(pkce_client, "SELECT * FROM ms_flows") == []


def test_callback_needs_the_user_who_started_the_link(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    # Someone else signs in to the website in the same browser meanwhile.
    sign_up(pkce_client, "code-bob")
    response = callback(pkce_client, flow, "code-alice")
    assert response.headers["location"] == "http://frontend.test/?ms_auth_error=invalid"
    assert pkce_client.get("/api/me").json()["accounts"] == []
    assert rows(pkce_client, "SELECT * FROM accounts") == []
    assert "exchange" not in pkce_client.app.state.microsoft.calls


def test_device_binder_cookie_lasts_as_long_as_the_code(legacy_client):
    sign_up(legacy_client, "code-alice")
    response = legacy_client.post("/api/auth/microsoft/start", json={"mode": "link"})
    lifetime = response.json()["expires_in"]
    assert lifetime > legacy_client.app.state.config.ms_flow_ttl_s
    assert f"Max-Age={lifetime}" in response.headers["set-cookie"]


def test_health_reports_approved_pkce_mode(pkce_client):
    health = pkce_client.get("/api/health").json()
    assert health["microsoft_auth"] is True
    assert health["microsoft_auth_mode"] == "pkce"
    assert health["microsoft_legacy"] is False
    assert "botcraft_auth" not in health


def test_pkce_start_hashes_state_encrypts_verifier_and_sets_binder_cookie(pkce_client):
    sign_up(pkce_client, "code-alice")
    start = pkce_client.post(
        "/api/auth/microsoft/start", json={"mode": "link"}, headers=ORIGIN
    )
    assert start.status_code == 200, start.text
    flow = start.json()
    assert flow["auth_mode"] == "pkce"
    query = parse_qs(urlparse(flow["authorization_url"]).query)
    assert query["client_id"] == ["test-client-id"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://testserver/api/auth/microsoft/callback"]
    state = query["state"][0]
    challenge = query["code_challenge"][0]

    binder = pkce_client.cookies.get("ms_oauth")
    assert binder and binder != state
    set_cookie = start.headers.get("set-cookie", "").lower()
    assert "ms_oauth=" in set_cookie
    assert "httponly" in set_cookie
    assert "path=/api/auth/microsoft" in set_cookie
    assert "samesite=lax" in set_cookie

    row = rows(
        pkce_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["auth_mode"] == "pkce"
    assert row["state_hash"] == token_hash(state)
    assert row["state_hash"] != state
    assert row["binder_hash"] == token_hash(binder)
    assert row["binder_hash"] != binder
    assert row["redirect_uri"] == "http://testserver/api/auth/microsoft/callback"

    box = SecretBox(pkce_client.app.state.config.encryption_key)
    verifier = box.unseal(row["flow_secret"], "ms_flow:" + flow["flow_id"])
    assert 43 <= len(verifier) <= 128
    assert verifier.encode("ascii") not in bytes(row["flow_secret"])
    assert pkce_challenge(verifier) == challenge

    done = complete_microsoft(pkce_client, flow, "code-alice")
    assert done["status"] == "complete"
    assert pkce_client.app.state.microsoft.exchange_redirects == [
        "http://testserver/api/auth/microsoft/callback"
    ]
    row = rows(
        pkce_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["flow_secret"] is None
    assert pkce_client.cookies.get("ms_oauth") is None


def test_callback_without_the_binder_cookie_is_rejected(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    state = callback_state(flow)
    binder = pkce_client.cookies.get("ms_oauth")
    assert binder
    pkce_client.cookies.delete("ms_oauth")

    response = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": state, "code": "code:code-alice"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "http://frontend.test/?ms_auth_error=invalid"
    assert pkce_client.get("/api/me").json()["accounts"] == []
    row = rows(
        pkce_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["status"] == "pending"
    assert "exchange" not in pkce_client.app.state.microsoft.calls

    # The flow is still usable in the browser that started it.
    pkce_client.cookies.set("ms_oauth", binder, path="/api/auth/microsoft")
    done = complete_microsoft(pkce_client, flow, "code-alice")
    assert done["status"] == "complete"


def test_callback_with_a_wrong_binder_cookie_is_rejected(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    assert pkce_client.cookies.get("ms_oauth")
    pkce_client.cookies.delete("ms_oauth")
    pkce_client.cookies.set("ms_oauth", "not-the-binder", path="/api/auth/microsoft")

    response = callback(pkce_client, flow, "code-alice")
    assert response.status_code == 303
    assert response.headers["location"] == "http://frontend.test/?ms_auth_error=invalid"
    assert pkce_client.get("/api/me").json()["accounts"] == []
    row = rows(
        pkce_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["status"] == "pending"
    assert "exchange" not in pkce_client.app.state.microsoft.calls


def test_pkce_verifier_is_bound_to_one_flow(pkce_client):
    first = start_microsoft(pkce_client, identity="code-alice")
    first_binder = pkce_client.cookies.get("ms_oauth")
    second = start_microsoft(pkce_client, identity="code-alice")
    second_binder = pkce_client.cookies.get("ms_oauth")
    assert first_binder and second_binder and first_binder != second_binder

    # First flow's verifier no longer matches the second flow's challenge.
    pkce_client.cookies.delete("ms_oauth")
    pkce_client.cookies.set("ms_oauth", first_binder, path="/api/auth/microsoft")
    failed = callback(pkce_client, first, "code-alice")
    assert failed.status_code == 303
    assert f"ms_flow={first['flow_id']}" in failed.headers["location"]
    assert pkce_client.get("/api/me").json()["accounts"] == []
    assert pkce_client.get(
        f"/api/auth/microsoft/{first['flow_id']}"
    ).json()["status"] == "error"

    pkce_client.cookies.delete("ms_oauth", domain="testserver.local") if pkce_client.cookies.get("ms_oauth") else None
    pkce_client.cookies.set("ms_oauth", second_binder, path="/api/auth/microsoft")
    done = complete_microsoft(pkce_client, second, "code-alice")
    assert done["status"] == "complete"
    assert pkce_client.get("/api/me").status_code == 200


def test_cancel_deletes_only_pending_flows(pkce_client):
    pending = start_microsoft(pkce_client, identity="code-alice")
    deleted = pkce_client.delete(
        f"/api/auth/microsoft/{pending['flow_id']}", headers=ORIGIN
    )
    assert deleted.status_code == 204
    assert rows(
        pkce_client, "SELECT flow_id FROM ms_flows WHERE flow_id = ?", (pending["flow_id"],)
    ) == []

    flow = start_microsoft(pkce_client, identity="code-alice")
    connection = sqlite3.connect(pkce_client.app.state.config.db_path)
    try:
        connection.execute(
            "UPDATE ms_flows SET status = 'processing' WHERE flow_id = ?",
            (flow["flow_id"],),
        )
        connection.commit()
    finally:
        connection.close()
    kept = pkce_client.delete(f"/api/auth/microsoft/{flow['flow_id']}", headers=ORIGIN)
    assert kept.status_code == 204
    row = rows(
        pkce_client, "SELECT status FROM ms_flows WHERE flow_id = ?", (flow["flow_id"],)
    )[0]
    assert row["status"] == "processing"


def test_callback_rejects_an_unknown_state(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    binder = pkce_client.cookies.get("ms_oauth")
    assert binder

    response = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": "not-the-state", "code": "code:code-alice"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "http://frontend.test/?ms_auth_error=invalid"
    assert pkce_client.get("/api/me").json()["accounts"] == []
    row = rows(
        pkce_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["status"] == "pending"


def test_callback_failure_and_replay_never_link(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    state = callback_state(flow)
    binder = pkce_client.cookies.get("ms_oauth")
    assert binder

    bad = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": state, "code": "code:code-mallory"},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert f"ms_flow={flow['flow_id']}" in bad.headers["location"]
    assert pkce_client.get("/api/me").json()["accounts"] == []
    polled = pkce_client.get(f"/api/auth/microsoft/{flow['flow_id']}").json()
    assert polled["status"] == "error"

    # Replaying the original callback with the old binder still links nothing.
    pkce_client.cookies.set("ms_oauth", binder, path="/api/auth/microsoft")
    replay = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": state, "code": "code:code-alice"},
        follow_redirects=False,
    )
    assert replay.status_code == 303
    assert pkce_client.get("/api/me").json()["accounts"] == []
    assert rows(pkce_client, "SELECT id FROM accounts") == []


def test_callback_replay_after_logout_does_nothing(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    state = callback_state(flow)
    binder = pkce_client.cookies.get("ms_oauth")
    assert binder

    first = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": state, "code": "code:code-alice"},
        follow_redirects=False,
    )
    assert first.status_code == 303
    assert first.headers["location"].endswith(f"?ms_flow={flow['flow_id']}")
    assert pkce_client.get("/api/me").status_code == 200

    assert pkce_client.post("/api/auth/logout", headers=ORIGIN).status_code == 200
    assert rows(pkce_client, "SELECT token_hash FROM sessions") == []
    pkce_client.cookies.set("ms_oauth", binder, path="/api/auth/microsoft")
    replay = pkce_client.get(
        "/api/auth/microsoft/callback",
        params={"state": state, "code": "code:code-alice"},
        follow_redirects=False,
    )
    assert replay.status_code == 303
    assert pkce_client.get("/api/me").status_code == 401
    assert rows(pkce_client, "SELECT token_hash FROM sessions") == []


def test_callback_access_denied_sets_error_without_session(pkce_client):
    flow = start_microsoft(pkce_client, identity="code-alice")
    response = callback(pkce_client, flow, error="access_denied", code="")
    assert response.status_code == 303
    assert f"ms_flow={flow['flow_id']}" in response.headers["location"]
    polled = pkce_client.get(f"/api/auth/microsoft/{flow['flow_id']}").json()
    assert polled["status"] == "error"
    assert "declined" in polled["error"]
    assert pkce_client.get("/api/me").json()["accounts"] == []
    assert "exchange" not in pkce_client.app.state.microsoft.calls


def test_link_callback_keeps_existing_session_and_does_not_sign_in(pkce_client):
    registered = pkce_client.post(
        "/api/auth/register",
        json={"username": "link", "password": "long-password-123"},
        headers=ORIGIN,
    )
    assert registered.status_code == 200, registered.text
    session_before = session_token(pkce_client)

    flow = start_microsoft(pkce_client, "link", "code-bob")
    response = callback(pkce_client, flow, "code-bob")
    assert response.status_code == 303
    assert f"ms_flow={flow['flow_id']}" in response.headers["location"]
    assert "bs_session=" not in response.headers.get("set-cookie", "").lower()
    assert session_token(pkce_client) == session_before

    done = pkce_client.get(f"/api/auth/microsoft/{flow['flow_id']}").json()
    assert done["status"] == "complete"
    assert done["mode"] == "link"
    assert done["account_id"]
    assert session_token(pkce_client) == session_before

    me = pkce_client.get("/api/me").json()
    assert [account["mc_name"] for account in me["accounts"]] == ["Bob"]
    assert me["accounts"][0]["auth_source"] == "pkce"


def test_link_flow_poll_requires_the_owner(pkce_client):
    registered = pkce_client.post(
        "/api/auth/register",
        json={"username": "owner", "password": "long-password-123"},
        headers=ORIGIN,
    )
    assert registered.status_code == 200, registered.text
    flow = start_microsoft(pkce_client, "link", "code-bob")
    pkce_client.cookies.clear()

    assert pkce_client.get(f"/api/auth/microsoft/{flow['flow_id']}").status_code == 404
    assert pkce_client.delete(f"/api/auth/microsoft/{flow['flow_id']}").status_code in {403, 404}


def test_legacy_device_flow_encrypts_and_clears_the_device_code(legacy_client):
    health = legacy_client.get("/api/health").json()
    assert health["microsoft_auth"] is True
    assert health["microsoft_auth_mode"] == "device"
    assert health["microsoft_legacy"] is True

    flow = start_microsoft(legacy_client, identity="code-alice")
    assert flow["auth_mode"] == "device"
    assert flow["user_code"] == "TEST-CODE"
    assert flow["verification_uri"] == "https://www.microsoft.com/link"
    assert flow["authorization_url"] == ""
    binder = legacy_client.cookies.get("ms_oauth")
    assert binder

    row = rows(
        legacy_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["auth_mode"] == "device"
    assert row["state_hash"] is None and row["binder_hash"] == token_hash(binder)
    assert b"dev:code-alice" not in bytes(row["flow_secret"])
    box = SecretBox(legacy_client.app.state.config.encryption_key)
    assert box.unseal(row["flow_secret"], "ms_flow:" + flow["flow_id"]) == "dev:code-alice"

    done = legacy_client.get(f"/api/auth/microsoft/{flow['flow_id']}")
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "complete"
    assert done.json()["auth_mode"] == "device"
    assert legacy_client.cookies.get("ms_oauth") is None
    row = rows(
        legacy_client,
        "SELECT * FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["flow_secret"] is None

    me = legacy_client.get("/api/me").json()
    assert [account["mc_name"] for account in me["accounts"]] == ["Alice"]
    assert me["accounts"][0]["auth_source"] == "v1"

    link_flow = start_microsoft(legacy_client, "link", "code-bob")
    linked = legacy_client.get(f"/api/auth/microsoft/{link_flow['flow_id']}").json()
    assert linked["status"] == "complete", linked
    me = legacy_client.get("/api/me").json()
    assert {account["mc_name"] for account in me["accounts"]} == {"Alice", "Bob"}
    assert {account["auth_source"] for account in me["accounts"]} == {"v1"}


def test_legacy_device_poll_and_cancel_require_the_starting_browser(legacy_client):
    flow = start_microsoft(legacy_client, identity="code-alice")
    assert legacy_client.cookies.get("ms_oauth")

    # Signed in as the same user, but in another browser.
    other = TestClient(legacy_client.app)
    try:
        sign_up(other, "code-alice")
        blocked = other.get(f"/api/auth/microsoft/{flow['flow_id']}")
        assert blocked.status_code == 404
        assert other.delete(
            f"/api/auth/microsoft/{flow['flow_id']}", headers=ORIGIN
        ).status_code == 404
    finally:
        other.close()
    assert legacy_client.get("/api/me").json()["accounts"] == []
    row = rows(
        legacy_client,
        "SELECT status FROM ms_flows WHERE flow_id = ?",
        (flow["flow_id"],),
    )[0]
    assert row["status"] == "pending"

    done = legacy_client.get(f"/api/auth/microsoft/{flow['flow_id']}")
    assert done.json()["status"] == "complete"
    assert len(legacy_client.get("/api/me").json()["accounts"]) == 1


def test_legacy_device_poll_is_throttled_and_stays_pending(legacy_client):
    flow = start_microsoft(legacy_client, identity="pending-alice")
    first = legacy_client.get(f"/api/auth/microsoft/{flow['flow_id']}").json()
    second = legacy_client.get(f"/api/auth/microsoft/{flow['flow_id']}").json()
    assert first["status"] == "pending"
    assert second["status"] == "pending"
    assert legacy_client.app.state.microsoft.calls.count("poll") == 1
    assert legacy_client.get("/api/me").json()["accounts"] == []


# -- MicrosoftAuth HTTP unit tests ----------------------------------------


def make_auth(handler, **overrides) -> MicrosoftAuth:
    params = dict(
        client_id="approved-client",
        client_secret="secret-value",
        tenant="contoso",
        redirect_uri="https://bots.example.com/api/auth/microsoft/callback",
    )
    params.update(overrides)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return MicrosoftAuth(http=http, **params)


def test_build_authorization_url_uses_the_tenant_and_pkce_params():
    auth = make_auth(lambda request: httpx.Response(500))
    try:
        url = auth.build_authorization_url(
            state="state-123",
            code_challenge="challenge-456",
            redirect_uri=auth.redirect_uri,
        )
    finally:
        asyncio.run(auth.aclose())
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "login.microsoftonline.com"
    assert parsed.path == "/contoso/oauth2/v2.0/authorize"
    assert query["client_id"] == ["approved-client"]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == ["https://bots.example.com/api/auth/microsoft/callback"]
    assert query["state"] == ["state-123"]
    assert query["code_challenge"] == ["challenge-456"]
    assert query["code_challenge_method"] == ["S256"]
    assert "XboxLive.signin" in query["scope"][0]
    assert "offline_access" in query["scope"][0]


def test_exchange_code_posts_the_verifier_and_client_secret():
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://login.microsoftonline.com/contoso/oauth2/v2.0/token"
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["authorization_code"]
        assert body["code"] == ["the-code"]
        assert body["code_verifier"] == ["v" * 50]
        assert body["redirect_uri"] == [
            "https://stored.example.com/api/auth/microsoft/callback"
        ]
        assert body["client_id"] == ["approved-client"]
        assert body["client_secret"] == ["secret-value"]
        return httpx.Response(
            200, json={"access_token": "msa", "refresh_token": "rt", "expires_in": 3600}
        )

    auth = make_auth(handler)
    try:
        token = asyncio.run(
            auth.exchange_code(
                "the-code", "v" * 50,
                "https://stored.example.com/api/auth/microsoft/callback",
            )
        )
    finally:
        asyncio.run(auth.aclose())
    assert token.access_token == "msa"
    assert token.refresh_token == "rt"
    assert token.source == "pkce"


def test_exchange_code_error_does_not_echo_the_code_or_verifier():
    auth = make_auth(
        lambda request: httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "code expired"}
        )
    )
    try:
        with pytest.raises(AuthError) as caught:
            asyncio.run(auth.exchange_code("secret-code-value", "verifier-secret-value"))
    finally:
        asyncio.run(auth.aclose())
    message = str(caught.value)
    assert "expired or was already used" in message
    assert "secret-code-value" not in message
    assert "verifier-secret-value" not in message


def test_refresh_uses_the_client_that_issued_the_token():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = parse_qs(request.content.decode())
        if "login.live.com" in str(request.url):
            assert body["client_id"] == [PUBLIC_CLIENT_ID]
            assert body["redirect_uri"] == [
                "https://login.microsoftonline.com/common/oauth2/nativeclient"
            ]
            return httpx.Response(
                200,
                json={
                    "access_token": "legacy-msa",
                    "refresh_token": "legacy-rt",
                    "expires_in": 3600,
                },
            )
        assert str(request.url) == "https://login.microsoftonline.com/contoso/oauth2/v2.0/token"
        assert body["client_id"] == ["approved-client"]
        assert body["client_secret"] == ["secret-value"]
        assert body["grant_type"] == ["refresh_token"]
        return httpx.Response(
            200,
            json={"access_token": "pkce-msa", "refresh_token": "pkce-rt", "expires_in": 3600},
        )

    auth = make_auth(handler)
    try:
        pkce = asyncio.run(auth.refresh("rt-pkce", source="pkce"))
        legacy = asyncio.run(auth.refresh("rt-legacy", source="v1"))
    finally:
        asyncio.run(auth.aclose())
    assert len(seen) == 2
    assert pkce.access_token == "pkce-msa" and pkce.source == "pkce"
    assert legacy.access_token == "legacy-msa" and legacy.source == "v1"


def test_pkce_refresh_invalid_grant_needs_a_new_sign_in():
    auth = make_auth(lambda request: httpx.Response(400, json={"error": "invalid_grant"}))
    try:
        with pytest.raises(InvalidGrant):
            asyncio.run(auth.refresh("rt-revoked", source="pkce"))
    finally:
        asyncio.run(auth.aclose())


def test_legacy_server_cannot_refresh_a_pkce_token():
    auth = MicrosoftAuth(
        legacy_device=True,
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        ),
    )
    try:
        with pytest.raises(InvalidGrant):
            asyncio.run(auth.refresh("rt-pkce", source="pkce"))
    finally:
        asyncio.run(auth.aclose())


def test_localhost_callback_reaches_a_sign_in_started_on_127_0_0_1(
    tmp_path, fake_microsoft, fake_botserver
):
    """Microsoft only allows http://localhost, the site may use 127.0.0.1."""
    site = "http://127.0.0.1:8000"
    app = create_app(
        make_config(
            tmp_path,
            public_url=site,
            frontend_url=site,
            ms_redirect_uri="http://localhost:8000/api/auth/microsoft/callback",
        ),
        microsoft=fake_microsoft,
        botserver=fake_botserver,
    )
    with TestClient(app, base_url=site) as client:
        sign_up(client, "code-alice")
        flow = client.post(
            "/api/auth/microsoft/start", json={"mode": "link"}, headers={"Origin": site}
        ).json()
        query = parse_qs(urlparse(flow["authorization_url"]).query)
        assert query["redirect_uri"] == ["http://localhost:8000/api/auth/microsoft/callback"]

        arrived = client.get(
            query["redirect_uri"][0],
            params={"code": "code:code-alice", "state": query["state"][0]},
            follow_redirects=False,
        )
        assert arrived.status_code == 307
        assert arrived.headers["location"].startswith(
            site + "/api/auth/microsoft/callback?code="
        )
        done = client.get(arrived.headers["location"], follow_redirects=False)
        assert done.headers["location"] == f"{site}/?ms_flow={flow['flow_id']}"
        assert client.get("/api/me").json()["accounts"][0]["mc_name"] == "Alice"


@pytest.mark.parametrize(
    "url, moved",
    [
        ("http://localhost:8000/?invite=x", "http://127.0.0.1:8000/?invite=x"),
        ("http://localhost:8000/api/health", None),
        ("http://localhost:9000/", None),
        ("http://evil.example:8000/", None),
        ("http://127.0.0.1:8000/", None),
    ],
)
def test_only_other_loopback_names_are_moved(
    tmp_path, fake_microsoft, fake_botserver, url, moved
):
    app = create_app(
        make_config(tmp_path, public_url="http://127.0.0.1:8000"),
        microsoft=fake_microsoft,
        botserver=fake_botserver,
    )
    with TestClient(app) as client:
        response = client.get(url, follow_redirects=False)
        assert response.headers.get("location") == moved
        assert response.status_code == (307 if moved else 200)


def test_access_log_has_no_query_string(pkce_client):
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", "/api/auth/microsoft/callback?code=secret", "1.1", 303), None,
    )
    assert logging.getLogger("uvicorn.access").filter(record)
    assert "secret" not in record.getMessage()


def test_unapproved_app_gets_a_clear_message():
    def handler(request: httpx.Request) -> httpx.Response:
        if "xboxlive" in request.url.host:
            return httpx.Response(
                200, json={"Token": "t", "DisplayClaims": {"xui": [{"uhs": "h"}]}}
            )
        return httpx.Response(403, json={
            "error": "FORBIDDEN",
            "errorMessage": "Invalid app registration, see https://aka.ms/AppRegInfo",
        })

    ms = MicrosoftAuth(
        client_id="new-app", http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(AuthError, match="has not enabled"):
        asyncio.run(ms.minecraft_profile("token"))
