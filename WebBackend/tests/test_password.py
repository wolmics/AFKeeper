# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.config import Config
from backend.main import create_app
from conftest import login

ORIGIN = {"Origin": "http://frontend.test"}
NAME = "alice"
OLD = "old-password-123"
NEW = "new-password-456"


def register(client: TestClient, username: str = NAME, password: str = OLD) -> str:
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": password},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    token = client.cookies.get("bs_session")
    assert token
    return token


def change(client: TestClient, current: str, new: str):
    return client.post(
        "/api/auth/password",
        json={"current_password": current, "new_password": new},
        headers=ORIGIN,
    )


def sign_in(client: TestClient, password: str):
    return client.post(
        "/api/auth/login",
        json={"username": NAME, "password": password},
        headers=ORIGIN,
    )


def test_change_password_requires_sign_in(client):
    response = client.post(
        "/api/auth/password",
        json={"current_password": OLD, "new_password": NEW},
        headers=ORIGIN,
    )
    assert response.status_code == 401


def test_change_password_requires_same_origin(client):
    register(client)
    response = client.post(
        "/api/auth/password",
        json={"current_password": OLD, "new_password": NEW},
        headers={"Origin": "http://evil.test"},
    )
    assert response.status_code == 403
    assert sign_in(client, OLD).status_code == 200


def test_wrong_current_password_is_rejected(client):
    register(client)
    response = change(client, "not-my-password", NEW)
    assert response.status_code == 403
    assert "current password" in response.json()["message"].lower()
    # The old password still works and the new one does not.
    assert sign_in(client, OLD).status_code == 200
    assert sign_in(client, NEW).status_code == 401


def test_new_password_policy(client):
    register(client)
    too_short = change(client, OLD, "short")
    assert too_short.status_code == 400
    assert "at least 10" in too_short.json()["message"]

    same = change(client, OLD, OLD)
    assert same.status_code == 400
    assert "different" in same.json()["message"]

    assert sign_in(client, OLD).status_code == 200


def test_change_password_revokes_old_sessions_and_rotates_cookie(client):
    first_session = register(client)
    # A second browser signing in gets its own cookie.
    assert sign_in(client, OLD).status_code == 200
    second_session = client.cookies.get("bs_session")
    assert second_session != first_session

    response = change(client, OLD, NEW)
    assert response.status_code == 200, response.text
    rotated = client.cookies.get("bs_session")
    assert rotated not in {first_session, second_session}

    # The browser that changed the password stays signed in.
    assert client.get("/api/me").status_code == 200

    # Both older cookies are dead.
    client.cookies.clear()
    for old_token in (first_session, second_session):
        replay = client.get("/api/me", headers={"Cookie": f"bs_session={old_token}"})
        assert replay.status_code == 401

    # The old password is refused; the new one signs in.
    assert sign_in(client, OLD).status_code == 401
    assert sign_in(client, NEW).status_code == 200


def test_password_hash_changes_after_update(client, app):
    register(client)
    import sqlite3

    def stored_hash() -> str:
        connection = sqlite3.connect(app.state.config.db_path)
        try:
            return connection.execute(
                "SELECT password_hash FROM users WHERE username = ?", (NAME,)
            ).fetchone()[0]
        finally:
            connection.close()

    before = stored_hash()
    assert before.startswith("scrypt$")
    assert OLD not in before
    assert change(client, OLD, NEW).status_code == 200
    after = stored_hash()
    assert after.startswith("scrypt$")
    assert after != before  # new random salt and digest
    assert NEW not in after


def test_user_without_password_cannot_change_password(client, app):
    """Users from the time when Microsoft was a website login."""
    login(client, "code-alice")
    with app.state.db.connect() as connection:
        connection.execute("UPDATE users SET username = NULL, password_hash = ''")
    me = client.get("/api/me").json()
    assert me["has_password"] is False
    response = change(client, "anything-at-all", NEW)
    assert response.status_code == 400
    assert "no password" in response.json()["message"].lower()


def test_password_account_reports_has_password(client):
    register(client)
    me = client.get("/api/me").json()
    assert me["has_password"] is True


def test_change_password_is_rate_limited(tmp_path, fake_microsoft, fake_botserver):
    config = Config(
        env="test",
        public_url="http://testserver",
        frontend_url="http://frontend.test",
        db_path=str(tmp_path / "limited.db"),
        encryption_key=b"k" * 32,
        botserver_url="ws://127.0.0.1:1",
        botserver_token="bot-token",
        cookie_secure=False,
        allowed_origins=("http://frontend.test",),
        auth_start_rate_limit=10_000,
        password_change_rate_limit=2,
        supervisor_interval_s=3600,
        ms_client_id="test-client-id",
        ms_redirect_uri="http://testserver/api/auth/microsoft/callback",
        registration_enabled=True,
    )
    app = create_app(config, microsoft=fake_microsoft, botserver=fake_botserver)
    with TestClient(app) as limited:
        register(limited)
        assert change(limited, "wrong-password", NEW).status_code == 403
        assert change(limited, "wrong-password", NEW).status_code == 403
        blocked = change(limited, OLD, NEW)
        assert blocked.status_code == 429
        assert "too many" in blocked.json()["message"].lower()
        # Even the correct password is blocked while the limit is active.
        assert sign_in(limited, OLD).status_code == 200
