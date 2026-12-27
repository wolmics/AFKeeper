# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from backend import users
from backend.config import Config
from backend.db import Database, now
from backend.errors import Conflict, ServiceError
from backend.main import create_app
from backend.security import token_hash
from conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    ORIGIN,
    SETUP_TOKEN,
    USER_PASSWORD,
    accept_link,
    complete_microsoft,
    create_invited,
    login,
    session_token,
    setup_admin,
    sign_in,
    start_microsoft,
    token_from_url,
)

NEW_PASSWORD = "brand-new-password-789"


def logout(client: TestClient) -> None:
    assert client.post("/api/auth/logout", headers=ORIGIN).status_code == 200


def use_token(client: TestClient, token: str) -> None:
    """Send requests with exactly this session cookie."""
    client.cookies.clear()
    client.cookies.set("bs_session", token)


def switch(
    client: TestClient, email: str = ADMIN_EMAIL, password: str = ADMIN_PASSWORD
) -> None:
    """Replace the browser session with a fresh password login."""
    client.cookies.clear()
    sign_in(client, email, password)


def rows(app, sql: str, params: tuple = ()) -> list[dict]:
    connection = sqlite3.connect(app.state.config.db_path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    finally:
        connection.close()


def test_setup_requires_token_and_only_once(client, app):
    assert client.get("/api/health").json()["setup_required"] is True

    wrong = client.post(
        "/api/auth/setup",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "setup_token": "wrong"},
        headers=ORIGIN,
    )
    assert wrong.status_code == 403

    not_allowed = client.post(
        "/api/auth/setup",
        json={
            "email": "other@example.com",
            "password": ADMIN_PASSWORD,
            "setup_token": SETUP_TOKEN,
        },
        headers=ORIGIN,
    )
    assert not_allowed.status_code == 403
    assert "ADMIN_EMAILS" in not_allowed.json()["message"]

    weak = client.post(
        "/api/auth/setup",
        json={"email": ADMIN_EMAIL, "password": "short", "setup_token": SETUP_TOKEN},
        headers=ORIGIN,
    )
    assert weak.status_code == 400

    setup_admin(client)
    me = client.get("/api/me").json()
    assert me["is_admin"] is True
    assert "tier" not in me
    assert me["plan"]["preset"] == "full"
    assert me["plan"]["max_smart_bots"] == 10
    assert client.get("/api/health").json()["setup_required"] is False

    again = client.post(
        "/api/auth/setup",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "setup_token": SETUP_TOKEN},
        headers=ORIGIN,
    )
    assert again.status_code == 409
    assert "already" in again.json()["message"].lower()

    audit = rows(app, "SELECT * FROM audit_log ORDER BY id")
    assert audit[-1]["action"] == "admin.setup"
    assert audit[-1]["actor_label"] == ADMIN_EMAIL
    dump = json.dumps(audit)
    assert ADMIN_PASSWORD not in dump and SETUP_TOKEN not in dump

    logout(client)
    sign_in(client)


def test_registration_is_opt_in_and_never_grants_admin(
    tmp_path, fake_microsoft, fake_botserver
):
    base = dict(
        env="test",
        public_url="http://testserver",
        frontend_url="http://frontend.test",
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="bot-token",
        cookie_secure=False,
        allowed_origins=("http://frontend.test",),
        auth_start_rate_limit=10_000,
        supervisor_interval_s=3600,
        microsoft_signin=True,
        ms_client_id="test-client-id",
        ms_redirect_uri="http://testserver/api/auth/microsoft/callback",
        admin_emails=(ADMIN_EMAIL, "second@example.com"),
        admin_setup_token=SETUP_TOKEN,
    )
    closed_config = Config(db_path=str(tmp_path / "closed.db"), **base)
    assert closed_config.registration_enabled is False
    app = create_app(closed_config, microsoft=fake_microsoft, botserver=fake_botserver)
    with TestClient(app) as closed:
        health = closed.get("/api/health").json()
        assert health["registration"] is False
        assert health["setup_required"] is True
        refused = closed.post(
            "/api/auth/register",
            json={"email": "second@example.com", "password": USER_PASSWORD},
            headers=ORIGIN,
        )
        assert refused.status_code == 403
        assert "invite" in refused.json()["message"].lower()

        setup_admin(closed)
        created = create_invited(closed, "invited@example.com")
        logout(closed)
        accept_link(closed, created["url"])
        me = closed.get("/api/me").json()
        assert me["email"] == "invited@example.com"
        assert me["is_admin"] is False
        assert me["plan"]["preset"] == "starter"

    open_config = replace(
        closed_config,
        db_path=str(tmp_path / "open.db"),
        registration_enabled=True,
    )
    app = create_app(open_config, microsoft=fake_microsoft, botserver=fake_botserver)
    with TestClient(app) as open_client:
        registered = open_client.post(
            "/api/auth/register",
            json={
                "email": "second@example.com",
                "password": USER_PASSWORD,
                "display_name": "Second",
            },
            headers=ORIGIN,
        )
        assert registered.status_code == 200, registered.text
        me = open_client.get("/api/me").json()
        assert me["is_admin"] is False
        assert me["plan"]["preset"] == "starter"
        assert me["plan"]["max_smart_bots"] == 0
        assert open_client.get("/api/admin/overview").status_code == 403


