# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Website users: first-admin setup, invites, login, limits and admin actions."""

from __future__ import annotations

import re
import secrets
import sqlite3
from dataclasses import dataclass, replace

from . import plans
from .config import Config
from .db import Database, now
from .errors import Conflict, Forbidden, NotFound, ServiceError
from .security import (
    DUMMY_PASSWORD_HASH,
    constant_time_equals,
    hash_password,
    verify_password,
)

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
NAME_RE = re.compile(r"[A-Za-z0-9 _.\-']{1,40}")
STATUSES = {"active", "invited", "disabled"}


@dataclass(frozen=True)
class User:
    id: str
    email: str | None
    display_name: str
    status: str
    quota_preset: str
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
        email=row["email"],
        display_name=row["display_name"] or (row["email"] or row["id"]),
        status=row["status"] or "active",
        quota_preset=row["quota_preset"] or plans.DEFAULT_PRESET,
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


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_email(email: str) -> str:
    value = normalize_email(email)
    if not EMAIL_RE.fullmatch(value):
        raise ServiceError("enter a valid email address")
    return value


def validate_password(password: str, config: Config) -> None:
    if len(password) < config.password_min_length:
        raise ServiceError(
            f"password must be at least {config.password_min_length} characters"
        )
    if len(password) > 200:
        raise ServiceError("password must be at most 200 characters")


def clean_display_name(display_name: str | None, fallback: str) -> str:
    name = (display_name or "").strip() or fallback
    if len(name) > 40:
        raise ServiceError("display name must be at most 40 characters")
    if not NAME_RE.fullmatch(name):
        raise ServiceError("display name contains unsupported characters")
    return name


def get_user(db: Database, user_id: str) -> User:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    if row is None:
        raise NotFound("user not found")
    return from_row(row)


def get_user_by_email(db: Database, email: str) -> User | None:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE", (normalize_email(email),)
        ).fetchone()
    return from_row(row) if row else None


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
    email: str,
    password: str,
    display_name: str | None = None,
    setup_token: str = "",
) -> User:
    """Create the first admin with ADMIN_SETUP_TOKEN.

    Only works while no active admin exists. If ADMIN_EMAILS is configured, the
    email must be on that allowlist. An existing account with the same email is
    promoted and gets a new password, which lets an operator recover a fresh
    install whose old database has no admin.
    """
    if not config.admin_setup_token:
        raise Forbidden("first-admin setup is disabled: ADMIN_SETUP_TOKEN is not set")
    if not constant_time_equals(setup_token or "", config.admin_setup_token):
        raise Forbidden("setup token is missing or incorrect")

    address = validate_email(email)
    validate_password(password, config)
    if config.admin_emails and address not in {
        value.strip().lower() for value in config.admin_emails
    }:
        raise Forbidden("this email is not in ADMIN_EMAILS")
    name = clean_display_name(display_name, address.split("@", 1)[0])
    full = plans.PRESETS["full"]
    password_hash = hash_password(password)
    timestamp = now()
    user_id = "usr_" + secrets.token_hex(12)

    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _active_admins(connection) > 0:
            raise Conflict("the first admin is already set up; ask an admin for an invite")
        existing = connection.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE", (address,)
        ).fetchone()
        if existing is not None:
            user_id = existing["id"]
            connection.execute(
                "UPDATE users SET password_hash = ?, display_name = ?, status = 'active', "
                "quota_preset = ?, max_accounts = ?, max_bots = ?, max_smart_bots = ?, "
                "is_admin = 1 WHERE id = ?",
                (
                    password_hash,
                    name if (display_name or "").strip() else existing["display_name"],
                    full.slug,
                    full.max_accounts,
                    full.max_bots,
                    full.max_smart_bots,
                    user_id,
                ),
            )
            connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            connection.execute("DELETE FROM user_tokens WHERE user_id = ?", (user_id,))
        else:
            connection.execute(
                "INSERT INTO users(id, email, password_hash, display_name, status, "
                "quota_preset, max_accounts, max_bots, max_smart_bots, is_admin, "
                "created_at, last_login_at) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, 1, ?, ?)",
                (
                    user_id,
                    address,
                    password_hash,
                    name,
                    full.slug,
                    full.max_accounts,
                    full.max_bots,
                    full.max_smart_bots,
                    timestamp,
                    timestamp,
                ),
            )
    return get_user(db, user_id)


