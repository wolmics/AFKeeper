# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""SQLite schema and connection handling.

SQLite keeps the first version of the service dependency-free. The schema makes
no SQLite-specific assumptions beyond types, so moving to Postgres is a
connection-layer change. Every operation opens a short-lived connection; WAL
mode keeps concurrent readers from blocking the writer.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id              TEXT PRIMARY KEY,
    username        TEXT,
    password_hash   TEXT NOT NULL DEFAULT '',
    display_name    TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'active',
    max_accounts    INTEGER NOT NULL DEFAULT 3,
    max_bots        INTEGER NOT NULL DEFAULT 3,
    max_smart_bots  INTEGER NOT NULL DEFAULT 0,
    is_admin        INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    last_login_at   INTEGER
);

CREATE TABLE IF NOT EXISTS user_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose    TEXT NOT NULL,
    created_by TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at    INTEGER
);
CREATE INDEX IF NOT EXISTS user_tokens_user_id ON user_tokens(user_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    at             INTEGER NOT NULL,
    actor_id       TEXT,
    actor_label    TEXT NOT NULL DEFAULT '',
    action         TEXT NOT NULL,
    target_user_id TEXT,
    target_label   TEXT NOT NULL DEFAULT '',
    detail         TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log(at);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    user_agent   TEXT NOT NULL DEFAULT '',
    ip           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);

CREATE TABLE IF NOT EXISTS demo_users (
    username_key TEXT PRIMARY KEY,
    username     TEXT NOT NULL,
    user_id      TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ms_flows (
    flow_id      TEXT PRIMARY KEY,
    mode         TEXT NOT NULL,
    auth_mode    TEXT NOT NULL DEFAULT 'device',
    user_id      TEXT REFERENCES users(id) ON DELETE CASCADE,
    state_hash   TEXT,
    binder_hash  TEXT,
    flow_secret  BLOB,
    redirect_uri TEXT,
    interval_s   INTEGER NOT NULL DEFAULT 5,
    status       TEXT NOT NULL DEFAULT 'pending',
    error        TEXT,
    account_id   TEXT,
    next_poll_at INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id                    TEXT PRIMARY KEY,
    user_id               TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    mc_uuid               TEXT NOT NULL UNIQUE,
    mc_name               TEXT NOT NULL,
    refresh_token         BLOB NOT NULL,
    token_source          TEXT NOT NULL DEFAULT 'v2',
    auth_profile          TEXT,
    mc_token              BLOB,
    mc_token_expires_at   INTEGER,
    reauth_required       INTEGER NOT NULL DEFAULT 0,
    reauth_reason         TEXT,
    created_at            INTEGER NOT NULL,
    updated_at            INTEGER NOT NULL,
    last_used_at          INTEGER
);
CREATE INDEX IF NOT EXISTS accounts_user_id ON accounts(user_id);

CREATE TABLE IF NOT EXISTS bots (
    bot_id       TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    account_id   TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,
    mc_version   TEXT,
    host         TEXT NOT NULL,
    port         INTEGER NOT NULL,
    low_health_disconnect REAL NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    stopped_at   INTEGER,
    last_state   TEXT,
    last_error   TEXT
);
CREATE INDEX IF NOT EXISTS bots_user_active ON bots(user_id, stopped_at);
CREATE INDEX IF NOT EXISTS bots_account_active ON bots(account_id, stopped_at);
"""


def now() -> int:
    return int(time.time())


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _migrate_v1(connection: sqlite3.Connection) -> None:
    """Add the v2 columns to a database created by the first version."""
    user_columns = {
        "email": "TEXT",
        "password_hash": "TEXT NOT NULL DEFAULT ''",
        "display_name": "TEXT NOT NULL DEFAULT ''",
        "tier": "INTEGER NOT NULL DEFAULT 1",
        "is_admin": "INTEGER NOT NULL DEFAULT 0",
    }
    existing = _columns(connection, "users")
    for name, ddl in user_columns.items():
        if name not in existing:
            connection.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")

    if "auth_profile" not in _columns(connection, "accounts"):
        connection.execute("ALTER TABLE accounts ADD COLUMN auth_profile TEXT")
    if "low_health_disconnect" not in _columns(connection, "bots"):
        connection.execute(
            "ALTER TABLE bots ADD COLUMN low_health_disconnect REAL NOT NULL DEFAULT 0"
        )

    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS users_email_key "
        "ON users(email COLLATE NOCASE) WHERE email IS NOT NULL"
    )


def _migrate_v2(connection: sqlite3.Connection) -> None:
    """Replace the Azure OAuth state table with the device-flow table."""
    connection.execute("DROP TABLE IF EXISTS oauth_states")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ms_flows (
            flow_id      TEXT PRIMARY KEY,
            mode         TEXT NOT NULL,
            user_id      TEXT REFERENCES users(id) ON DELETE CASCADE,
            device_code  TEXT NOT NULL DEFAULT '',
            interval_s   INTEGER NOT NULL DEFAULT 5,
            status       TEXT NOT NULL DEFAULT 'pending',
            error        TEXT,
            account_id   TEXT,
            next_poll_at INTEGER NOT NULL DEFAULT 0,
            created_at   INTEGER NOT NULL,
            expires_at   INTEGER NOT NULL
        )
        """
    )