def test_admin_creates_user_with_one_time_invite(client, app):
    setup_admin(client)
    created = create_invited(
        client, "player@example.com", display_name="Player", quota_preset="starter"
    )
    assert created["purpose"] == "invite"
    assert created["url"].startswith("http://frontend.test/?invite=")
    assert created["expires_at"] > time.time()
    user = created["user"]
    assert user["status"] == "invited"
    assert user["email"] == "player@example.com"
    assert user["display_name"] == "Player"
    assert user["quota_preset"] == "starter"
    assert (user["max_accounts"], user["max_bots"], user["max_smart_bots"]) == (3, 3, 0)
    assert user["is_admin"] is False
    assert user["has_password"] is False

    token = token_from_url(created["url"])
    stored = rows(app, "SELECT * FROM user_tokens")
    assert len(stored) == 1
    assert stored[0]["purpose"] == "invite"
    assert stored[0]["token_hash"] == token_hash(token)
    assert stored[0]["token_hash"] != token
    assert stored[0]["used_at"] is None
    assert stored[0]["created_by"] == rows(
        app, "SELECT id FROM users WHERE email = ?", (ADMIN_EMAIL,)
    )[0]["id"]

    user_row = rows(app, "SELECT * FROM users WHERE email = ?", ("player@example.com",))[0]
    assert user_row["password_hash"] == ""
    assert user_row["last_login_at"] is None

    audit = rows(app, "SELECT * FROM audit_log ORDER BY id")
    entry = audit[-1]
    assert entry["action"] == "user.create"
    assert entry["actor_label"] == ADMIN_EMAIL
    assert entry["target_label"] == "player@example.com"
    detail = json.loads(entry["detail"])
    assert detail["quota_preset"] == "starter"
    dump = json.dumps(stored) + json.dumps(audit)
    assert token not in dump
    assert USER_PASSWORD not in dump
    assert "password" not in detail

    logout(client)
    early = client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": USER_PASSWORD},
        headers=ORIGIN,
    )
    assert early.status_code == 401

    info = client.get(f"/api/auth/invites/{token}")
    assert info.status_code == 200, info.text
    assert info.json()["purpose"] == "invite"
    assert info.json()["email"] == "player@example.com"
    assert info.json()["display_name"] == "Player"
    assert info.json()["expires_at"] == created["expires_at"]
    assert client.get("/api/auth/invites/nope").status_code == 404

    hostile = client.post(
        f"/api/auth/invites/{token}",
        json={"password": USER_PASSWORD},
        headers={"Origin": "http://evil.test"},
    )
    assert hostile.status_code == 403
    short = client.post(
        f"/api/auth/invites/{token}", json={"password": "short"}, headers=ORIGIN
    )
    assert short.status_code == 400
    assert "at least 10" in short.json()["message"]

    accepted = accept_link(client, created["url"])
    assert accepted["purpose"] == "invite"
    me = client.get("/api/me").json()
    assert me["email"] == "player@example.com"
    assert me["is_admin"] is False
    assert me["has_password"] is True
    assert me["plan"]["preset"] == "starter"

    assert client.get(f"/api/auth/invites/{token}").status_code == 404
    reused = client.post(
        f"/api/auth/invites/{token}", json={"password": USER_PASSWORD}, headers=ORIGIN
    )
    assert reused.status_code == 400

    user_after = rows(app, "SELECT * FROM users WHERE email = ?", ("player@example.com",))[0]
    assert user_after["status"] == "active"
    assert user_after["password_hash"].startswith("scrypt$")
    assert USER_PASSWORD not in user_after["password_hash"]
    assert rows(app, "SELECT * FROM user_tokens") == []
    assert rows(app, "SELECT * FROM audit_log ORDER BY id")[-1]["action"] == "auth.invite_accepted"

    logout(client)
    assert client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": "wrong-password-123"},
        headers=ORIGIN,
    ).status_code == 401
    sign_in(client, "player@example.com", USER_PASSWORD)
    assert client.get("/api/me").status_code == 200

    logout(client)
    sign_in(client)
    duplicate = client.post(
        "/api/admin/users",
        json={"email": "PLAYER@example.com", "quota_preset": "starter"},
        headers=ORIGIN,
    )
    assert duplicate.status_code == 409