def register_user(
    db: Database,
    config: Config,
    *,
    email: str,
    password: str,
    display_name: str | None = None,
) -> User:
    """Public self-registration. Only call when REGISTRATION_ENABLED=true."""
    address = validate_email(email)
    validate_password(password, config)
    name = clean_display_name(display_name, address.split("@", 1)[0])
    preset = plans.PRESETS.get(config.default_preset) or plans.PRESETS[plans.DEFAULT_PRESET]
    user_id = "usr_" + secrets.token_hex(12)
    timestamp = now()
    try:
        with db.connect() as connection:
            connection.execute(
                "INSERT INTO users(id, email, password_hash, display_name, status, "
                "quota_preset, max_accounts, max_bots, max_smart_bots, is_admin, "
                "created_at, last_login_at) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, 0, ?, ?)",
                (
                    user_id,
                    address,
                    hash_password(password),
                    name,
                    preset.slug,
                    preset.max_accounts,
                    preset.max_bots,
                    preset.max_smart_bots,
                    timestamp,
                    timestamp,
                ),
            )
    except sqlite3.IntegrityError as error:
        raise Conflict("an account with this email already exists") from error
    return get_user(db, user_id)


def create_invited_user(
    db: Database,
    config: Config,
    *,
    email: str,
    display_name: str | None = None,
    preset: str = plans.DEFAULT_PRESET,
    max_accounts: int | None = None,
    max_bots: int | None = None,
    max_smart_bots: int | None = None,
    is_admin: bool = False,
) -> User:
    """Admin-created user. The user cannot sign in until an invite is accepted."""
    address = validate_email(email)
    name = clean_display_name(display_name, address.split("@", 1)[0])
    slug, accounts_limit, bots_limit, smart_limit = plans.resolve_limits(
        preset, max_accounts, max_bots, max_smart_bots
    )
    user_id = "usr_" + secrets.token_hex(12)
    timestamp = now()
    try:
        with db.connect() as connection:
            connection.execute(
                "INSERT INTO users(id, email, password_hash, display_name, status, "
                "quota_preset, max_accounts, max_bots, max_smart_bots, is_admin, "
                "created_at, last_login_at) VALUES (?, ?, '', ?, 'invited', ?, ?, ?, ?, ?, ?, NULL)",
                (
                    user_id,
                    address,
                    name,
                    slug,
                    accounts_limit,
                    bots_limit,
                    smart_limit,
                    1 if is_admin else 0,
                    timestamp,
                ),
            )
    except sqlite3.IntegrityError as error:
        raise Conflict("an account with this email already exists") from error
    return get_user(db, user_id)


def authenticate(db: Database, email: str, password: str) -> User | None:
    """Return the user on a correct password; raise Forbidden if disabled."""
    address = normalize_email(email)
    with db.connect() as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE email = ? COLLATE NOCASE", (address,)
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
        validate_password(new_password, config)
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
    quota_preset: str | None = None,
    max_accounts: int | None = None,
    max_bots: int | None = None,
    max_smart_bots: int | None = None,
    is_admin: bool | None = None,
) -> User:
    """Apply an admin change: preset, limits and/or admin role.

    When a preset is given, omitted limits take the new preset's values. When
    no preset is given, omitted limits keep their current values. Refuses to
    remove the last active admin.
    """
    limits_changed = any(
        value is not None for value in (quota_preset, max_accounts, max_bots, max_smart_bots)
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
            slug = target.quota_preset
            accounts_limit = target.max_accounts
            bots_limit = target.max_bots
            smart_limit = target.max_smart_bots
            if quota_preset is not None:
                base = plans.require_preset(quota_preset)
                slug = base.slug
                accounts_limit = base.max_accounts
                bots_limit = base.max_bots
                smart_limit = base.max_smart_bots
            if max_accounts is not None:
                accounts_limit = max_accounts
            if max_bots is not None:
                bots_limit = max_bots
            if max_smart_bots is not None:
                smart_limit = max_smart_bots
            plans.validate_limits(accounts_limit, bots_limit, smart_limit)
            connection.execute(
                "UPDATE users SET quota_preset = ?, max_accounts = ?, max_bots = ?, "
                "max_smart_bots = ? WHERE id = ?",
                (slug, accounts_limit, bots_limit, smart_limit, target_id),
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
