# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Account linking and long-lived Microsoft token custody.

The only long-lived secret is the MSA refresh token. It is encrypted with
AES-GCM before it touches the database and is bound to the account row id.
Minecraft access tokens are cached too, but they are short-lived and can always
be re-minted from the refresh token.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
from dataclasses import dataclass

from . import plans
from .db import Database, now
from .errors import Conflict, Forbidden, NotFound, ReauthRequired, ServiceError
from .microsoft import InvalidGrant, MicrosoftAuth, MsaToken
from .security import SecretBox

log = logging.getLogger(__name__)

_refresh_locks: dict[str, asyncio.Lock] = {}

# Accounts from the legacy Botcraft public client are refreshed on login.live.com.
LEGACY_TOKEN_SOURCE = "v1"
# Accounts from an approved Microsoft app (Authorization Code + PKCE).
PKCE_TOKEN_SOURCE = "pkce"
# Demo-mode accounts have no Microsoft identity at all.
DEMO_TOKEN_SOURCE = "demo"
# Accounts linked through the old BotServer Botcraft cache. Migration marks
# them as needing a re-link; the value is kept so the UI and API can explain it.
BOTCRAFT_TOKEN_SOURCE = "botcraft"


def _lock_for(account_id: str) -> asyncio.Lock:
    lock = _refresh_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[account_id] = lock
    return lock


@dataclass(frozen=True)
class Account:
    id: str
    user_id: str
    mc_uuid: str
    mc_name: str
    token_source: str
    auth_profile: str
    mc_token_expires_at: int
    reauth_required: bool
    reauth_reason: str
    created_at: int
    last_used_at: int | None


def _account_from_row(row: sqlite3.Row) -> Account:
    return Account(
        id=row["id"],
        user_id=row["user_id"],
        mc_uuid=row["mc_uuid"],
        mc_name=row["mc_name"],
        token_source=row["token_source"],
        auth_profile=row["auth_profile"] or "",
        mc_token_expires_at=int(row["mc_token_expires_at"] or 0),
        reauth_required=bool(row["reauth_required"]),
        reauth_reason=row["reauth_reason"] or "",
        created_at=int(row["created_at"]),
        last_used_at=int(row["last_used_at"]) if row["last_used_at"] else None,
    )


def get_account(db: Database, account_id: str, user_id: str | None = None) -> Account:
    with db.connect() as connection:
        if user_id is None:
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ? AND user_id = ?",
                (account_id, user_id),
            ).fetchone()
    if row is None:
        raise NotFound("account not found")
    return _account_from_row(row)


def count_accounts(db: Database, user_id: str) -> int:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM accounts WHERE user_id = ?", (user_id,)
        ).fetchone()
    return int(row["count"])


def list_accounts(db: Database, user_id: str) -> list[Account]:
    with db.connect() as connection:
        rows = connection.execute(
            "SELECT * FROM accounts WHERE user_id = ? ORDER BY created_at",
            (user_id,),
        ).fetchall()
    return [_account_from_row(row) for row in rows]


def _store_tokens(
    connection: sqlite3.Connection,
    box: SecretBox,
    account_id: str,
    *,
    refresh_token: str | None,
    mc_token: str | None,
    mc_expires_in: int | None,
    profile_uuid: str | None = None,
    profile_name: str | None = None,
    token_source: str | None = None,
) -> None:
    timestamp = now()
    if token_source:
        connection.execute(
            "UPDATE accounts SET token_source = ?, updated_at = ? WHERE id = ?",
            (token_source, timestamp, account_id),
        )
    if refresh_token:
        connection.execute(
            "UPDATE accounts SET refresh_token = ?, updated_at = ? WHERE id = ?",
            (box.seal(refresh_token, account_id), timestamp, account_id),
        )
    if mc_token:
        connection.execute(
            "UPDATE accounts SET mc_token = ?, mc_token_expires_at = ?, updated_at = ? "
            "WHERE id = ?",
            (
                box.seal(mc_token, account_id),
                timestamp + int(mc_expires_in or 0) - 60,
                timestamp,
                account_id,
            ),
        )
    if profile_name:
        connection.execute(
            "UPDATE accounts SET mc_uuid = ?, mc_name = ?, updated_at = ? WHERE id = ?",
            (profile_uuid or "", profile_name, timestamp, account_id),
        )
    connection.execute(
        "UPDATE accounts SET reauth_required = 0, reauth_reason = NULL WHERE id = ?",
        (account_id,),
    )