def test_admin_create_validates_preset_and_limits(client):
    setup_admin(client)
    bad_preset = client.post(
        "/api/admin/users", json={"email": "a@example.com", "quota_preset": "gold"},
        headers=ORIGIN,
    )
    assert bad_preset.status_code == 400
    assert "preset" in bad_preset.json()["message"].lower()

    bad_limits = client.post(
        "/api/admin/users",
        json={
            "email": "b@example.com",
            "quota_preset": "standard",
            "max_bots": 4,
            "max_smart_bots": 5,
        },
        headers=ORIGIN,
    )
    assert bad_limits.status_code == 400
    assert "cannot be higher" in bad_limits.json()["message"]

    not_email = client.post(
        "/api/admin/users", json={"email": "not-an-email"}, headers=ORIGIN
    )
    assert not_email.status_code == 400

    created = create_invited(
        client,
        "custom@example.com",
        quota_preset="standard",
        max_bots=4,
        max_smart_bots=4,
    )
    user = created["user"]
    assert user["quota_preset"] == "standard"
    assert (user["max_accounts"], user["max_bots"], user["max_smart_bots"]) == (10, 4, 4)
    duplicate = client.post(
        "/api/admin/users", json={"email": "CUSTOM@example.com"}, headers=ORIGIN
    )
    assert duplicate.status_code == 409

    logout(client)
    accept_link(client, created["url"])
    me = client.get("/api/me").json()
    assert me["plan"]["preset"] == "standard"
    assert me["plan"]["name"] == "Standard"
    assert me["plan"]["max_accounts"] == 10
    assert me["plan"]["max_bots"] == 4
    assert me["plan"]["max_smart_bots"] == 4
    assert me["plan"]["allowed_kinds"] == ["CONNECTION", "SMART"]
    assert me["plan"]["can_send_commands"] is True
    assert me["plan"]["commands"] == ["follow", "unfollow", "goto", "say", "cancel"]


def test_invite_regeneration_and_rules(client):
    setup_admin(client)
    first = create_invited(client, "first@example.com")
    old_token = token_from_url(first["url"])
    regenerated = client.post(
        f"/api/admin/users/{first['user']['id']}/invite", headers=ORIGIN
    )
    assert regenerated.status_code == 200, regenerated.text
    body = regenerated.json()
    assert body["purpose"] == "invite"
    assert body["expires_at"] > time.time()
    new_token = token_from_url(body["url"])
    assert new_token != old_token
    assert client.get(f"/api/auth/invites/{old_token}").status_code == 404
    assert client.get(f"/api/auth/invites/{new_token}").status_code == 200

    logout(client)
    accept_link(client, body["url"])
    assert client.get("/api/me").status_code == 200

    logout(client)
    sign_in(client)
    active_invite = client.post(
        f"/api/admin/users/{first['user']['id']}/invite", headers=ORIGIN
    )
    assert active_invite.status_code == 409
    assert "already has a password" in active_invite.json()["message"]

    second = create_invited(client, "second@example.com")
    early_reset = client.post(
        f"/api/admin/users/{second['user']['id']}/reset-password", headers=ORIGIN
    )
    assert early_reset.status_code == 409
    assert "invite" in early_reset.json()["message"].lower()

    client.post(f"/api/admin/users/{second['user']['id']}/disable", headers=ORIGIN)
    disabled_invite = client.post(
        f"/api/admin/users/{second['user']['id']}/invite", headers=ORIGIN
    )
    assert disabled_invite.status_code == 409
    disabled_reset = client.post(
        f"/api/admin/users/{second['user']['id']}/reset-password", headers=ORIGIN
    )
    assert disabled_reset.status_code == 409