def _migrate_v3(connection: sqlite3.Connection) -> None:
    """Add account status, quota presets/limits, invite tokens and audit log.

    Old fixed tiers map to presets: tier 2 users and admins become Full, all
    other users become Starter. The legacy `tier` column is left in place but
    is no longer read.
    """
    existing = _columns(connection, "users")
    user_columns = {
        "status": "TEXT NOT NULL DEFAULT 'active'",
        "quota_preset": "TEXT NOT NULL DEFAULT 'starter'",
        "max_accounts": "INTEGER NOT NULL DEFAULT 3",
        "max_bots": "INTEGER NOT NULL DEFAULT 3",
        "max_smart_bots": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, ddl in user_columns.items():
        if name not in existing:
            connection.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")

    if "tier" in existing:
        connection.execute(
            "UPDATE users SET quota_preset = 'full', max_accounts = 20, "
            "max_bots = 10, max_smart_bots = 10 WHERE tier >= 2 OR is_admin = 1"
        )
    else:
        connection.execute(
            "UPDATE users SET quota_preset = 'full', max_accounts = 20, "
            "max_bots = 10, max_smart_bots = 10 WHERE is_admin = 1"
        )

    connection.execute(
        "CREATE TABLE IF NOT EXISTS user_tokens ("
        "token_hash TEXT PRIMARY KEY, "
        "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
        "purpose TEXT NOT NULL, "
        "created_by TEXT REFERENCES users(id) ON DELETE SET NULL, "
        "created_at INTEGER NOT NULL, "
        "expires_at INTEGER NOT NULL, "
        "used_at INTEGER)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS user_tokens_user_id ON user_tokens(user_id)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS audit_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "at INTEGER NOT NULL, "
        "actor_id TEXT, "
        "actor_label TEXT NOT NULL DEFAULT '', "
        "action TEXT NOT NULL, "
        "target_user_id TEXT, "
        "target_label TEXT NOT NULL DEFAULT '', "
        "detail TEXT NOT NULL DEFAULT '{}')"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log(at)"
    )


def _migrate_v4(connection: sqlite3.Connection) -> None:
    """Step 4: canonical bot kinds and the Minecraft version per bot.

    AFK becomes CONNECTION (light client) and ACTIVE becomes SMART (full
    client). Older rows are rewritten in place; the API still accepts the old
    names as input aliases.
    """
    if "mc_version" not in _columns(connection, "bots"):
        connection.execute("ALTER TABLE bots ADD COLUMN mc_version TEXT")
    connection.execute(
        "UPDATE bots SET kind = 'CONNECTION' WHERE UPPER(kind) = 'AFK'"
    )
    connection.execute(
        "UPDATE bots SET kind = 'SMART' WHERE UPPER(kind) = 'ACTIVE'"
    )


def _migrate_v5(connection: sqlite3.Connection) -> None:
    """Step 5: one auth service with PKCE state, binder and encrypted secrets.

    Old device-flow rows stored their device code in plaintext and cannot be
    resumed safely, so they are dropped. BotServer's Botcraft-cache accounts
    have no local token and must be linked again through Microsoft sign-in.
    """
    existing = _columns(connection, "ms_flows")
    flow_columns = {
        "auth_mode": "TEXT NOT NULL DEFAULT 'device'",
        "state_hash": "TEXT",
        "binder_hash": "TEXT",
        "flow_secret": "BLOB",
        "redirect_uri": "TEXT",
    }
    for name, ddl in flow_columns.items():
        if name not in existing:
            connection.execute(f"ALTER TABLE ms_flows ADD COLUMN {name} {ddl}")
    connection.execute("DELETE FROM ms_flows")
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ms_flows_state_hash "
        "ON ms_flows(state_hash) WHERE state_hash IS NOT NULL"
    )
    connection.execute("DROP TABLE IF EXISTS auth_flows")
    connection.execute(
        "UPDATE accounts SET reauth_required = 1, reauth_reason = ?, updated_at = ? "
        "WHERE token_source = 'botcraft'",
        ("linked through the old Botcraft sign-in; link the account again", int(time.time())),
    )


