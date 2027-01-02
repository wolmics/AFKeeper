# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""One-time invite, password-reset and admin links.

An admin who creates an invite or reset link could open it themselves. So
accepting one removes the Minecraft accounts that user had linked: whoever sets
the new password has to prove again, at Microsoft, which accounts they own.
Admin links come from the command line on the server and keep the accounts.

The raw token is returned to the admin once and is never stored. Only its
SHA-256 hash is kept in `user_tokens`; a database leak cannot be replayed.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .config import Config
from .db import Database, now
from .errors import Conflict, Forbidden, NotFound, ServiceError
from .security import hash_password, new_token, token_hash
from .users import User, get_user, validate_username, validate_password

def _insert_token(
    connection: sqlite3.Connection,
    *,
    user_id: str,
    purpose: str,
    created_by: str | None,
    ttl_hours: int,
) -> tuple[str, int]:
    token = new_token(32)
    timestamp = now()
    expires_at = timestamp + ttl_hours * 3600
    connection.execute(
        "DELETE FROM user_tokens WHERE user_id = ? AND purpose = ? AND used_at IS NULL",
        (user_id, purpose),
    )
    connection.execute("DELETE FROM user_tokens WHERE expires_at <= ?", (timestamp,))
    connection.execute(
        "INSERT INTO user_tokens(token_hash, user_id, purpose, created_by, created_at, "
        "expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (token_hash(token), user_id, purpose, created_by, timestamp, expires_at),
    )
    return token, expires_at


def create_invite(
    db: Database, config: Config, user: User, *, created_by: str | None
) -> tuple[str, int]:
    """Issue a one-time link so a user without a password can set one."""
    if user.status == "disabled":
        raise Conflict("enable the user first")
    if user.has_password and user.status == "active":
        raise Conflict("this user already has a password; send a password reset link instead")
    with db.connect() as connection:
        connection.execute(
            "UPDATE users SET status = 'invited' WHERE id = ?", (user.id,)
        )
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user.id,))
        token, expires_at = _insert_token(
            connection,
            user_id=user.id,
            purpose="invite",
            created_by=created_by,
            ttl_hours=config.invite_ttl_hours,
        )
    return token, expires_at


def create_reset(
    db: Database, config: Config, user: User, *, created_by: str | None
) -> tuple[str, int]:
    """Issue a one-time link so an active user can choose a new password."""
    if user.status == "disabled":
        raise Conflict("enable the user first")
    if user.status != "active":
        raise Conflict("this user has not accepted the invite yet; send an invite link instead")
    with db.connect() as connection:
        token, expires_at = _insert_token(
            connection,
            user_id=user.id,
            purpose="reset",
            created_by=created_by,
            ttl_hours=config.invite_ttl_hours,
        )
    return token, expires_at


def create_admin_link(db: Database, config: Config, user: User) -> tuple[str, int]:
    """Issue a link that lets `user` choose a login and makes them an admin."""
    if user.status == "disabled":
        raise Conflict("this user is disabled")
    with db.connect() as connection:
        return _insert_token(
            connection,
            user_id=user.id,
            purpose="admin",
            created_by=None,
            ttl_hours=config.invite_ttl_hours,
        )


def revoke_user_tokens(connection: sqlite3.Connection, user_id: str) -> None:
    connection.execute("DELETE FROM user_tokens WHERE user_id = ?", (user_id,))


def inspect(db: Database, token: str) -> dict[str, Any] | None:
    """Return public details for a valid unused token, or None."""
    raw = (token or "").strip()
    if not raw or len(raw) > 200:
        return None
    timestamp = now()
    with db.connect() as connection:
        row = connection.execute(
            "SELECT t.purpose, t.expires_at, t.used_at, u.id AS user_id, u.username, "
            "u.display_name, u.status FROM user_tokens t "
            "JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?",
            (token_hash(raw),),
        ).fetchone()
    if row is None or row["used_at"] is not None or int(row["expires_at"]) <= timestamp:
        return None
    if row["purpose"] == "invite" and row["status"] != "invited":
        return None
    if row["purpose"] == "reset" and row["status"] != "active":
        return None
    if row["status"] == "disabled":
        return None
    return {
        "purpose": row["purpose"],
        "username": row["username"],
        "display_name": row["username"] or row["display_name"] or "",
        "expires_at": int(row["expires_at"]),
        "user_id": row["user_id"],
    }


def accept(
    db: Database, config: Config, token: str, *, password: str, username: str | None = None
) -> tuple[User, str]:
    """Set the login, consume every token of the user and revoke sessions.

    `username` is only used for a user who has none yet.
    """
    raw = (token or "").strip()
    validate_password(password, config)
    password_hash = hash_password(password)
    timestamp = now()
    with db.connect() as connection:
        row = connection.execute(
            "SELECT t.token_hash, t.user_id, t.purpose, t.expires_at, t.used_at, "
            "u.username, u.display_name, u.status FROM user_tokens t "
            "JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?",
            (token_hash(raw),),
        ).fetchone()
        if row is None or row["used_at"] is not None or int(row["expires_at"]) <= timestamp:
            raise ServiceError("this link is invalid or has expired; ask an admin for a new one")
        purpose = row["purpose"]
        status = row["status"]
        if purpose == "invite" and status != "invited":
            raise ServiceError("this invite link can no longer be used")
        if purpose == "reset" and status != "active":
            raise ServiceError("this reset link can no longer be used")
        if status == "disabled":
            raise Forbidden("this account is disabled; contact an admin")

        name = row["username"]
        if not name:
            name = validate_username(username or "")
            taken = connection.execute(
                "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (name,)
            ).fetchone()
            if taken is not None:
                raise Conflict("this user name is already taken")

        validate_password(password, config, name)

        cursor = connection.execute(
            "UPDATE user_tokens SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
            (timestamp, row["token_hash"]),
        )
        if cursor.rowcount == 0:
            raise ServiceError("this link was already used")
        connection.execute(
            "UPDATE users SET username = ?, password_hash = ?, status = 'active' WHERE id = ?",
            (name, password_hash, row["user_id"]),
        )
        if purpose == "admin":
            connection.execute(
                "UPDATE users SET is_admin = 1 WHERE id = ?", (row["user_id"],)
            )
        else:
            connection.execute(
                "DELETE FROM accounts WHERE user_id = ?", (row["user_id"],)
            )
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (row["user_id"],))
        connection.execute("DELETE FROM user_tokens WHERE user_id = ?", (row["user_id"],))
    return get_user(db, row["user_id"]), purpose


def is_pending(db: Database, user_id: str, purpose: str) -> bool:
    timestamp = now()
    with db.connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM user_tokens WHERE user_id = ? AND purpose = ? "
            "AND used_at IS NULL AND expires_at > ? LIMIT 1",
            (user_id, purpose, timestamp),
        ).fetchone()
    return row is not None


def get_token_user(db: Database, token: str) -> User:
    """Return the user for a valid token or raise NotFound."""
    info = inspect(db, token)
    if info is None:
        raise NotFound("this link is invalid or has expired")
    return get_user(db, info["user_id"])
