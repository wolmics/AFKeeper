# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from backend.config import Config
from backend.main import create_app
from conftest import (
    callback,
    callback_state,
    complete_microsoft,
    login,
    sign_up,
    start_microsoft,
)


def test_demo_page_and_assets_are_served(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "AFKeeper" in page.text
    # The page shows the license notice and credits Botcraft.
    assert "GNU GPL v3" in page.text
    assert "Built with" in page.text
    # Step 5: one Microsoft sign-in service, no Botcraft cache linking UI.
    assert "add-account" in page.text
    assert "Sign in with Microsoft" not in page.text.split('id="app-view"')[0]
    assert "add-botcraft" not in page.text
    assert "add-microsoft" not in page.text
    assert "botcraft-auth" not in page.text
    assert "botcraft-note" not in page.text
    # A self-hosted panel loads nothing from other hosts.
    assert "fonts.googleapis.com" not in page.text
    assert client.get("/app.js").status_code == 200
    assert client.get("/style.css").status_code == 200
    # The static mount must not shadow the API or its docs.
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/docs").status_code == 200


def test_link_adds_an_account(client):
    flow = start_microsoft(client, identity="code-alice")
    assert flow["status"] == "pending"
    assert flow["mode"] == "link"
    assert flow["auth_mode"] == "pkce"
    assert flow["user_code"] == ""
    assert "device_code" not in flow
    assert flow["authorization_url"].startswith("https://login.microsoftonline.example/authorize?")
    assert "code_challenge_method=S256" in flow["authorization_url"]
    assert client.cookies.get("ms_oauth")

    done = complete_microsoft(client, flow, "code-alice")
    assert done["status"] == "complete"

    me = client.get("/api/me")
    assert me.status_code == 200, me.text
    body = me.json()
    assert len(body["accounts"]) == 1
    assert body["accounts"][0]["mc_name"] == "Alice"
    assert body["accounts"][0]["auth_source"] == "pkce"
    assert "mc_token" not in body["accounts"][0]


def test_unknown_flow_is_rejected(client):
    start_microsoft(client, identity="code-alice")
    response = client.get("/api/auth/microsoft/msf_does-not-exist")
    assert response.status_code == 404
    assert client.get("/api/me").json()["accounts"] == []


def test_cancelled_flow_is_deleted(client):
    flow = start_microsoft(client, identity="code-alice")
    assert client.delete(f"/api/auth/microsoft/{flow['flow_id']}").status_code == 204
    assert client.get(f"/api/auth/microsoft/{flow['flow_id']}").status_code == 404
    assert client.get("/api/me").json()["accounts"] == []


def test_pkce_flow_stays_pending_until_the_callback(client, fake_microsoft):
    flow = start_microsoft(client, identity="code-alice")
    for _ in range(2):
        polled = client.get(f"/api/auth/microsoft/{flow['flow_id']}")
        assert polled.status_code == 200, polled.text
        assert polled.json()["status"] == "pending"
    assert client.get("/api/me").json()["accounts"] == []
    # Polling never exchanges or completes a PKCE flow.
    assert "exchange" not in fake_microsoft.calls
    assert "poll" not in fake_microsoft.calls

    done = complete_microsoft(client, flow, "code-alice")
    assert done["status"] == "complete"
    assert len(client.get("/api/me").json()["accounts"]) == 1


def test_expired_flow_reports_an_error(client, app):
    flow = start_microsoft(client, identity="code-alice")
    binder = client.cookies.get("ms_oauth")
    assert binder
    connection = sqlite3.connect(app.state.config.db_path)
    connection.execute("UPDATE ms_flows SET expires_at = 0 WHERE flow_id = ?", (flow["flow_id"],))
    connection.commit()
    connection.close()

    done = client.get(f"/api/auth/microsoft/{flow['flow_id']}")
    assert done.json()["status"] == "error"
    assert "expired" in done.json()["error"]
    assert client.cookies.get("ms_oauth") is None
    assert client.get("/api/me").json()["accounts"] == []

    # A callback for an expired flow redirects to the flow but links nothing.
    client.cookies.set("ms_oauth", binder, path="/api/auth/microsoft")
    late = callback(client, flow, "code-alice")
    assert late.status_code == 303
    assert f"ms_flow={flow['flow_id']}" in late.headers["location"]
    assert client.get("/api/me").json()["accounts"] == []


def test_me_requires_session(client):
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/bots").status_code == 401


def test_linking_needs_a_microsoft_app(tmp_path, fake_microsoft, fake_botserver):
    config = Config(
        env="test",
        public_url="http://testserver",
        db_path=str(tmp_path / "off.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="bot-token",
        supervisor_interval_s=3600,
        auth_start_rate_limit=10_000,
        registration_enabled=True,
    )
    app = create_app(config, microsoft=fake_microsoft, botserver=fake_botserver)
    with TestClient(app) as off_client:
        assert off_client.get("/api/health").json()["microsoft_auth"] is False
        sign_up(off_client, "code-alice")
        response = off_client.post("/api/auth/microsoft/start", json={"mode": "link"})
        assert response.status_code == 400
        assert "not set up" in response.json()["message"].lower()


def test_link_requires_session(client):
    response = client.post("/api/auth/microsoft/start", json={"mode": "link"})
    assert response.status_code == 401


def test_link_second_account_to_same_user(client):
    login(client, "code-alice")
    flow = start_microsoft(client, "link", "code-bob")
    assert flow["mode"] == "link" and flow["auth_mode"] == "pkce"
    done = complete_microsoft(client, flow, "code-bob")
    assert done["status"] == "complete"
    assert done["account_id"]

    me = client.get("/api/me").json()
    assert {account["mc_name"] for account in me["accounts"]} == {"Alice", "Bob"}


def test_bot_requires_auth_and_origin(client):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]

    missing_origin = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "AFK"},
    )
    assert missing_origin.status_code == 201

    hostile = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "AFK"},
        headers={"Origin": "http://evil.test"},
    )
    assert hostile.status_code == 403


