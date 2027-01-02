# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Website users: first-admin setup, invites, login, limits and admin actions."""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass, replace

from . import plans, registration
from .config import Config
from .db import USERNAME_RE, Database, now
from .errors import Conflict, Forbidden, NotFound, ServiceError
from .security import (
    DUMMY_PASSWORD_HASH,
    constant_time_equals,
    hash_password,
    verify_password,
)

STATUSES = {"active", "invited", "disabled"}


@dataclass(frozen=True)
class User:
    id: str
    username: str | None
    display_name: str
    status: str
    max_accounts: int
    max_bots: int
    max_smart_bots: int
    is_admin: bool
    created_at: int
    last_login_at: int | None
    has_password: bool = False

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def plan(self) -> plans.Plan:
        return plans.plan_for(self)


def from_row(row: sqlite3.Row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        display_name=row["username"] or row["display_name"] or row["id"],
        status=row["status"] or "active",
        max_accounts=int(row["max_accounts"] or 0),
        max_bots=int(row["max_bots"] or 0),
        max_smart_bots=int(row["max_smart_bots"] or 0),
        is_admin=bool(row["is_admin"]),
        created_at=int(row["created_at"]),
        last_login_at=int(row["last_login_at"]) if row["last_login_at"] else None,
        has_password=bool(row["password_hash"]),
    )


# Older name kept for callers that imported it.
_from_row = from_row


def validate_username(username: str) -> str:
    """User names are unique without regard to upper and lower case."""
    value = username.strip()
    if not USERNAME_RE.fullmatch(value):
        raise ServiceError(
            "a user name has 3 to 32 characters: letters, digits, '_', '-' and '.'"
        )
    return value


def validate_password(password: str, config: Config, username: str = "") -> None:
    if len(password) < config.password_min_length:
        raise ServiceError(
            f"password must be at least {config.password_min_length} characters"
        )
    if len(password) > 200:
        raise ServiceError("password must be at most 200 characters")
    if username and password.lower() == username.lower():
        raise ServiceError("the password must not be the user name")


def get_user(db: Database, user_id: str) -> User:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    if row is None:
        raise NotFound("user not found")
    return from_row(row)


def find_users(db: Database, wanted: str) -> list[User]:
    """Users whose id, username or display name is `wanted`; everyone if empty."""
    with db.connect() as connection:
        rows = connection.execute(
            "SELECT * FROM users WHERE ?1 = '' OR id = ?1 OR username = ?1 COLLATE NOCASE "
            "OR display_name = ?1 COLLATE NOCASE ORDER BY created_at",
            (wanted.strip(),),
        ).fetchall()
    return [from_row(row) for row in rows]


def has_active_admin(db: Database) -> bool:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM users WHERE is_admin = 1 AND status = 'active' LIMIT 1"
        ).fetchone()
    return row is not None


def _active_admins(connection: sqlite3.Connection, excluding: str | None = None) -> int:
    if excluding is None:
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM users WHERE is_admin = 1 AND status = 'active'"
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM users WHERE is_admin = 1 AND status = 'active' "
            "AND id != ?",
            (excluding,),
        ).fetchone()
    return int(row["count"])


def setup_admin(
    db: Database,
    config: Config,
    *,
    username: str,
    password: str,
    setup_token: str = "",
) -> User:
    """Create the first admin with ADMIN_SETUP_TOKEN.

    Only works while no active admin exists. An existing user with this name is
    promoted and gets a new password, which lets an operator recover a database
    that has no admin.
    """
    if not config.admin_setup_token:
        raise Forbidden("first-admin setup is disabled: ADMIN_SETUP_TOKEN is not set")
    if not constant_time_equals(setup_token or "", config.admin_setup_token):
        raise Forbidden("setup token is missing or incorrect")

    name = validate_username(username)
    validate_password(password, config, name)
    password_hash = hash_password(password)
    timestamp = now()

    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _active_admins(connection) > 0:
            raise Conflict("the first admin is already set up; ask an admin for an invite")
        existing = connection.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if existing is not None:
            user_id = existing["id"]
            connection.execute(
                "UPDATE users SET password_hash = ?, status = 'active', max_accounts = ?, "
                "max_bots = ?, max_smart_bots = ?, is_admin = 1 WHERE id = ?",
                (password_hash, *plans.ADMIN_LIMITS, user_id),
            )
            _revoke_access(connection, user_id)
        else:
            user_id = _insert_user(
                connection, name, password_hash, "active", plans.ADMIN_LIMITS,
                is_admin=True, last_login_at=timestamp,
            )
    return get_user(db, user_id)


def _insert_user(
    connection: sqlite3.Connection,
    username: str | None,
    password_hash: str,
    status: str,
    limits: tuple[int, int, int],
    *,
    is_admin: bool = False,
    display_name: str = "",
    last_login_at: int | None = None,
) -> str:
    user_id = "usr_" + secrets.token_hex(12)
    try:
        connection.execute(
            "INSERT INTO users(id, username, password_hash, display_name, status, "
            "max_accounts, max_bots, max_smart_bots, is_admin, created_at, last_login_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, username, password_hash, display_name, status, *limits,
                1 if is_admin else 0, now(), last_login_at,
            ),
        )
    except sqlite3.IntegrityError as error:
        raise Conflict("this user name is already taken") from error
    return user_id


