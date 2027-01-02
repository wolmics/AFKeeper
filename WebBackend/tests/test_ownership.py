# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Who gets an account, what it may run, and who can see it."""

from __future__ import annotations

import json

from conftest import (
    ORIGIN,
    USER_PASSWORD,
    accept_link,
    create_invited,
    login,
    setup_admin,
    sign_in,
    sign_up,
    start_microsoft,
    token_from_url,
)

from backend import __main__ as cli
from backend import api, registration, users


def rows(app, sql: str, params: tuple = ()) -> list[dict]:
    with app.state.db.connect() as connection:
        return [dict(row) for row in connection.execute(sql, params).fetchall()]


def start(client, account_id: str, host: str, kind: str = "CONNECTION", port: int = 25565):
    return client.post(
        "/api/bots",
        json={"account_id": account_id, "host": host, "port": port, "kind": kind},
        headers=ORIGIN,
    )


def set_registration(client, **changes):
    payload = {
        "enabled": True, "max_accounts": 3, "max_bots": 3, "max_smart_bots": 0, **changes,
    }
    return client.post("/api/admin/registration", json=payload, headers=ORIGIN)


# -- registration -----------------------------------------------------------


def test_admin_opens_registration_and_sets_its_limits(client, app):
    setup_admin(client)
    closed = set_registration(client, enabled=False)
    assert closed.status_code == 200, closed.text
    assert client.get("/api/health").json()["registration"] is False
    payload = {"username": "new", "password": USER_PASSWORD}
    assert client.post("/api/auth/register", json=payload).status_code == 403

    opened = set_registration(client, max_accounts=2, max_bots=5, max_smart_bots=1)
    assert opened.json()["registration"]["max_bots"] == 5
    assert client.get("/api/admin/overview").json()["registration"] == opened.json()["registration"]
    # Stored, so it does not depend on this process or the settings file.
    assert registration.load(app.state.db, app.state.config).max_bots == 5

    assert client.post("/api/auth/register", json=payload).status_code == 200
    me = client.get("/api/me").json()
    plan = me["plan"]
    assert (plan["max_accounts"], plan["max_bots"], plan["max_smart_bots"]) == (2, 5, 1)
    assert me["is_admin"] is False
    assert set_registration(client).status_code == 403

    audit = rows(app, "SELECT action FROM audit_log WHERE action = 'registration.update'")
    assert len(audit) == 2


def test_registration_limits_are_checked(client):
    setup_admin(client)
    assert set_registration(client, max_bots=1, max_smart_bots=2).status_code == 400
    assert set_registration(client, max_accounts=None).status_code == 422
    assert set_registration(client, max_bots=-1).status_code == 422


def test_settings_saved_while_presets_existed_still_load(client, app):
    with app.state.db.connect() as connection:
        connection.execute(
            "INSERT INTO meta(key, value) VALUES('registration', ?)",
            (json.dumps({"enabled": True, "quota_preset": "full", "max_accounts": 20,
                         "max_bots": 10, "max_smart_bots": 10}),),
        )
    settings = registration.load(app.state.db, app.state.config)
    assert (settings.enabled, settings.max_accounts, settings.max_smart_bots) == (True, 20, 10)


def test_user_names_are_unique_and_case_does_not_matter(client):
    def register(name, password=USER_PASSWORD):
        return client.post(
            "/api/auth/register", json={"username": name, "password": password}
        )

    assert register("Alice_1").status_code == 200
    assert client.get("/api/me").json()["username"] == "Alice_1"
    for taken in ("Alice_1", "alice_1", " ALICE_1 "):
        assert register(taken).status_code == 409
    same = register("some-long-name", "Some-Long-Name")
    assert same.status_code == 400 and "user name" in same.json()["message"]
    client.cookies.clear()
    sign_in(client, "aLICE_1", USER_PASSWORD)
    assert client.get("/api/me").json()["username"] == "Alice_1"


# -- failed logins ----------------------------------------------------------


def try_login(client, name, password="wrong-password-123"):
    return client.post("/api/auth/login", json={"username": name, "password": password})


def test_password_guessing_is_stopped_for_known_and_unknown_names(client):
    sign_up(client, "alice")
    sign_up(client, "bobby")
    for name in ("alice", "nobody"):
        for attempt in range(10):
            # Upper and lower case count as the same name.
            wrong = try_login(client, name.upper() if attempt % 2 else name)
            assert wrong.status_code == 401
            assert wrong.json()["message"] == "wrong user name or password"
        assert try_login(client, name).status_code == 429
    assert try_login(client, "alice", USER_PASSWORD).status_code == 429
    # Others can still sign in from the same address.
    assert try_login(client, "bobby", USER_PASSWORD).status_code == 200


