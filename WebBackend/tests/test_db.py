# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import sqlite3

from backend.db import Database


def test_v1_database_is_migrated_in_place(tmp_path):
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '1');
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            last_login_at INTEGER
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mc_uuid TEXT NOT NULL UNIQUE,
            mc_name TEXT NOT NULL,
            refresh_token BLOB NOT NULL,
            token_source TEXT NOT NULL DEFAULT 'v2',
            mc_token BLOB,
            mc_token_expires_at INTEGER,
            reauth_required INTEGER NOT NULL DEFAULT 0,
            reauth_reason TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_used_at INTEGER
        );
        CREATE TABLE bots (
            bot_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            stopped_at INTEGER,
            last_state TEXT,
            last_error TEXT
        );
        INSERT INTO users(id, created_at) VALUES('usr_old', 1);
        """
    )
    connection.commit()
    connection.close()

    db = Database(str(path))
    db.init()

    with db.connect() as migrated:
        version = migrated.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"]
        assert version == "7"

        columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(users)").fetchall()
        }
        assert {
            "username", "password_hash", "display_name", "is_admin", "status",
            "max_accounts", "max_bots", "max_smart_bots",
        } <= columns

        old = migrated.execute("SELECT * FROM users WHERE id = 'usr_old'").fetchone()
        assert old["status"] == "active"
        assert (old["max_accounts"], old["max_bots"], old["max_smart_bots"]) == (3, 3, 0)
        assert old["is_admin"] == 0

        migrated.execute(
            "UPDATE users SET username = 'old' WHERE id = 'usr_old'"
        )
        try:
            migrated.execute(
                "INSERT INTO users(id, username, created_at) VALUES('usr_dup', ?, ?)",
                ("OLD", 2),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("case-insensitive user name index was not created")

        assert "auth_profile" in {
            row["name"] for row in migrated.execute("PRAGMA table_info(accounts)")
        }
        bot_columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(bots)")
        }
        assert "low_health_disconnect" in bot_columns
        assert "mc_version" in bot_columns
        assert migrated.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'auth_flows'"
        ).fetchone() is None
        assert migrated.execute(
            "SELECT COUNT(*) AS count FROM ms_flows"
        ).fetchone()["count"] == 0
        assert migrated.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'oauth_states'"
        ).fetchone() is None
        assert migrated.execute("SELECT COUNT(*) AS count FROM user_tokens").fetchone()["count"] == 0
        assert migrated.execute("SELECT COUNT(*) AS count FROM audit_log").fetchone()["count"] == 0


def test_v3_database_maps_old_tiers_to_limits(tmp_path):
    path = tmp_path / "v3.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '3');
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            email TEXT,
            password_hash TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            tier INTEGER NOT NULL DEFAULT 1,
            is_admin INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_login_at INTEGER
        );
        INSERT INTO users(id, email, tier, is_admin, created_at)
            VALUES('usr_starter', 's@example.com', 1, 0, 1);
        INSERT INTO users(id, email, tier, is_admin, created_at)
            VALUES('usr_full', 'f@example.com', 2, 0, 2);
        INSERT INTO users(id, email, tier, is_admin, created_at)
            VALUES('usr_admin', 'a@example.com', 1, 1, 3);
        """
    )
    connection.commit()
    connection.close()

    db = Database(str(path))
    db.init()

    with db.connect() as migrated:
        version = migrated.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"]
        assert version == "7"
        rows = {
            row["id"]: row
            for row in migrated.execute("SELECT * FROM users").fetchall()
        }
        starter = rows["usr_starter"]
        assert starter["status"] == "active"
        assert (starter["max_accounts"], starter["max_bots"], starter["max_smart_bots"]) == (3, 3, 0)

        full_user = rows["usr_full"]
        assert (full_user["max_accounts"], full_user["max_bots"], full_user["max_smart_bots"]) == (20, 10, 10)
        assert full_user["is_admin"] == 0

        admin = rows["usr_admin"]
        assert (admin["max_accounts"], admin["max_bots"], admin["max_smart_bots"]) == (20, 10, 10)
        assert admin["is_admin"] == 1
        assert migrated.execute("SELECT COUNT(*) AS count FROM audit_log").fetchone()["count"] == 0


