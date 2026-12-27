# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from backend.config import Config
from backend.main import create_app

ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct horse battery staple"
ADMIN_PASSWORD = "admin-password-12345"
USER_PASSWORD = "player-password-123"
SETUP_TOKEN = "setup-token"


@pytest.fixture
def plan_client(tmp_path):
    config = Config(
        env="test",
        demo_mode=True,
        public_url="http://testserver",
        frontend_url="http://testserver",
        db_path=str(tmp_path / "plans.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="",
        cookie_secure=False,
        supervisor_interval_s=3600,
        auth_start_rate_limit=10_000,
        default_preset="starter",
        registration_enabled=True,
        admin_emails=("admin@example.com",),
        admin_setup_token=SETUP_TOKEN,
    )
    app = create_app(config)
    with TestClient(app) as client:
        yield client


def register(client: TestClient, email: str, name: str | None = None) -> dict:
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": PASSWORD, "display_name": name},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def setup_admin(client: TestClient, email: str = "admin@example.com") -> dict:
    response = client.post(
        "/api/auth/setup",
        json={
            "email": email,
            "password": ADMIN_PASSWORD,
            "setup_token": SETUP_TOKEN,
            "display_name": "Admin",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def login_password(client: TestClient, email: str, password: str):
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers=ORIGIN,
    )


def logout(client: TestClient) -> None:
    assert client.post("/api/auth/logout", headers=ORIGIN).status_code == 200


def create_invited(client: TestClient, email: str, **fields) -> dict:
    response = client.post(
        "/api/admin/users", json={"email": email, **fields}, headers=ORIGIN
    )
    assert response.status_code == 201, response.text
    return response.json()


def invite_token(url: str) -> str:
    return parse_qs(urlparse(url).query)["invite"][0]


def accept(client: TestClient, url: str, password: str = USER_PASSWORD) -> dict:
    response = client.post(
        f"/api/auth/invites/{invite_token(url)}",
        json={"password": password},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.json()


def demo_account(client: TestClient, name: str) -> dict:
    response = client.post("/api/accounts/demo", json={"name": name}, headers=ORIGIN)
    assert response.status_code == 201, response.text
    return response.json()


def start_bot(
    client: TestClient, account_id: str, kind: str = "CONNECTION", low_health: float = 0
):
    return client.post(
        "/api/bots",
        json={
            "account_id": account_id,
            "host": "demo.example.com",
            "port": 25565,
            "kind": kind,
            "low_health_disconnect": low_health,
        },
        headers=ORIGIN,
    )


def bot_row(client: TestClient, bot_id: str) -> dict:
    connection = sqlite3.connect(client.app.state.config.db_path)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT * FROM bots WHERE bot_id = ?", (bot_id,)).fetchone()
        return dict(row)
    finally:
        connection.close()


def test_first_admin_setup_and_health_flag(plan_client):
    health = plan_client.get("/api/health").json()
    assert health["setup_required"] is True
    assert [preset["slug"] for preset in health["presets"]] == ["starter", "standard", "full"]
    assert health["registration"] is True
    assert health["microsoft_signin"] is False
    assert health["password_min_length"] == 10

    wrong = plan_client.post(
        "/api/auth/setup",
        json={"email": "admin@example.com", "password": ADMIN_PASSWORD, "setup_token": "nope"},
        headers=ORIGIN,
    )
    assert wrong.status_code == 403

    not_allowed = plan_client.post(
        "/api/auth/setup",
        json={"email": "other@example.com", "password": ADMIN_PASSWORD, "setup_token": SETUP_TOKEN},
        headers=ORIGIN,
    )
    assert not_allowed.status_code == 403
    assert "ADMIN_EMAILS" in not_allowed.json()["message"]

    weak = plan_client.post(
        "/api/auth/setup",
        json={"email": "admin@example.com", "password": "short", "setup_token": SETUP_TOKEN},
        headers=ORIGIN,
    )
    assert weak.status_code == 400

    setup_admin(plan_client)
    me = plan_client.get("/api/me").json()
    assert me["is_admin"] is True
    assert "tier" not in me
    assert me["plan"]["preset"] == "full"
    assert me["plan"]["name"] == "Full"
    assert me["plan"]["max_accounts"] == 20
    assert me["plan"]["max_bots"] == 10
    assert me["plan"]["max_smart_bots"] == 10
    assert me["plan"]["allowed_kinds"] == ["CONNECTION", "SMART"]
    assert me["plan"]["can_send_commands"] is True
    assert me["plan"]["commands"] == ["follow", "unfollow", "goto", "say", "cancel"]

    assert plan_client.get("/api/health").json()["setup_required"] is False

    logout(plan_client)
    again = plan_client.post(
        "/api/auth/setup",
        json={"email": "admin@example.com", "password": ADMIN_PASSWORD, "setup_token": SETUP_TOKEN},
        headers=ORIGIN,
    )
    assert again.status_code == 409
    assert "already" in again.json()["message"].lower()

    assert login_password(plan_client, "admin@example.com", ADMIN_PASSWORD).status_code == 200
    overview = plan_client.get("/api/admin/overview").json()
    assert len(overview["presets"]) == 3
    assert overview["audit"][0]["action"] == "admin.setup"
    assert overview["audit"][0]["detail"]["email"] == "admin@example.com"
    audit_text = json.dumps(overview["audit"])
    assert ADMIN_PASSWORD not in audit_text
    assert SETUP_TOKEN not in audit_text
    assert "password" not in json.dumps(overview["audit"][0]["detail"]).lower()


def test_password_registration_login_and_session(plan_client):
    created = register(plan_client, "player@example.com", "Player")
    me = plan_client.get("/api/me").json()
    assert me["id"] == created["user_id"]
    assert "tier" not in me
    assert me["plan"]["preset"] == "starter"
    assert me["plan"]["name"] == "Starter"
    assert me["plan"]["max_accounts"] == 3
    assert me["plan"]["max_bots"] == 3
    assert me["plan"]["max_smart_bots"] == 0
    assert me["plan"]["allowed_kinds"] == ["CONNECTION"]
    assert me["plan"]["can_send_commands"] is False
    assert me["usage"]["smart_bots"] == 0

    logout(plan_client)
    assert plan_client.get("/api/me").status_code == 401

    wrong = login_password(plan_client, "player@example.com", "wrong password")
    assert wrong.status_code == 401

    good = login_password(plan_client, "player@example.com", PASSWORD)
    assert good.status_code == 200, good.text
    assert plan_client.get("/api/me").status_code == 200


def test_password_is_hashed_and_session_is_not_stored_plaintext(plan_client):
    register(plan_client, "hash@example.com")
    connection = sqlite3.connect(plan_client.app.state.config.db_path)
    connection.row_factory = sqlite3.Row
    user = connection.execute(
        "SELECT password_hash FROM users WHERE email = 'hash@example.com'"
    ).fetchone()
    session = connection.execute("SELECT token_hash FROM sessions").fetchone()
    connection.close()

    assert user["password_hash"].startswith("scrypt$")
    assert PASSWORD not in user["password_hash"]
    assert len(session["token_hash"]) == 64
    assert session["token_hash"] != plan_client.cookies.get("bs_session")


def test_duplicate_and_weak_registration_are_refused(plan_client):
    register(plan_client, "player@example.com")
    duplicate = plan_client.post(
        "/api/auth/register",
        json={"email": "PLAYER@example.com", "password": PASSWORD},
        headers=ORIGIN,
    )
    assert duplicate.status_code == 409

    weak = plan_client.post(
        "/api/auth/register",
        json={"email": "other@example.com", "password": "short"},
        headers=ORIGIN,
    )
    assert weak.status_code == 400


def test_starter_limits_and_smart_bots_require_slots(plan_client):
    register(plan_client, "starter@example.com", "Starter")
    accounts = [demo_account(plan_client, f"Starter{n}") for n in range(3)]

    fourth = plan_client.post(
        "/api/accounts/demo", json={"name": "Starter4"}, headers=ORIGIN
    )
    assert fourth.status_code == 409
    assert "at most 3 linked accounts" in fourth.json()["message"]

    afk = start_bot(plan_client, accounts[0]["id"], "CONNECTION", low_health=7)
    assert afk.status_code == 201, afk.text
    afk_bot = afk.json()
    assert afk_bot["low_health_disconnect"] == 7.0

    active = start_bot(plan_client, accounts[1]["id"], "SMART")
    assert active.status_code == 403
    assert "Smart bots" in active.json()["message"]

    command = plan_client.post(
        f"/api/bots/{afk_bot['bot_id']}/commands",
        json={"action": "say", "message": "hello"},
        headers=ORIGIN,
    )
    assert command.status_code == 403
    assert "Smart commands" in command.json()["message"]

    me = plan_client.get("/api/me").json()
    assert me["usage"] == {"accounts": 3, "bots": 1, "smart_bots": 0}
    assert plan_client.get("/api/admin/overview").status_code == 403


def test_admin_presets_custom_limits_and_quota_enforcement(plan_client):
    setup_admin(plan_client)
    created = create_invited(
        plan_client,
        "player@example.com",
        display_name="Player",
        quota_preset="standard",
    )
    assert created["purpose"] == "invite"
    assert created["url"].startswith("http://testserver/?invite=")
    assert created["expires_at"] > time.time()
    user = created["user"]
    assert user["status"] == "invited"
    assert user["quota_preset"] == "standard"
    assert (user["max_accounts"], user["max_bots"], user["max_smart_bots"]) == (10, 6, 2)
    assert user["is_admin"] is False and user["has_password"] is False

    logout(plan_client)
    early = login_password(plan_client, "player@example.com", USER_PASSWORD)
    assert early.status_code == 401

    token = invite_token(created["url"])
    info = plan_client.get(f"/api/auth/invites/{token}")
    assert info.status_code == 200, info.text
    assert info.json()["purpose"] == "invite"
    assert info.json()["email"] == "player@example.com"
    assert info.json()["display_name"] == "Player"
    assert plan_client.get("/api/auth/invites/not-a-real-token").status_code == 404

    wrong_origin = plan_client.post(
        f"/api/auth/invites/{token}",
        json={"password": USER_PASSWORD},
        headers={"Origin": "http://evil.test"},
    )
    assert wrong_origin.status_code == 403
    short = plan_client.post(
        f"/api/auth/invites/{token}",
        json={"password": "short"},
        headers=ORIGIN,
    )
    assert short.status_code == 400
    assert "at least 10" in short.json()["message"]

    accept(plan_client, created["url"])
    me = plan_client.get("/api/me").json()
    assert me["email"] == "player@example.com"
    assert me["is_admin"] is False
    assert me["has_password"] is True
    assert me["plan"]["preset"] == "standard"
    assert me["plan"]["name"] == "Standard"
    assert me["plan"]["max_accounts"] == 10
    assert me["plan"]["max_bots"] == 6
    assert me["plan"]["max_smart_bots"] == 2
    assert me["plan"]["allowed_kinds"] == ["CONNECTION", "SMART"]
    assert me["plan"]["can_send_commands"] is True

    assert plan_client.get(f"/api/auth/invites/{token}").status_code == 404
    reused = plan_client.post(
        f"/api/auth/invites/{token}", json={"password": USER_PASSWORD}, headers=ORIGIN
    )
    assert reused.status_code == 400

    accounts = [demo_account(plan_client, f"Std{n}") for n in range(7)]
    first = start_bot(plan_client, accounts[0]["id"], "SMART")
    second = start_bot(plan_client, accounts[1]["id"], "SMART")
    assert first.status_code == 201 and second.status_code == 201
    third_smart = start_bot(plan_client, accounts[2]["id"], "SMART")
    assert third_smart.status_code == 409
    assert "at most 2 Smart bots" in third_smart.json()["message"]

    afk_bot_id = None
    for index in range(2, 6):
        started = start_bot(plan_client, accounts[index]["id"], "CONNECTION")
        assert started.status_code == 201, started.text
        if index == 2:
            afk_bot_id = started.json()["bot_id"]
    seventh = start_bot(plan_client, accounts[6]["id"], "CONNECTION")
    assert seventh.status_code == 409
    assert "at most 6 bots" in seventh.json()["message"]

    said = plan_client.post(
        f"/api/bots/{first.json()['bot_id']}/commands",
        json={"action": "say", "message": "hello"},
        headers=ORIGIN,
    )
    assert said.status_code == 204
    afk_command = plan_client.post(
        f"/api/bots/{afk_bot_id}/commands",
        json={"action": "unfollow"},
        headers=ORIGIN,
    )
    assert afk_command.status_code == 409

    logout(plan_client)
    assert login_password(plan_client, "admin@example.com", ADMIN_PASSWORD).status_code == 200
    user_id = user["id"]

    custom = plan_client.patch(
        f"/api/admin/users/{user_id}",
        json={"max_bots": 7, "max_smart_bots": 3},
        headers=ORIGIN,
    )
    assert custom.status_code == 200, custom.text
    updated = custom.json()["user"]
    assert updated["quota_preset"] == "standard"
    assert (updated["max_accounts"], updated["max_bots"], updated["max_smart_bots"]) == (10, 7, 3)

    full = plan_client.patch(
        f"/api/admin/users/{user_id}", json={"quota_preset": "full"}, headers=ORIGIN
    ).json()["user"]
    assert (full["quota_preset"], full["max_accounts"], full["max_bots"], full["max_smart_bots"]) == (
        "full", 20, 10, 10,
    )

    mixed = plan_client.patch(
        f"/api/admin/users/{user_id}",
        json={"quota_preset": "starter", "max_bots": 4, "max_smart_bots": 1},
        headers=ORIGIN,
    ).json()["user"]
    assert (mixed["quota_preset"], mixed["max_accounts"], mixed["max_bots"], mixed["max_smart_bots"]) == (
        "starter", 3, 4, 1,
    )

    bad_smart = plan_client.patch(
        f"/api/admin/users/{user_id}", json={"max_smart_bots": 5}, headers=ORIGIN
    )
    assert bad_smart.status_code == 400
    assert "cannot be higher" in bad_smart.json()["message"]
    bad_preset = plan_client.patch(
        f"/api/admin/users/{user_id}", json={"quota_preset": "gold"}, headers=ORIGIN
    )
    assert bad_preset.status_code == 400
    assert "preset" in bad_preset.json()["message"].lower()
    empty = plan_client.patch(f"/api/admin/users/{user_id}", json={}, headers=ORIGIN)
    assert empty.status_code == 400
    negative = plan_client.patch(
        f"/api/admin/users/{user_id}", json={"max_bots": -1}, headers=ORIGIN
    )
    assert negative.status_code == 422

    overview = plan_client.get("/api/admin/overview").json()
    listed = {item["id"]: item for item in overview["users"]}[user_id]
    assert listed["quota_preset"] == "starter"
    assert (listed["max_accounts"], listed["max_bots"], listed["max_smart_bots"]) == (3, 4, 1)
    assert any(entry["action"] == "user.update" for entry in overview["audit"])
    assert USER_PASSWORD not in json.dumps(overview["audit"])


def test_lowering_limits_keeps_running_bots_but_blocks_new_actions(plan_client):
    setup_admin(plan_client)
    created = create_invited(plan_client, "player@example.com", quota_preset="full")
    user_id = created["user"]["id"]
    logout(plan_client)
    accept(plan_client, created["url"])

    accounts = [demo_account(plan_client, f"Full{n}") for n in range(3)]
    first = start_bot(plan_client, accounts[0]["id"], "SMART")
    second = start_bot(plan_client, accounts[1]["id"], "SMART")
    assert first.status_code == 201 and second.status_code == 201
    bot1 = first.json()["bot_id"]
    bot2 = second.json()["bot_id"]
    command = plan_client.post(
        f"/api/bots/{bot1}/commands", json={"action": "say", "message": "hi"}, headers=ORIGIN
    )
    assert command.status_code == 204

    logout(plan_client)
    assert login_password(plan_client, "admin@example.com", ADMIN_PASSWORD).status_code == 200
    lowered = plan_client.patch(
        f"/api/admin/users/{user_id}", json={"quota_preset": "starter"}, headers=ORIGIN
    )
    assert lowered.status_code == 200, lowered.text

    logout(plan_client)
    assert login_password(plan_client, "player@example.com", USER_PASSWORD).status_code == 200
    bots = plan_client.get("/api/bots").json()
    assert {bot["bot_id"] for bot in bots} == {bot1, bot2}
    me = plan_client.get("/api/me").json()
    assert me["plan"]["max_smart_bots"] == 0
    assert me["usage"] == {"accounts": 3, "bots": 2, "smart_bots": 2}

    blocked_smart = start_bot(plan_client, accounts[2]["id"], "SMART")
    assert blocked_smart.status_code == 403
    assert "Smart bots" in blocked_smart.json()["message"]
    blocked_command = plan_client.post(
        f"/api/bots/{bot1}/commands", json={"action": "unfollow"}, headers=ORIGIN
    )
    assert blocked_command.status_code == 403
    assert "Smart commands" in blocked_command.json()["message"]

    afk = start_bot(plan_client, accounts[2]["id"], "CONNECTION")
    assert afk.status_code == 201, afk.text
    at_limit = plan_client.post(
        "/api/bots",
        json={"account_id": accounts[2]["id"], "host": "demo.example.com", "kind": "CONNECTION"},
        headers=ORIGIN,
    )
    assert at_limit.status_code == 409

    stopped = plan_client.delete(f"/api/bots/{bot1}", headers=ORIGIN)
    assert stopped.status_code == 204
    service = plan_client.app.state.service
    row = bot_row(plan_client, bot1)
    asyncio.run(service._restore(row))
    after = bot_row(plan_client, bot1)
    assert after["stopped_at"] is not None
    assert "auto-restore skipped" in after["last_error"]
    assert "client kind" in after["last_error"]
    assert bot1 not in service.bots.snapshot


def test_restore_respects_bot_limit_and_disabled_owner(plan_client):
    setup_admin(plan_client)
    created = create_invited(
        plan_client,
        "restore@example.com",
        quota_preset="starter",
        max_bots=2,
        max_smart_bots=0,
    )
    user_id = created["user"]["id"]
    logout(plan_client)
    accept(plan_client, created["url"])
    accounts = [demo_account(plan_client, f"Res{n}") for n in range(3)]
    first = start_bot(plan_client, accounts[0]["id"], "CONNECTION")
    second = start_bot(plan_client, accounts[1]["id"], "CONNECTION")
    assert first.status_code == 201 and second.status_code == 201
    bot1 = first.json()["bot_id"]
    assert plan_client.delete(f"/api/bots/{bot1}", headers=ORIGIN).status_code == 204
    third = start_bot(plan_client, accounts[2]["id"], "CONNECTION")
    assert third.status_code == 201
    service = plan_client.app.state.service
    assert len(service.bots.snapshot) == 2

    asyncio.run(service._restore(bot_row(plan_client, bot1)))
    after = bot_row(plan_client, bot1)
    assert after["stopped_at"] is not None
    assert "bot limit" in after["last_error"]
    assert bot1 not in service.bots.snapshot

    logout(plan_client)
    assert login_password(plan_client, "admin@example.com", ADMIN_PASSWORD).status_code == 200
    disabled = plan_client.post(f"/api/admin/users/{user_id}/disable", headers=ORIGIN)
    assert disabled.status_code == 200
    assert disabled.json()["bots_stopped"] == 2
    stopped_row = bot_row(plan_client, bot1)
    asyncio.run(service._restore(stopped_row))
    after_disable = bot_row(plan_client, bot1)
    assert after_disable["stopped_at"] is not None
    assert "not active" in after_disable["last_error"]
    assert service.bots.snapshot == {}


def test_botcraft_link_respects_account_limit(plan_client):
    register(plan_client, "linker@example.com", "Linker")
    accounts = [demo_account(plan_client, f"Link{n}") for n in range(3)]

    blocked = plan_client.post("/api/accounts/botcraft/start", headers=ORIGIN)
    assert blocked.status_code == 409
    assert "at most 3 linked accounts" in blocked.json()["message"]

    assert plan_client.delete(f"/api/accounts/{accounts[0]['id']}", headers=ORIGIN).status_code == 204
    start = plan_client.post("/api/accounts/botcraft/start", headers=ORIGIN)
    assert start.status_code == 201, start.text
    flow = start.json()
    assert flow["status"] in {"starting", "pending"}

    deadline = time.time() + 8
    current = flow
    while time.time() < deadline:
        response = plan_client.get(f"/api/accounts/botcraft/{flow['login_id']}")
        assert response.status_code == 200, response.text
        current = response.json()
        if current["status"] in {"success", "error"}:
            break
        time.sleep(0.2)

    assert current["status"] == "success", current
    assert current["account"] is not None
    assert current["account"]["auth_source"] == "botcraft"

    me = plan_client.get("/api/me").json()
    assert len(me["accounts"]) == 3
    assert me["accounts"][-1]["auth_source"] == "botcraft"
    assert me["accounts"][-1]["mc_token_expires_at"] == 0


def test_disabling_user_stops_bots_and_revokes_access(plan_client):
    setup_admin(plan_client)
    admin_id = plan_client.get("/api/me").json()["id"]
    created = create_invited(plan_client, "player@example.com", quota_preset="starter")
    user_id = created["user"]["id"]
    logout(plan_client)
    accept(plan_client, created["url"])
    accounts = [demo_account(plan_client, "Dis1"), demo_account(plan_client, "Dis2")]
    started = start_bot(plan_client, accounts[0]["id"], "CONNECTION")
    assert started.status_code == 201
    player_token = plan_client.cookies.get("bs_session")
    assert player_token
    raw = {"Cookie": f"bs_session={player_token}"}

    assert login_password(plan_client, "admin@example.com", ADMIN_PASSWORD).status_code == 200
    overview = plan_client.get("/api/admin/overview").json()
    assert overview["stats"]["bots"]["running"] == 1
    assert overview["stats"]["users"]["active"] == 2
    assert overview["stats"]["users"]["disabled"] == 0

    disabled = plan_client.post(f"/api/admin/users/{user_id}/disable", headers=ORIGIN)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["user"]["status"] == "disabled"
    assert disabled.json()["bots_stopped"] == 1
    assert plan_client.app.state.service.bots.snapshot == {}

    assert plan_client.get("/api/me", headers=raw).status_code == 401
    assert plan_client.get("/api/bots", headers=raw).status_code == 401
    blocked = login_password(plan_client, "player@example.com", USER_PASSWORD)
    assert blocked.status_code == 403
    assert "disabled" in blocked.json()["message"].lower()

    invite = plan_client.post(f"/api/admin/users/{user_id}/invite", headers=ORIGIN)
    assert invite.status_code == 409
    reset = plan_client.post(f"/api/admin/users/{user_id}/reset-password", headers=ORIGIN)
    assert reset.status_code == 409

    overview = plan_client.get("/api/admin/overview").json()
    assert overview["stats"]["users"]["disabled"] == 1
    assert overview["stats"]["users"]["active"] == 1
    assert overview["stats"]["bots"]["running"] == 0
    listed = {item["id"]: item for item in overview["users"]}[user_id]
    assert listed["status"] == "disabled" and listed["running_bots"] == 0
    actions = {entry["action"]: entry for entry in overview["audit"]}
    assert actions["user.disable"]["detail"]["bots_stopped"] == 1
    assert USER_PASSWORD not in json.dumps(overview["audit"])

    self_disable = plan_client.post(f"/api/admin/users/{admin_id}/disable", headers=ORIGIN)
    assert self_disable.status_code == 403

    enabled = plan_client.post(f"/api/admin/users/{user_id}/enable", headers=ORIGIN)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["user"]["status"] == "active"
    logout(plan_client)
    assert login_password(plan_client, "player@example.com", USER_PASSWORD).status_code == 200
    assert plan_client.get("/api/bots").json() == []