def test_a_correct_login_clears_the_failures(client):
    sign_up(client, "alice")
    for _ in range(3):
        for _ in range(9):
            assert try_login(client, "alice").status_code == 401
        assert try_login(client, "alice", USER_PASSWORD).status_code == 200


def test_failures_from_many_addresses_add_up(client, app, monkeypatch):
    sign_up(client, "alice")
    for n in range(50):
        monkeypatch.setattr(api, "_client_ip", lambda request, n=n: f"10.0.0.{n}")
        assert try_login(client, "alice").status_code == 401
    monkeypatch.setattr(api, "_client_ip", lambda request: "10.0.1.1")
    assert try_login(client, "alice", USER_PASSWORD).status_code == 429


# -- instances --------------------------------------------------------------


def test_one_account_runs_several_instances_up_to_the_users_limit(client, app):
    login(client, "code-alice")
    with app.state.db.connect() as connection:
        connection.execute("UPDATE users SET max_bots = 3, max_smart_bots = 1")
    account_id = client.get("/api/accounts").json()[0]["id"]

    assert start(client, account_id, "one.example.com").status_code == 201
    assert start(client, account_id, "two.example.com", "SMART").status_code == 201
    # The same server again, however it is written, would only kick the first.
    for host in ("one.example.com", "ONE.example.com", "one.example.com."):
        again = start(client, account_id, host)
        assert again.status_code == 409
        assert "already has an instance on that server" in again.json()["message"]
    smart = start(client, account_id, "three.example.com", "SMART")
    assert smart.status_code == 409 and "Smart" in smart.json()["message"]
    assert start(client, account_id, "one.example.com", port=25566).status_code == 201
    over = start(client, account_id, "four.example.com")
    assert over.status_code == 409 and "at most 3 instances" in over.json()["message"]

    bots = client.get("/api/bots").json()
    assert len(bots) == 3 and {bot["account_id"] for bot in bots} == {account_id}
    # Stopping one leaves the others alone and frees its place.
    assert client.delete(f"/api/bots/{bots[0]['bot_id']}", headers=ORIGIN).status_code == 204
    assert start(client, account_id, "four.example.com").status_code == 201


def test_chat_lines_say_which_server_they_came_from(client, app):
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]
    service = app.state.service
    for host in ("one.example.com", "two.example.com"):
        bot = start(client, account_id, host).json()
        client.portal.call(
            service.on_event,
            {"type": "event.chat", "bot_id": bot["bot_id"],
             "data": {"sender": "Bob", "message": "hi from " + host}},
        )
    lines = client.get(f"/api/accounts/{account_id}/chat").json()
    assert [(line["server"], line["message"]) for line in lines] == [
        ("one.example.com:25565", "hi from one.example.com"),
        ("two.example.com:25565", "hi from two.example.com"),
    ]


# -- privacy ----------------------------------------------------------------


def test_admin_gets_counts_but_nothing_about_other_users_accounts(client, app, fake_botserver):
    login(client, "code-alice")
    account = client.get("/api/accounts").json()[0]
    bot = start(client, account["id"], "secret-server.example.com").json()
    fake_botserver.snapshot[bot["bot_id"]].update(
        name="Alice", pos=[123.5, 64.0, -9.0], error="kicked from base"
    )
    setup_admin(client)

    overview = client.get("/api/admin/overview").json()
    assert overview["stats"]["bots"]["running"] == 1
    listed = {user["username"]: user for user in overview["users"]}["code-alice"]
    assert (listed["accounts"], listed["running_bots"]) == (1, 1)
    dump = json.dumps(overview)
    for secret in (
        "secret-server", '"Alice"', "uuid-alice", "123.5", "kicked from base",
        account["id"], bot["bot_id"], "rt:", "mc:",
    ):
        assert secret not in dump, secret

    for method, path in (
        ("GET", f"/api/accounts/{account['id']}/chat"),
        ("DELETE", f"/api/accounts/{account['id']}"),
        ("GET", f"/api/bots/{bot['bot_id']}"),
        ("DELETE", f"/api/bots/{bot['bot_id']}"),
    ):
        # 404 either way: not even "it exists" or "it is running".
        assert client.request(method, path, headers=ORIGIN).status_code == 404, path
    command = client.post(
        f"/api/bots/{bot['bot_id']}/commands", json={"action": "cancel"}, headers=ORIGIN
    )
    assert command.status_code in {404, 403}
    assert start(client, account["id"], "x.example.com").status_code == 404
    assert client.get("/api/accounts").json() == []