def _insert_account(
    connection: sqlite3.Connection,
    box: SecretBox,
    *,
    account_id: str,
    user_id: str,
    mc_uuid: str,
    mc_name: str,
    refresh_token: str,
    token_source: str,
    mc_token: str,
    mc_expires_in: int,
) -> None:
    timestamp = now()
    connection.execute(
        """
        INSERT INTO accounts (
            id, user_id, mc_uuid, mc_name, refresh_token, token_source,
            mc_token, mc_token_expires_at, created_at, updated_at, last_used_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            account_id,
            user_id,
            mc_uuid,
            mc_name,
            box.seal(refresh_token, account_id),
            token_source,
            box.seal(mc_token, account_id),
            timestamp + mc_expires_in - 60,
            timestamp,
            timestamp,
            timestamp,
        ),
    )


async def complete_login(
    db: Database, box: SecretBox, ms: MicrosoftAuth, msa: MsaToken,
    *, default_preset: str = plans.DEFAULT_PRESET,
) -> tuple[str, str, bool]:
    """Finish a device-code sign-in. Returns (user_id, account_id, user_created)."""
    profile = await ms.minecraft_profile(msa.access_token)

    with db.connect() as connection:
        existing = connection.execute(
            "SELECT * FROM accounts WHERE mc_uuid = ?", (profile.uuid,)
        ).fetchone()
        if existing is not None:
            owner = connection.execute(
                "SELECT status FROM users WHERE id = ?", (existing["user_id"],)
            ).fetchone()
            if owner is None or owner["status"] != "active":
                raise Forbidden("this account is disabled; contact an admin")
            # Same Minecraft account signing in again: reuse the user and
            # refresh the stored secrets instead of creating a duplicate.
            _store_tokens(
                connection,
                box,
                existing["id"],
                refresh_token=msa.refresh_token or None,
                mc_token=profile.mc_token,
                mc_expires_in=profile.expires_in,
                profile_uuid=profile.uuid,
                profile_name=profile.name,
                token_source=msa.source,
            )
            connection.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?",
                (now(), existing["user_id"]),
            )
            return existing["user_id"], existing["id"], False

        preset = plans.PRESETS.get(default_preset) or plans.PRESETS[plans.DEFAULT_PRESET]
        user_id = "usr_" + secrets.token_hex(12)
        account_id = "acc_" + secrets.token_hex(12)
        connection.execute(
            "INSERT INTO users(id, display_name, status, quota_preset, max_accounts, "
            "max_bots, max_smart_bots, is_admin, created_at, last_login_at) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 0, ?, ?)",
            (
                user_id,
                profile.name,
                preset.slug,
                preset.max_accounts,
                preset.max_bots,
                preset.max_smart_bots,
                now(),
                now(),
            ),
        )
        _insert_account(
            connection,
            box,
            account_id=account_id,
            user_id=user_id,
            mc_uuid=profile.uuid,
            mc_name=profile.name,
            refresh_token=msa.refresh_token,
            token_source=msa.source,
            mc_token=profile.mc_token,
            mc_expires_in=profile.expires_in,
        )
        return user_id, account_id, True


async def complete_link(
    db: Database,
    box: SecretBox,
    ms: MicrosoftAuth,
    user_id: str,
    msa: MsaToken,
    *,
    max_accounts: int,
) -> str:
    """Attach another Minecraft account to an existing website user."""
    profile = await ms.minecraft_profile(msa.access_token)

    with db.connect() as connection:
        owner = connection.execute(
            "SELECT status FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if owner is None:
            raise NotFound("user not found")
        if owner["status"] != "active":
            raise Forbidden("this account is disabled; contact an admin")
        existing = connection.execute(
            "SELECT * FROM accounts WHERE mc_uuid = ?", (profile.uuid,)
        ).fetchone()
        if existing is not None:
            if existing["user_id"] != user_id:
                raise Conflict("this Minecraft account is already linked to another user")
            _store_tokens(
                connection,
                box,
                existing["id"],
                refresh_token=msa.refresh_token or None,
                mc_token=profile.mc_token,
                mc_expires_in=profile.expires_in,
                profile_uuid=profile.uuid,
                profile_name=profile.name,
                token_source=msa.source,
            )
            return existing["id"]

        count = int(
            connection.execute(
                "SELECT COUNT(*) AS count FROM accounts WHERE user_id = ?", (user_id,)
            ).fetchone()["count"]
        )
        if count >= max_accounts:
            raise Conflict(f"your plan allows at most {max_accounts} linked accounts")

        account_id = "acc_" + secrets.token_hex(12)
        _insert_account(
            connection,
            box,
            account_id=account_id,
            user_id=user_id,
            mc_uuid=profile.uuid,
            mc_name=profile.name,
            refresh_token=msa.refresh_token,
            token_source=msa.source,
            mc_token=profile.mc_token,
            mc_expires_in=profile.expires_in,
        )
        return account_id


async def ensure_mc_token(
    db: Database,
    box: SecretBox,
    ms: MicrosoftAuth,
    account_id: str,
    *,
    margin_s: int = 600,
    force: bool = False,
) -> str:
    """Return a usable Minecraft access token, refreshing it if needed."""
    account = get_account(db, account_id)
    if account.reauth_required:
        raise ReauthRequired(
            f"{account.mc_name} has to sign in again"
            + (f": {account.reauth_reason}" if account.reauth_reason else "")
        )

    with db.connect() as connection:
        row = connection.execute(
            "SELECT mc_token, mc_token_expires_at, refresh_token, token_source "
            "FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
    if row is None:
        raise NotFound("account not found")

    if row["token_source"] == DEMO_TOKEN_SOURCE:
        # Simulated account: the demo bot server ignores the token.
        return "demo-mode-token"

    if row["token_source"] == BOTCRAFT_TOKEN_SOURCE:
        raise ReauthRequired(
            f"{account.mc_name} has to sign in again: link the account again through "
            "Microsoft sign-in"
        )

    if not force and row["mc_token"] and int(row["mc_token_expires_at"] or 0) > now() + margin_s:
        return box.unseal(row["mc_token"], account_id)

    async with _lock_for(account_id):
        # Another request may have refreshed while this one waited.
        with db.connect() as connection:
            row = connection.execute(
                "SELECT mc_token, mc_token_expires_at, refresh_token, token_source "
                "FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise NotFound("account not found")
        if not force and row["mc_token"] and int(row["mc_token_expires_at"] or 0) > now() + margin_s:
            return box.unseal(row["mc_token"], account_id)

        try:
            refresh_token = box.unseal(row["refresh_token"], account_id)
            source = "pkce" if row["token_source"] == PKCE_TOKEN_SOURCE else "v1"
            msa = await ms.refresh(refresh_token, source=source)
            profile = await ms.minecraft_profile(msa.access_token)
        except InvalidGrant as error:
            with db.connect() as connection:
                connection.execute(
                    "UPDATE accounts SET reauth_required = 1, reauth_reason = ? WHERE id = ?",
                    ("Microsoft sign-in expired", account_id),
                )
            raise ReauthRequired(str(error)) from error
        except ServiceError:
            raise
        except Exception as error:
            raise ServiceError(f"could not refresh the Minecraft token: {error}") from error

        if profile.uuid and profile.uuid != account.mc_uuid:
            raise Conflict("the Microsoft account returned a different Minecraft account")

        with db.connect() as connection:
            _store_tokens(
                connection,
                box,
                account_id,
                refresh_token=msa.refresh_token or None,
                mc_token=profile.mc_token,
                mc_expires_in=profile.expires_in,
            )
            connection.execute(
                "UPDATE accounts SET last_used_at = ? WHERE id = ?", (now(), account_id)
            )
        log.info("refreshed Minecraft token for %s", account.mc_name)
        return profile.mc_token


def delete_account(db: Database, user_id: str, account_id: str) -> None:
    with db.connect() as connection:
        active = connection.execute(
            "SELECT COUNT(*) AS count FROM bots WHERE account_id = ? AND stopped_at IS NULL",
            (account_id,),
        ).fetchone()
        if int(active["count"]) > 0:
            raise Conflict("stop the bots using this account before removing it")
        cursor = connection.execute(
            "DELETE FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)
        )
        if cursor.rowcount == 0:
            raise NotFound("account not found")