def register_user(db: Database, config: Config, *, username: str, password: str) -> User:
    """Public self-registration, with the limits an admin set for new users."""
    settings = registration.load(db, config)
    if not settings.enabled:
        raise Forbidden("registration is disabled; ask an admin for an invite link")
    name = validate_username(username)
    validate_password(password, config, name)
    limits = (settings.max_accounts, settings.max_bots, settings.max_smart_bots)
    with db.connect() as connection:
        user_id = _insert_user(
            connection, name, hash_password(password), "active", limits, last_login_at=now()
        )
    return get_user(db, user_id)


def create_invited_user(
    db: Database,
    *,
    username: str | None,
    limits: tuple[int, int, int],
    is_admin: bool = False,
    display_name: str = "",
) -> User:
    """User who cannot sign in until their link is accepted.

    Without a user name, whoever accepts the link chooses it.
    """
    name = validate_username(username) if username is not None else None
    plans.validate_limits(*limits)
    with db.connect() as connection:
        user_id = _insert_user(
            connection, name, "", "invited", limits,
            is_admin=is_admin, display_name=display_name,
        )
    return get_user(db, user_id)


def authenticate(db: Database, username: str, password: str) -> User | None:
    """Return the user on a correct password; raise Forbidden if disabled."""
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username.strip(),)
        ).fetchone()
        if row is None:
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        stored = row["password_hash"] or ""
        if not stored or not verify_password(password, stored):
            return None
        if row["status"] == "disabled":
            raise Forbidden("this account is disabled; contact an admin")
        if row["status"] != "active":
            return None
        timestamp = now()
        connection.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?", (timestamp, row["id"])
        )
    return replace(from_row(row), last_login_at=timestamp)


def change_password(
    db: Database,
    config: Config,
    user_id: str,
    *,
    current_password: str,
    new_password: str,
) -> User:
    """Verify the old password, store a new scrypt hash and revoke all sessions.

    Every existing session for the user is deleted in the same transaction, so
    a stolen cookie stops working as soon as the password changes. The caller
    must create a fresh session for the browser that made the change.
    """
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            raise NotFound("user not found")
        stored = row["password_hash"] or ""
        if not stored:
            # Keep the time similar to a wrong-password check and explain why
            # a Microsoft-only account cannot set a password here.
            verify_password(current_password, DUMMY_PASSWORD_HASH)
            raise ServiceError(
                "this account has no password yet; ask an admin for a password reset link"
            )
        if not verify_password(current_password, stored):
            raise Forbidden("current password is incorrect")
        validate_password(new_password, config, row["username"] or "")
        if verify_password(new_password, stored):
            raise ServiceError("the new password must be different from the current one")
        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), user_id),
        )
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        connection.execute("DELETE FROM user_tokens WHERE user_id = ?", (user_id,))
    return get_user(db, user_id)


def update_user(
    db: Database,
    target_id: str,
    *,
    max_accounts: int | None = None,
    max_bots: int | None = None,
    max_smart_bots: int | None = None,
    is_admin: bool | None = None,
) -> User:
    """Apply an admin change: limits and/or admin role.

    Omitted limits keep their values. Refuses to remove the last active admin.
    """
    limits_changed = any(
        value is not None for value in (max_accounts, max_bots, max_smart_bots)
    )
    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM users WHERE id = ?", (target_id,)
        ).fetchone()
        if row is None:
            raise NotFound("user not found")
        target = from_row(row)

        if is_admin is False and target.is_admin and target.status == "active":
            if _active_admins(connection, excluding=target_id) == 0:
                raise Conflict("at least one active admin is required")

        if limits_changed:
            limits = (
                target.max_accounts if max_accounts is None else max_accounts,
                target.max_bots if max_bots is None else max_bots,
                target.max_smart_bots if max_smart_bots is None else max_smart_bots,
            )
            plans.validate_limits(*limits)
            connection.execute(
                "UPDATE users SET max_accounts = ?, max_bots = ?, max_smart_bots = ? "
                "WHERE id = ?",
                (*limits, target_id),
            )
        if is_admin is not None:
            connection.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (1 if is_admin else 0, target_id),
            )
    return get_user(db, target_id)


def _revoke_access(connection: sqlite3.Connection, user_id: str) -> int:
    cursor = connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM user_tokens WHERE user_id = ?", (user_id,))
    return int(cursor.rowcount or 0)


def disable_user(db: Database, actor: User, target_id: str) -> User:
    """Disable a user, revoke sessions and links, and keep one active admin."""
    if actor.id == target_id:
        raise Forbidden("you cannot disable your own account")
    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM users WHERE id = ?", (target_id,)
        ).fetchone()
        if row is None:
            raise NotFound("user not found")
        target = from_row(row)
        if target.is_admin and target.status == "active":
            if _active_admins(connection, excluding=target_id) == 0:
                raise Conflict("at least one active admin is required")
        connection.execute(
            "UPDATE users SET status = 'disabled' WHERE id = ?", (target_id,)
        )
        _revoke_access(connection, target_id)
    return get_user(db, target_id)


def enable_user(db: Database, target_id: str) -> User:
    """Re-enable a disabled user.

    The user goes back to 'active'. A user without a password still cannot sign
    in until an admin sends a new invite link (which moves them to 'invited').
    """
    with db.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM users WHERE id = ?", (target_id,)
        ).fetchone()
        if row is None:
            raise NotFound("user not found")
        connection.execute(
            "UPDATE users SET status = 'active' WHERE id = ? AND status = 'disabled'",
            (target_id,),
        )
    return get_user(db, target_id)


def revoke_sessions(db: Database, user_id: str) -> int:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if row is None:
            raise NotFound("user not found")
        cursor = connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return int(cursor.rowcount or 0)
