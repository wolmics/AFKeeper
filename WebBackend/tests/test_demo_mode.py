# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.config import Config
from backend.main import create_app

ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def demo_client(tmp_path):
    config = Config(
        env="demo",
        demo_mode=True,
        public_url="http://testserver",
        frontend_url="http://testserver",
        db_path=str(tmp_path / "demo.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="",
        cookie_secure=False,
        supervisor_interval_s=3600,
        auth_start_rate_limit=10_000,
        default_preset="full",
    )
    app = create_app(config)
    with TestClient(app) as client:
        yield client


def demo_login(client: TestClient, username: str = "tester") -> str:
    response = client.post("/api/auth/demo", json={"username": username}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    return response.json()["user_id"]


def create_account(client: TestClient, name: str = "DemoPlayer") -> dict:
    response = client.post("/api/accounts/demo", json={"name": name}, headers=ORIGIN)
    assert response.status_code == 201, response.text
    return response.json()


def start_bot(client: TestClient, account_id: str, kind: str = "SMART") -> dict:
    response = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "demo.example.com", "port": 25565, "kind": kind},
        headers=ORIGIN,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_health_reports_demo_mode(demo_client):
    health = demo_client.get("/api/health").json()
    assert health["demo_mode"] is True
    assert health["microsoft_signin"] is False
    assert health["bot_server"]["connected"] is True
    assert health["bot_server"]["mc_version"] == "26.2"
    assert "cancel" in health["bot_server"]["capabilities"]


def test_demo_login_preset_and_admin_choice(demo_client):
    response = demo_client.post(
        "/api/auth/demo",
        json={"username": "starter", "preset": "starter"},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    me = demo_client.get("/api/me").json()
    assert me["is_admin"] is False
    assert me["plan"]["preset"] == "starter"
    assert me["plan"]["max_accounts"] == 3
    assert me["plan"]["max_bots"] == 3
    assert me["plan"]["max_smart_bots"] == 0
    assert me["plan"]["allowed_kinds"] == ["CONNECTION"]
    assert me["plan"]["can_send_commands"] is False
    assert "tier" not in me

    account = create_account(demo_client, "StarterDemo")
    active = demo_client.post(
        "/api/bots",
        json={"account_id": account["id"], "host": "demo.example.com", "kind": "ACTIVE"},
        headers=ORIGIN,
    )
    assert active.status_code == 403
    assert "Smart" in active.json()["message"]

    demo_client.post("/api/auth/logout", headers=ORIGIN)
    response = demo_client.post(
        "/api/auth/demo",
        json={"username": "boss", "preset": "full", "is_admin": True},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    me = demo_client.get("/api/me").json()
    assert me["is_admin"] is True
    assert me["plan"]["preset"] == "full"
    assert me["plan"]["max_smart_bots"] == 10
    assert demo_client.get("/api/admin/overview").status_code == 200


    demo_client.post("/api/auth/logout", headers=ORIGIN)
    bad = demo_client.post(
        "/api/auth/demo", json={"username": "boss", "preset": "gold"}, headers=ORIGIN
    )
    assert bad.status_code == 400


def test_demo_login_is_local_stable_and_creates_session(demo_client):
    user_id = demo_login(demo_client, "Tester")
    me = demo_client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["id"] == user_id
    assert me.json()["accounts"] == []

    # Case-insensitive name mapping: same local user, no Microsoft involved.
    assert demo_login(demo_client, "tester") == user_id

    demo_client.post("/api/auth/logout")
    assert demo_client.get("/api/me").status_code == 401


def test_demo_account_and_bot_lifecycle(demo_client):
    demo_login(demo_client)
    account = create_account(demo_client)
    assert account["mc_name"] == "DemoPlayer"
    assert account["reauth_required"] is False

    bot = start_bot(demo_client, account["id"], "SMART")
    assert bot["state"] == "connected"
    assert bot["name"].startswith("Demo")
    assert bot["kind"] == "SMART"
    assert bot["mc_version"] == "26.2"
    assert {"cancel", "commands"} <= set(bot["capabilities"])

    for payload in (
        {"action": "follow", "player": "Notch"},
        {"action": "unfollow"},
        {"action": "goto", "x": 10, "y": 64, "z": -5},
        {"action": "say", "message": "hello from demo mode"},
        {"action": "cancel"},
    ):
        response = demo_client.post(
            f"/api/bots/{bot['bot_id']}/commands", json=payload, headers=ORIGIN
        )
        assert response.status_code == 204, response.text

    assert demo_client.get("/api/bots").json()[0]["following"] is False

    assert demo_client.delete(f"/api/bots/{bot['bot_id']}", headers=ORIGIN).status_code == 204
    assert demo_client.get("/api/bots").json() == []


def test_chat_history_and_last_run_belong_to_the_account(demo_client):
    demo_login(demo_client, "alice")
    account = create_account(demo_client, "AliceDemo")
    assert demo_client.get("/api/me").json()["accounts"][0]["last_run"] is None
    chat_url = f"/api/accounts/{account['id']}/chat"
    assert demo_client.get(chat_url).json() == []

    for message in ("first run", "second run"):
        bot = start_bot(demo_client, account["id"])
        demo_client.post(
            f"/api/bots/{bot['bot_id']}/commands",
            json={"action": "say", "message": message},
            headers=ORIGIN,
        )
        demo_client.delete(f"/api/bots/{bot['bot_id']}", headers=ORIGIN)

    # The history survives a restart of the bot, in order.
    lines = demo_client.get(chat_url).json()
    assert [line["message"] for line in lines] == ["first run", "second run"]
    assert lines[0]["id"] < lines[1]["id"]

    last_run = demo_client.get("/api/me").json()["accounts"][0]["last_run"]
    assert last_run["host"] == "demo.example.com"
    assert last_run["kind"] == "SMART"
    assert last_run["stopped_at"] is not None

    demo_login(demo_client, "bob")
    assert demo_client.get(chat_url).status_code == 404

    demo_login(demo_client, "alice")
    demo_client.delete(f"/api/accounts/{account['id']}", headers=ORIGIN)
    assert demo_client.get(chat_url).status_code == 404


def test_demo_connection_bot_rejects_commands_with_legacy_alias(demo_client):
    demo_login(demo_client)
    account = create_account(demo_client, "ConnectionDemo")
    bot = start_bot(demo_client, account["id"], "AFK")
    assert bot["kind"] == "CONNECTION"
    assert "commands" not in bot["capabilities"]

    response = demo_client.post(
        f"/api/bots/{bot['bot_id']}/commands", json={"action": "unfollow"}, headers=ORIGIN
    )
    assert response.status_code == 409
    assert "CONNECTION" in response.json()["message"]


def test_demo_active_alias_starts_smart_bot(demo_client):
    demo_login(demo_client, "aliases")
    account = create_account(demo_client, "AliasDemo")
    bot = start_bot(demo_client, account["id"], "ACTIVE")
    assert bot["kind"] == "SMART"
    assert "cancel" in bot["capabilities"]


def test_demo_accounts_and_bots_are_isolated_per_user(demo_client):
    demo_login(demo_client, "alice")
    account = create_account(demo_client, "AliceDemo")
    bot = start_bot(demo_client, account["id"])

    demo_login(demo_client, "bob")
    assert demo_client.get("/api/me").json()["accounts"] == []
    assert demo_client.get("/api/bots").json() == []
    assert demo_client.get(f"/api/bots/{bot['bot_id']}").status_code == 404
    assert demo_client.delete(f"/api/bots/{bot['bot_id']}", headers=ORIGIN).status_code == 404

    demo_login(demo_client, "alice")
    assert [item["bot_id"] for item in demo_client.get("/api/bots").json()] == [bot["bot_id"]]


def test_microsoft_signin_is_disabled_in_demo_mode(demo_client):
    response = demo_client.post("/api/auth/microsoft/start", json={"mode": "login"})
    assert response.status_code == 400
    assert "demo mode" in response.json()["message"].lower()


def test_demo_endpoints_are_hidden_without_demo_mode(client):
    from conftest import login

    assert client.post("/api/auth/demo", json={"username": "tester"}).status_code == 404
    login(client, "code-alice")
    assert client.post("/api/accounts/demo", json={"name": "Nope"}).status_code == 404