def test_a_password_link_never_opens_the_linked_accounts(client, app, fake_botserver):
    """An admin could open the reset link themselves."""
    login(client, "code-alice")
    account_id = client.get("/api/accounts").json()[0]["id"]
    assert start(client, account_id, "mc.example.com").status_code == 201
    alice_id = client.get("/api/me").json()["id"]
    setup_admin(client)
    link = client.post(f"/api/admin/users/{alice_id}/reset-password", headers=ORIGIN).json()
    assert len(rows(app, "SELECT id FROM accounts")) == 1  # creating it changes nothing

    # A refused password must not cost the user anything either.
    token = token_from_url(link["url"], "reset")
    short = client.post(f"/api/auth/invites/{token}", json={"password": "x"}, headers=ORIGIN)
    assert short.status_code == 400
    assert len(fake_botserver.snapshot) == 1

    accept_link(client, link["url"], "another-password-123")
    me = client.get("/api/me").json()
    assert me["id"] == alice_id and me["accounts"] == []
    assert rows(app, "SELECT id FROM accounts") == []
    assert fake_botserver.snapshot == {}

    # The owner proves it at Microsoft and has the account back.
    from conftest import complete_microsoft
    flow = start_microsoft(client, identity="code-alice")
    assert complete_microsoft(client, flow, "code-alice")["status"] == "complete"


def test_an_expired_account_can_sign_in_again_at_the_limit(client, app):
    from conftest import complete_microsoft
    login(client, "code-alice")
    with app.state.db.connect() as connection:
        connection.execute("UPDATE users SET max_accounts = 1")
        connection.execute("UPDATE accounts SET reauth_required = 1")
    flow = start_microsoft(client, identity="code-bob")
    refused = complete_microsoft(client, flow, "code-bob")
    assert refused["status"] == "error" and "at most 1" in refused["error"]
    flow = start_microsoft(client, identity="code-alice")
    assert complete_microsoft(client, flow, "code-alice")["status"] == "complete"
    accounts = client.get("/api/accounts").json()
    assert [account["reauth_required"] for account in accounts] == [False]


# -- admin link from the command line ---------------------------------------


def admin_link(app, capsys, name: str = "") -> tuple[int, str]:
    code = cli._print_admin_link(app.state.config, name)
    return code, capsys.readouterr().out


def test_admin_link_gives_an_old_microsoft_user_a_login(client, app, capsys):
    login(client, "code-alice")
    with app.state.db.connect() as connection:
        connection.execute(
            "UPDATE users SET username = NULL, password_hash = '', display_name = 'Alice'"
        )
    user_id = client.get("/api/me").json()["id"]
    before = rows(app, "SELECT * FROM accounts")

    code, out = admin_link(app, capsys)
    assert code == 0
    token = token_from_url(out.strip().splitlines()[-1])
    assert users.get_user(app.state.db, user_id).is_admin is False  # only once it is used
    info = client.get(f"/api/auth/invites/{token}").json()
    assert (info["purpose"], info["username"]) == ("admin", None)
    accepted = client.post(
        f"/api/auth/invites/{token}",
        json={"username": "alice", "password": USER_PASSWORD},
        headers=ORIGIN,
    )
    assert accepted.status_code == 200, accepted.text

    client.cookies.clear()
    sign_in(client, "alice", USER_PASSWORD)
    me = client.get("/api/me").json()
    assert me["id"] == user_id and me["is_admin"] is True
    assert rows(app, "SELECT * FROM accounts") == before  # tokens untouched
    assert client.get(f"/api/auth/invites/{token}").status_code == 404


def test_admin_link_asks_which_user_and_starts_an_empty_server(client, app, capsys):
    code, out = admin_link(app, capsys)
    assert code == 0 and "?invite=" in out
    sign_up(client, "code-bob")
    code, out = admin_link(app, capsys)
    assert code == 1 and "code-bob" in out
    assert admin_link(app, capsys, "nobody")[0] == 1
    assert admin_link(app, capsys, "CODE-BOB")[0] == 0