def test_password_reset_link_rotates_password_and_revokes_sessions(client, app):
    setup_admin(client)
    created = create_invited(client, "player@example.com", quota_preset="starter")
    user_id = created["user"]["id"]
    logout(client)
    accept_link(client, created["url"])
    first_session = session_token(client)
    sign_in(client, "player@example.com", USER_PASSWORD)
    second_session = session_token(client)
    assert first_session != second_session
    assert client.get("/api/me", headers={"Cookie": f"bs_session={first_session}"}).status_code == 200

    sign_in(client)
    reset = client.post(f"/api/admin/users/{user_id}/reset-password", headers=ORIGIN)
    assert reset.status_code == 200, reset.text
    body = reset.json()
    assert body["purpose"] == "reset"
    assert "?reset=" in body["url"]
    token = token_from_url(body["url"], "reset")
    assert not any(row["purpose"] == "invite" for row in rows(app, "SELECT * FROM user_tokens"))

    overview = client.get("/api/admin/overview").json()
    assert overview["stats"]["users"]["reset_required"] == 1
    listed = {item["id"]: item for item in overview["users"]}[user_id]
    assert listed["reset_pending"] is True

    info = client.get(f"/api/auth/invites/{token}")
    assert info.status_code == 200
    assert info.json()["purpose"] == "reset"
    assert info.json()["email"] == "player@example.com"

    short = client.post(
        f"/api/auth/invites/{token}", json={"password": "short"}, headers=ORIGIN
    )
    assert short.status_code == 400
    accepted = accept_link(client, body["url"], password=NEW_PASSWORD)
    assert accepted["purpose"] == "reset"
    me = client.get("/api/me").json()
    assert me["email"] == "player@example.com"
    assert "tier" not in me

    for old in (first_session, second_session):
        use_token(client, old)
        assert client.get("/api/me").status_code == 401

    assert client.get(f"/api/auth/invites/{token}").status_code == 404
    reused = client.post(
        f"/api/auth/invites/{token}", json={"password": NEW_PASSWORD}, headers=ORIGIN
    )
    assert reused.status_code == 400

    client.cookies.clear()
    assert client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": USER_PASSWORD},
        headers=ORIGIN,
    ).status_code == 401
    switch(client, "player@example.com", NEW_PASSWORD)
    switch(client)

    overview = client.get("/api/admin/overview").json()
    assert overview["stats"]["users"]["reset_required"] == 0
    listed = {item["id"]: item for item in overview["users"]}[user_id]
    assert listed["reset_pending"] is False
    actions = {entry["action"] for entry in overview["audit"]}
    assert {"user.reset_password", "auth.password_reset"} <= actions
    dump = json.dumps(overview["audit"])
    for secret in (USER_PASSWORD, NEW_PASSWORD, token):
        assert secret not in dump and secret not in json.dumps(rows(app, "SELECT * FROM user_tokens"))


def test_disable_enable_and_session_rules(client, app, fake_botserver):
    setup_admin(client)
    admin_id = client.get("/api/me").json()["id"]
    created = create_invited(client, "player@example.com", quota_preset="full")
    user_id = created["user"]["id"]
    logout(client)
    accept_link(client, created["url"])
    player_token = session_token(client)

    flow = start_microsoft(client, "link", "code-bob")
    done = complete_microsoft(client, flow, "code-bob")
    assert done["status"] == "complete", done
    account_id = done["account_id"]
    bot = client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", "kind": "CONNECTION"},
        headers=ORIGIN,
    )
    assert bot.status_code == 201, bot.text
    assert fake_botserver.snapshot

    sign_in(client)
    reset = client.post(f"/api/admin/users/{user_id}/reset-password", headers=ORIGIN)
    assert reset.status_code == 200
    reset_token = token_from_url(reset.json()["url"], "reset")

    disabled = client.post(f"/api/admin/users/{user_id}/disable", headers=ORIGIN)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["user"]["status"] == "disabled"
    assert disabled.json()["bots_stopped"] == 1
    assert fake_botserver.snapshot == {}

    use_token(client, player_token)
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/bots").status_code == 401
    switch(client)
    blocked = client.post(
        "/api/auth/login",
        json={"email": "player@example.com", "password": USER_PASSWORD},
        headers=ORIGIN,
    )
    assert blocked.status_code == 403
    assert "disabled" in blocked.json()["message"].lower()

    assert client.get(f"/api/auth/invites/{reset_token}").status_code == 404
    stale_reset = client.post(
        f"/api/auth/invites/{reset_token}", json={"password": NEW_PASSWORD}, headers=ORIGIN
    )
    assert stale_reset.status_code == 400
    early_invite = client.post(f"/api/admin/users/{user_id}/invite", headers=ORIGIN)
    assert early_invite.status_code == 409
    early_reset = client.post(f"/api/admin/users/{user_id}/reset-password", headers=ORIGIN)
    assert early_reset.status_code == 409

    enabled = client.post(f"/api/admin/users/{user_id}/enable", headers=ORIGIN)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["user"]["status"] == "active"
    sign_in(client, "player@example.com", USER_PASSWORD)
    assert client.get("/api/bots").json() == []

    sign_in(client)
    self_disable = client.post(f"/api/admin/users/{admin_id}/disable", headers=ORIGIN)
    assert self_disable.status_code == 403
    assert "your own" in self_disable.json()["message"].lower()

    overview = client.get("/api/admin/overview").json()
    actions = {entry["action"] for entry in overview["audit"]}
    assert {"user.create", "user.disable", "user.enable", "user.reset_password"} <= actions
    dump = json.dumps(overview["audit"])
    assert USER_PASSWORD not in dump and NEW_PASSWORD not in dump
    assert reset_token not in dump


