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
        assert version == "5"

        columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(users)").fetchall()
        }
        assert {
            "email", "password_hash", "display_name", "is_admin", "status",
            "quota_preset", "max_accounts", "max_bots", "max_smart_bots",
        } <= columns

        old = migrated.execute("SELECT * FROM users WHERE id = 'usr_old'").fetchone()
        assert old["status"] == "active"
        assert old["quota_preset"] == "starter"
        assert (old["max_accounts"], old["max_bots"], old["max_smart_bots"]) == (3, 3, 0)
        assert old["is_admin"] == 0

        migrated.execute(
            "UPDATE users SET email = 'old@example.com' WHERE id = 'usr_old'"
        )
        try:
            migrated.execute(
                "INSERT INTO users(id, email, created_at) VALUES('usr_dup', ?, ?)",
                ("OLD@example.com", 2),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("case-insensitive email index was not created")

        assert "auth_profile" in {
            row["name"] for row in migrated.execute("PRAGMA table_info(accounts)")
        }
        bot_columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(bots)")
        }
        assert "low_health_disconnect" in bot_columns
        assert "mc_version" in bot_columns
        assert migrated.execute(
            "SELECT COUNT(*) AS count FROM auth_flows"
        ).fetchone()["count"] == 0
        assert migrated.execute(
            "SELECT COUNT(*) AS count FROM ms_flows"
        ).fetchone()["count"] == 0
        assert migrated.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'oauth_states'"
        ).fetchone() is None
        assert migrated.execute("SELECT COUNT(*) AS count FROM user_tokens").fetchone()["count"] == 0
        assert migrated.execute("SELECT COUNT(*) AS count FROM audit_log").fetchone()["count"] == 0


def test_v3_database_maps_old_tiers_to_presets(tmp_path):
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
        assert version == "5"
        rows = {
            row["id"]: row
            for row in migrated.execute("SELECT * FROM users").fetchall()
        }
        starter = rows["usr_starter"]
        assert (starter["status"], starter["quota_preset"]) == ("active", "starter")
        assert (starter["max_accounts"], starter["max_bots"], starter["max_smart_bots"]) == (3, 3, 0)

        full_user = rows["usr_full"]
        assert full_user["quota_preset"] == "full"
        assert (full_user["max_accounts"], full_user["max_bots"], full_user["max_smart_bots"]) == (20, 10, 10)
        assert full_user["is_admin"] == 0

        admin = rows["usr_admin"]
        assert admin["quota_preset"] == "full"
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
        assert version == "5"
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
        ).fetchone()["value"] == "5"