def test_bot_lifecycle_and_ownership(client, fake_botserver):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]

    created = client.post(
        "/api/bots",
        json={
            "account_id": account_id,
            "host": "mc.example.com",
            "port": 25565,
            "kind": "SMART",
        },
        headers={"Origin": "http://frontend.test"},
    )
    assert created.status_code == 201, created.text
    bot = created.json()
    assert bot["state"] in {"starting", "connecting"}
    assert bot["kind"] == "SMART"
    assert bot["mc_version"] == "26.2"
    assert {"cancel", "commands", "chat-read"} <= set(bot["capabilities"])

    start_call = fake_botserver.requests[-1]
    assert start_call[0] == "bot.start"
    assert start_call[2]["kind"] == "SMART"
    assert start_call[2]["auth"]["token"].startswith("mc:")

    # Same account on the same server: rejected before it reaches BotServer.
    duplicate = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "AFK"},
        headers={"Origin": "http://frontend.test"},
    )
    assert duplicate.status_code == 409

    # Commands go through for SMART bots, including cancel.
    goto = client.post(
        f"/api/bots/{bot['bot_id']}/commands",
        json={"action": "goto", "x": 1, "y": 64, "z": -3},
        headers={"Origin": "http://frontend.test"},
    )
    assert goto.status_code == 204
    assert fake_botserver.requests[-1][2] == {"action": "goto", "x": 1.0, "y": 64.0, "z": -3.0}
    cancel = client.post(
        f"/api/bots/{bot['bot_id']}/commands",
        json={"action": "cancel"},
        headers={"Origin": "http://frontend.test"},
    )
    assert cancel.status_code == 204
    assert fake_botserver.requests[-1][2] == {"action": "cancel"}

    bad = client.post(
        f"/api/bots/{bot['bot_id']}/commands",
        json={"action": "goto", "x": 1},
        headers={"Origin": "http://frontend.test"},
    )
    assert bad.status_code == 400

    # Deleting the account with a running bot is refused.
    assert client.delete(f"/api/accounts/{account_id}").status_code == 409

    # Another user can neither see nor stop it.
    login(client, "code-bob")
    assert client.get("/api/bots").json() == []
    assert client.get(f"/api/bots/{bot['bot_id']}").status_code == 404
    assert client.delete(f"/api/bots/{bot['bot_id']}").status_code == 404

    login(client, "code-alice")
    stopped = client.delete(f"/api/bots/{bot['bot_id']}")
    assert stopped.status_code == 204
    assert client.get("/api/bots").json() == []
    assert fake_botserver.snapshot == {}