USERNAME_RE = re.compile(r"[A-Za-z0-9_.\-]{3,32}")


def _free_username(candidates: list[str], taken: set[str]) -> str:
    names = [re.sub(r"[^A-Za-z0-9_.\-]", "", re.sub(r"\s+", "_", name))[:32] for name in candidates]
    names = [name for name in names if USERNAME_RE.fullmatch(name)] or ["user"]
    for name in names:
        if name.lower() not in taken:
            return name
    number = 2
    while f"{names[0][:28]}{number}".lower() in taken:
        number += 1
    return f"{names[0][:28]}{number}"


def _migrate_v6(connection: sqlite3.Connection) -> None:
    """User names instead of emails.

    The display name becomes the user name, or the part before the @ if another
    user already has it. Emails are dropped, also from the audit log. Users who
    never had a login keep none. An old `quota_preset` column may remain; it is
    no longer read.
    """
    connection.execute("DROP INDEX IF EXISTS users_email_key")
    connection.execute("ALTER TABLE users RENAME COLUMN email TO username")
    taken: set[str] = set()
    for row in connection.execute(
        "SELECT id, username, display_name FROM users WHERE username IS NOT NULL "
        "ORDER BY created_at, rowid"
    ).fetchall():
        name = _free_username([row["display_name"], row["username"].split("@", 1)[0]], taken)
        taken.add(name.lower())
        connection.execute("UPDATE users SET username = ? WHERE id = ?", (name, row["id"]))
        connection.execute(
            "UPDATE audit_log SET actor_label = ? WHERE actor_id = ?", (name, row["id"])
        )
        connection.execute(
            "UPDATE audit_log SET target_label = ? WHERE target_user_id = ?", (name, row["id"])
        )
    for row in connection.execute(
        "SELECT id, detail FROM audit_log WHERE detail LIKE '%\"email\"%'"
    ).fetchall():
        detail = json.loads(row["detail"])
        detail.pop("email", None)
        connection.execute(
            "UPDATE audit_log SET detail = ? WHERE id = ?", (json.dumps(detail), row["id"])
        )


# MIGRATIONS[n - 1] turns a version n database into version n + 1.
MIGRATIONS = (
    _migrate_v1, _migrate_v2, _migrate_v3, _migrate_v4, _migrate_v5, _migrate_v6,
)


class Database:
    def __init__(self, path: str) -> None:
        self.path = str(Path(path))

    def init(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)
            row = connection.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                version = int(row["value"])
                if not 1 <= version <= SCHEMA_VERSION:
                    raise RuntimeError(
                        f"database schema version {version} != expected {SCHEMA_VERSION}"
                    )
                for migrate in MIGRATIONS[version - 1:]:
                    migrate(connection)
                connection.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                    (str(SCHEMA_VERSION),),
                )

            # Created after the migration because older ones have no
            # users.username yet; IF NOT EXISTS makes the fresh-database path a no-op.
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS users_username_key "
                "ON users(username COLLATE NOCASE) WHERE username IS NOT NULL"
            )
            # Created after migrations: a v5 ms_flows table gains state_hash
            # in _migrate_v5, so the index cannot live in the fresh schema.
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ms_flows_state_hash "
                "ON ms_flows(state_hash) WHERE state_hash IS NOT NULL"
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