def test_disable_user_without_password_can_receive_invite_on_enable(client):
    setup_admin(client)
    created = create_invited(client, "newbie@example.com")
    user_id = created["user"]["id"]
    disabled = client.post(f"/api/admin/users/{user_id}/disable", headers=ORIGIN)
    assert disabled.status_code == 200
    assert disabled.json()["user"]["status"] == "disabled"
    assert client.post(f"/api/admin/users/{user_id}/invite", headers=ORIGIN).status_code == 409

    enabled = client.post(f"/api/admin/users/{user_id}/enable", headers=ORIGIN)
    assert enabled.status_code == 200
    assert enabled.json()["user"]["status"] == "active"
    assert enabled.json()["user"]["has_password"] is False
    blocked = client.post(
        "/api/auth/login",
        json={"email": "newbie@example.com", "password": USER_PASSWORD},
        headers=ORIGIN,
    )
    assert blocked.status_code == 401

    invite = client.post(f"/api/admin/users/{user_id}/invite", headers=ORIGIN)
    assert invite.status_code == 200, invite.text
    logout(client)
    accept_link(client, invite.json()["url"])
    assert client.get("/api/me").json()["email"] == "newbie@example.com"


def test_roles_last_admin_guard_and_revoke_sessions(client, app):
    setup_admin(client)
    admin1_id = client.get("/api/me").json()["id"]
    self_demote = client.patch(
        f"/api/admin/users/{admin1_id}", json={"is_admin": False}, headers=ORIGIN
    )
    assert self_demote.status_code == 403
    assert client.post(f"/api/admin/users/{admin1_id}/disable", headers=ORIGIN).status_code == 403
    self_reset = client.post(
        f"/api/admin/users/{admin1_id}/reset-password", headers=ORIGIN
    )
    assert self_reset.status_code == 403
    assert "settings" in self_reset.json()["message"].lower()
    assert rows(app, "SELECT * FROM user_tokens WHERE purpose = 'reset'") == []

    second = create_invited(client, "admin2@example.com", is_admin=True, quota_preset="full")
    admin2_id = second["user"]["id"]
    assert second["user"]["is_admin"] is True
    logout(client)
    accept_link(client, second["url"])
    assert client.get("/api/me").json()["is_admin"] is True
    assert client.get("/api/admin/overview").status_code == 200

    third = create_invited(client, "user3@example.com", quota_preset="starter")
    user3_id = third["user"]["id"]
    logout(client)
    accept_link(client, third["url"])
    assert client.get("/api/me").json()["is_admin"] is False
    assert client.get("/api/admin/overview").status_code == 403
    user3_token = session_token(client)

    switch(client)
    revoked = client.post(f"/api/admin/users/{user3_id}/revoke-sessions", headers=ORIGIN)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["sessions_revoked"] >= 1
    use_token(client, user3_token)
    assert client.get("/api/me").status_code == 401
    switch(client, "user3@example.com", USER_PASSWORD)
    assert client.get("/api/me").status_code == 200

    switch(client, "admin2@example.com", USER_PASSWORD)
    admin2_token = session_token(client)
    switch(client)
    demoted = client.patch(
        f"/api/admin/users/{admin2_id}", json={"is_admin": False}, headers=ORIGIN
    )
    assert demoted.status_code == 200, demoted.text
    assert demoted.json()["user"]["is_admin"] is False
    use_token(client, admin2_token)
    assert client.get("/api/me").json()["is_admin"] is False
    assert client.get("/api/admin/overview").status_code == 403
    switch(client)
    restored = client.patch(
        f"/api/admin/users/{admin2_id}", json={"is_admin": True}, headers=ORIGIN
    )
    assert restored.status_code == 200
    assert restored.json()["user"]["is_admin"] is True

    empty = client.patch(f"/api/admin/users/{user3_id}", json={}, headers=ORIGIN)
    assert empty.status_code == 400
    bad_preset = client.patch(
        f"/api/admin/users/{user3_id}", json={"quota_preset": "gold"}, headers=ORIGIN
    )
    assert bad_preset.status_code == 400
    bad_limits = client.patch(
        f"/api/admin/users/{user3_id}",
        json={"max_bots": 1, "max_smart_bots": 2},
        headers=ORIGIN,
    )
    assert bad_limits.status_code == 400

    switch(client, "admin2@example.com", USER_PASSWORD)
    changed = client.patch(
        f"/api/admin/users/{admin1_id}", json={"quota_preset": "standard"}, headers=ORIGIN
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["user"]["quota_preset"] == "standard"

    db = Database(app.state.config.db_path)
    users.update_user(db, admin1_id, is_admin=False)
    with pytest.raises(Conflict):
        users.update_user(db, admin2_id, is_admin=False)
    fake_actor = users.get_user(db, admin1_id)
    with pytest.raises(Conflict):
        users.disable_user(db, fake_actor, admin2_id)
    still_admin = users.get_user(db, admin2_id)
    assert still_admin.is_admin is True and still_admin.status == "active"

    overview = client.get("/api/admin/overview").json()
    action_names = {entry["action"] for entry in overview["audit"]}
    assert {"user.revoke_sessions", "user.update"} <= action_names


def test_disabled_microsoft_user_cannot_sign_in_again(client, app):
    login(client, "code-alice")
    me = client.get("/api/me").json()
    alice_id = me["id"]
    assert me["plan"]["preset"] == "full"
    logout(client)
    setup_admin(client)
    disabled = client.post(f"/api/admin/users/{alice_id}/disable", headers=ORIGIN)
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["user"]["status"] == "disabled"
    logout(client)

    flow = start_microsoft(client, "login", "code-alice")
    done = complete_microsoft(client, flow, "code-alice")
    assert done["status"] == "error", done
    assert "disabled" in done["error"].lower()
    assert client.get("/api/me").status_code == 401

    sign_in(client)
    enabled = client.post(f"/api/admin/users/{alice_id}/enable", headers=ORIGIN)
    assert enabled.status_code == 200
    logout(client)
    login(client, "code-alice")
    me = client.get("/api/me").json()
    assert me["id"] == alice_id
    assert me["is_admin"] is False
    assert [account["mc_name"] for account in me["accounts"]] == ["Alice"]


def test_microsoft_link_respects_max_accounts(client):
    setup_admin(client)
    created = create_invited(
        client, "linker@example.com", quota_preset="starter", max_accounts=1
    )
    logout(client)
    accept_link(client, created["url"])
    flow = start_microsoft(client, "link", "code-alice")
    done = complete_microsoft(client, flow, "code-alice")
    assert done["status"] == "complete", done
    assert len(client.get("/api/me").json()["accounts"]) == 1

    client.app.state.microsoft.identity = "code-bob"
    blocked = client.post("/api/auth/microsoft/start", json={"mode": "link"})
    assert blocked.status_code == 409
    assert "at most 1 linked accounts" in blocked.json()["message"]


def test_expired_invite_link_is_refused(client, app):
    setup_admin(client)
    created = create_invited(client, "late@example.com")
    token = token_from_url(created["url"])
    connection = sqlite3.connect(app.state.config.db_path)
    connection.execute("UPDATE user_tokens SET expires_at = 0")
    connection.commit()
    connection.close()

    assert client.get(f"/api/auth/invites/{token}").status_code == 404
    refused = client.post(
        f"/api/auth/invites/{token}", json={"password": USER_PASSWORD}, headers=ORIGIN
    )
    assert refused.status_code == 400
    assert "expired" in refused.json()["message"].lower()
    assert rows(app, "SELECT * FROM user_tokens")[0]["used_at"] is None

    from backend import user_tokens
    db = Database(app.state.config.db_path)
    with pytest.raises(ServiceError):
        user_tokens.accept(db, app.state.config, token, password=USER_PASSWORD)
    assert now() > 0