def test_connection_bot_rejects_commands_with_legacy_alias(client):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]
    bot = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "AFK"},
        headers={"Origin": "http://frontend.test"},
    ).json()
    assert bot["kind"] == "CONNECTION"

    response = client.post(
        f"/api/bots/{bot['bot_id']}/commands",
        json={"action": "unfollow"},
        headers={"Origin": "http://frontend.test"},
    )
    assert response.status_code == 409
    assert "CONNECTION" in response.json()["message"]


def test_bot_kinds_aliases_capabilities_and_invalid_kind(client, fake_botserver):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]
    headers = {"Origin": "http://frontend.test"}

    health = client.get("/api/health").json()
    assert health["bot_server"]["mc_version"] == "26.2"
    assert "cancel" in health["bot_server"]["capabilities"]

    connection = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "CONNECTION"},
        headers=headers,
    )
    assert connection.status_code == 201, connection.text
    connection_bot = connection.json()
    assert connection_bot["kind"] == "CONNECTION"
    assert connection_bot["mc_version"] == "26.2"
    assert "chat-read" in connection_bot["capabilities"]
    assert "commands" not in connection_bot["capabilities"]
    assert fake_botserver.requests[-1][2]["kind"] == "CONNECTION"
    rejected = client.post(
        f"/api/bots/{connection_bot['bot_id']}/commands",
        json={"action": "cancel"},
        headers=headers,
    )
    assert rejected.status_code == 409
    assert "CONNECTION" in rejected.json()["message"]
    assert client.delete(f"/api/bots/{connection_bot['bot_id']}", headers=headers).status_code == 204

    alias = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "active"},
        headers=headers,
    )
    assert alias.status_code == 201, alias.text
    smart_bot = alias.json()
    assert smart_bot["kind"] == "SMART"
    assert fake_botserver.requests[-1][2]["kind"] == "SMART"
    assert {"cancel", "commands"} <= set(smart_bot["capabilities"])
    assert client.delete(f"/api/bots/{smart_bot['bot_id']}", headers=headers).status_code == 204

    invalid = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "TURBO"},
        headers=headers,
    )
    assert invalid.status_code == 400
    assert "CONNECTION or SMART" in invalid.json()["message"]
    assert client.get("/api/bots").json() == []


def test_botserver_rejection_is_reported(client, fake_botserver):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]
    fake_botserver.fail_next = "kind must be CONNECTION or SMART"

    response = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com"},
        headers={"Origin": "http://frontend.test"},
    )
    assert response.status_code == 502
    assert client.get("/api/bots").json() == []


def test_logout_revokes_session(client):
    login(client, "code-alice")
    assert client.get("/api/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_tokens_are_not_stored_in_plaintext(client, app):
    login(client, "code-alice")
    connection = sqlite3.connect(app.state.config.db_path)
    connection.row_factory = sqlite3.Row
    row = connection.execute("SELECT refresh_token, mc_token FROM accounts").fetchone()
    connection.close()

    refresh_blob = bytes(row["refresh_token"])
    mc_blob = bytes(row["mc_token"])
    assert b"rt:code-alice" not in refresh_blob
    assert b"mc:code-alice" not in mc_blob