def test_v4_database_renames_kinds_and_adds_bot_version(tmp_path):
    path = tmp_path / "v4.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '4');
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            email TEXT,
            password_hash TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            quota_preset TEXT NOT NULL DEFAULT 'starter',
            max_accounts INTEGER NOT NULL DEFAULT 3,
            max_bots INTEGER NOT NULL DEFAULT 3,
            max_smart_bots INTEGER NOT NULL DEFAULT 0,
            is_admin INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_login_at INTEGER
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mc_uuid TEXT NOT NULL UNIQUE,
            mc_name TEXT NOT NULL,
            refresh_token BLOB NOT NULL,
            token_source TEXT NOT NULL DEFAULT 'v2',
            auth_profile TEXT,
            mc_token BLOB,
            mc_token_expires_at INTEGER,
            reauth_required INTEGER NOT NULL DEFAULT 0,
            reauth_reason TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_used_at INTEGER
        );
        CREATE TABLE bots (
            bot_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL,
            low_health_disconnect REAL NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            stopped_at INTEGER,
            last_state TEXT,
            last_error TEXT
        );
        INSERT INTO users(id, created_at) VALUES('usr_1', 1);
        INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token, created_at, updated_at)
            VALUES('acc_1', 'usr_1', 'uuid-1', 'Player', X'00', 1, 1);
        INSERT INTO bots(bot_id, user_id, account_id, kind, host, port, created_at)
            VALUES('bot_afk', 'usr_1', 'acc_1', 'AFK', 'mc.example.com', 25565, 1);
        INSERT INTO bots(bot_id, user_id, account_id, kind, host, port, created_at)
            VALUES('bot_active', 'usr_1', 'acc_1', 'ACTIVE', 'mc.example.com', 25565, 2);
        INSERT INTO bots(bot_id, user_id, account_id, kind, host, port, created_at)
            VALUES('bot_legacy', 'usr_1', 'acc_1', 'afk', 'mc.example.com', 25565, 3);
        """
    )
    connection.commit()
    connection.close()

    db = Database(str(path))
    db.init()

    with db.connect() as migrated:
        version = migrated.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"]
        assert version == "7"
        columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(bots)").fetchall()
        }
        assert "mc_version" in columns
        rows = {
            row["bot_id"]: row
            for row in migrated.execute("SELECT * FROM bots").fetchall()
        }
        assert rows["bot_afk"]["kind"] == "CONNECTION"
        assert rows["bot_active"]["kind"] == "SMART"
        assert rows["bot_legacy"]["kind"] == "CONNECTION"
        assert rows["bot_afk"]["mc_version"] is None

    # Opening the migrated file again is a no-op.
    db.init()
    with db.connect() as reopened:
        assert reopened.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"] == "7"


def test_v5_database_adds_pkce_columns_and_marks_botcraft_accounts_for_relink(tmp_path):
    path = tmp_path / "v5.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '5');
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            email TEXT,
            password_hash TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            quota_preset TEXT NOT NULL DEFAULT 'starter',
            max_accounts INTEGER NOT NULL DEFAULT 3,
            max_bots INTEGER NOT NULL DEFAULT 3,
            max_smart_bots INTEGER NOT NULL DEFAULT 0,
            is_admin INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_login_at INTEGER
        );
        CREATE TABLE ms_flows (
            flow_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            device_code TEXT NOT NULL DEFAULT '',
            interval_s INTEGER NOT NULL DEFAULT 5,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            account_id TEXT,
            next_poll_at INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            mc_uuid TEXT NOT NULL UNIQUE,
            mc_name TEXT NOT NULL,
            refresh_token BLOB NOT NULL,
            token_source TEXT NOT NULL DEFAULT 'v2',
            auth_profile TEXT,
            mc_token BLOB,
            mc_token_expires_at INTEGER,
            reauth_required INTEGER NOT NULL DEFAULT 0,
            reauth_reason TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            last_used_at INTEGER
        );
        CREATE TABLE auth_flows (
            login_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            profile TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'starting',
            verification_uri TEXT,
            user_code TEXT,
            message TEXT,
            expires_at INTEGER NOT NULL,
            account_id TEXT,
            error TEXT,
            created_at INTEGER NOT NULL
        );
        INSERT INTO users(id, created_at) VALUES('usr_1', 1);
        INSERT INTO ms_flows(flow_id, mode, device_code, status, created_at, expires_at)
            VALUES('msf_old', 'login', 'plaintext-device-code', 'pending', 1, 9999999999);
        INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token, token_source, created_at, updated_at)
            VALUES('acc_bot', 'usr_1', 'uuid-bot', 'Bot', X'00', 'botcraft', 1, 1);
        INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token, token_source, created_at, updated_at)
            VALUES('acc_v1', 'usr_1', 'uuid-v1', 'V1', X'00', 'v1', 1, 1);
        INSERT INTO auth_flows(login_id, user_id, profile, status, expires_at, created_at)
            VALUES('login_1', 'usr_1', 'bs-x', 'pending', 9999999999, 1);
        """
    )
    connection.commit()
    connection.close()

    db = Database(str(path))
    db.init()

    with db.connect() as migrated:
        assert migrated.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()["value"] == "7"
        flow_columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(ms_flows)").fetchall()
        }
        assert {"auth_mode", "state_hash", "binder_hash", "flow_secret", "redirect_uri"} <= flow_columns
        assert migrated.execute("SELECT COUNT(*) AS count FROM ms_flows").fetchone()["count"] == 0
        assert migrated.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'auth_flows'"
        ).fetchone() is None
        assert migrated.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'ms_flows_state_hash'"
        ).fetchone() is not None

        accounts = {
            row["id"]: row
            for row in migrated.execute("SELECT * FROM accounts").fetchall()
        }
        assert accounts["acc_bot"]["reauth_required"] == 1
        assert "link" in accounts["acc_bot"]["reauth_reason"].lower()
        assert accounts["acc_v1"]["reauth_required"] == 0

        migrated.execute(
            "INSERT INTO ms_flows(flow_id, mode, auth_mode, state_hash, created_at, expires_at) "
            "VALUES('msf_new', 'login', 'pkce', 'hash-1', 1, 9999999999)"
        )
        try:
            migrated.execute(
                "INSERT INTO ms_flows(flow_id, mode, auth_mode, state_hash, created_at, expires_at) "
                "VALUES('msf_dup', 'login', 'pkce', 'hash-1', 1, 9999999999)"
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("state_hash must be unique")


def test_v6_database_turns_emails_into_unique_user_names(tmp_path):
    path = tmp_path / "v6.db"
    db = Database(str(path))
    db.init()
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        DROP INDEX users_username_key;
        ALTER TABLE users RENAME COLUMN username TO email;
        ALTER TABLE users ADD COLUMN quota_preset TEXT NOT NULL DEFAULT 'starter';
        CREATE UNIQUE INDEX users_email_key
            ON users(email COLLATE NOCASE) WHERE email IS NOT NULL;
        UPDATE meta SET value = '6' WHERE key = 'schema_version';
        INSERT INTO users(id, email, password_hash, display_name, is_admin, max_bots, created_at)
            VALUES('usr_1', 'x@example.com', 'hash-1', 'Steve', 1, 9, 1),
                  ('usr_2', 'other.mail+a@example.com', 'hash-2', 'steve', 0, 3, 2),
                  ('usr_3', 'steve@example.com', 'hash-3', 'STEVE', 0, 3, 3),
                  ('usr_4', 'ab@example.com', 'hash-4', 'My Friend', 0, 3, 4),
                  ('usr_5', NULL, '', 'Steve', 0, 3, 5);
        INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token, created_at, updated_at)
            VALUES('acc_1', 'usr_1', 'uuid-1', 'Steve', X'0102', 1, 1);
        INSERT INTO audit_log(at, actor_id, actor_label, action, target_user_id, target_label, detail)
            VALUES(1, 'usr_1', 'x@example.com', 'admin.setup', 'usr_1', 'x@example.com',
                   '{"email": "x@example.com"}');
        """
    )
    connection.commit()
    connection.close()

    db.init()
    db.init()  # opening it again changes nothing
    with db.connect() as migrated:
        names = {row["id"]: row["username"] for row in migrated.execute("SELECT * FROM users")}
        assert names == {
            "usr_1": "Steve", "usr_2": "other.maila", "usr_3": "STEVE2",
            "usr_4": "My_Friend", "usr_5": None,
        }
        admin = migrated.execute("SELECT * FROM users WHERE id = 'usr_1'").fetchone()
        assert (admin["password_hash"], admin["is_admin"], admin["max_bots"]) == ("hash-1", 1, 9)
        account = migrated.execute("SELECT * FROM accounts").fetchone()
        assert (account["user_id"], account["refresh_token"]) == ("usr_1", b"\x01\x02")
        entry = migrated.execute("SELECT * FROM audit_log").fetchone()
        assert (entry["actor_label"], entry["target_label"], entry["detail"]) == (
            "Steve", "Steve", "{}",
        )
