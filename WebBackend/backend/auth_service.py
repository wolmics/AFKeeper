# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Single Microsoft auth service for website sign-in and account linking.

Two modes are supported:

* ``pkce`` (default for an approved app): browser Authorization Code + PKCE.
  The OAuth state is stored as a SHA-256 hash, the PKCE verifier is encrypted
  and bound to the flow id, and the browser holds an HttpOnly binder cookie.
  The callback consumes the flow atomically, so a state, code or cookie replay
  never creates a second session.
* ``device`` (legacy private fallback): Botcraft's public app with a device
  code. The device code is encrypted at rest and polled server-side.

Both modes set the HTTP-only binder cookie, and only the browser that started
a flow can complete it or poll its status. Both hand the Microsoft tokens to
`accounts` for the Xbox -> Minecraft exchange and atomic encrypted storage.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

from . import accounts, plans, users
from .config import Config
from .db import Database, now
from .errors import (
    Conflict,
    Forbidden,
    NotFound,
    ServiceError,
    Unauthorized,
    UpstreamError,
)
from .microsoft import AuthError, MicrosoftAuth, MsaToken, pkce_challenge
from .security import SecretBox, constant_time_equals, new_token, token_hash

log = logging.getLogger(__name__)

MS_BINDER_COOKIE = "ms_oauth"
MS_BINDER_PATH = "/api/auth/microsoft"


def _flow_aad(flow_id: str) -> str:
    return "ms_flow:" + flow_id


@dataclass(frozen=True)
class CallbackResult:
    flow_id: str | None
    login_user_id: str | None = None


@dataclass(frozen=True)
class PollResult:
    flow: dict[str, Any]
    login_user_id: str | None = None


class AuthService:
    def __init__(
        self,
        config: Config,
        db: Database,
        box: SecretBox,
        microsoft: MicrosoftAuth,
        *,
        on_accounts_changed: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.box = box
        self.microsoft = microsoft
        self._on_accounts_changed = on_accounts_changed

    # -- helpers -----------------------------------------------------------

    def _get_flow(self, flow_id: str) -> sqlite3.Row | None:
        with self.db.connect() as connection:
            return connection.execute(
                "SELECT * FROM ms_flows WHERE flow_id = ?", (flow_id,)
            ).fetchone()

    def _flow_out(
        self,
        row: sqlite3.Row,
        *,
        authorization_url: str = "",
        verification_uri: str = "",
        user_code: str = "",
        message: str = "",
        expires_in: int = 0,
    ) -> dict[str, Any]:
        status = row["status"]
        timestamp = now()
        if status in {"starting", "pending"} and int(row["expires_at"]) <= timestamp:
            status = "expired"
        if status == "pending" and not expires_in:
            expires_in = max(0, int(row["expires_at"]) - timestamp)
        return {
            "flow_id": row["flow_id"],
            "mode": row["mode"],
            "auth_mode": row["auth_mode"] or "device",
            "status": status,
            "authorization_url": authorization_url,
            "verification_uri": verification_uri,
            "user_code": user_code,
            "message": message,
            "expires_in": expires_in,
            "interval": max(1, int(row["interval_s"] or 5)),
            "error": row["error"],
            "account_id": row["account_id"],
        }

    def _finish(
        self,
        flow_id: str,
        status: str,
        error: str | None = None,
        *,
        user_id: str | None = None,
        account_id: str | None = None,
    ) -> None:
        with self.db.connect() as connection:
            if status == "complete":
                if user_id is not None:
                    connection.execute(
                        "UPDATE ms_flows SET status = ?, error = NULL, flow_secret = NULL, "
                        "user_id = ?, account_id = ? WHERE flow_id = ?",
                        (status, user_id, account_id, flow_id),
                    )
                else:
                    connection.execute(
                        "UPDATE ms_flows SET status = ?, error = NULL, flow_secret = NULL, "
                        "account_id = ? WHERE flow_id = ?",
                        (status, account_id, flow_id),
                    )
            else:
                connection.execute(
                    "UPDATE ms_flows SET status = ?, error = ?, flow_secret = NULL "
                    "WHERE flow_id = ?",
                    (status, error, flow_id),
                )

    def _consume(self, flow_id: str) -> bool:
        """Move a pending, unexpired flow to processing exactly once."""
        timestamp = now()
        with self.db.connect() as connection:
            cursor = connection.execute(
                "UPDATE ms_flows SET status = 'processing', next_poll_at = ? "
                "WHERE flow_id = ? AND status = 'pending' AND expires_at > ?",
                (timestamp, flow_id, timestamp),
            )
            return cursor.rowcount == 1

    # -- start -------------------------------------------------------------

    async def start(
        self, mode: str, user: users.User | None
    ) -> tuple[dict[str, Any], str]:
        """Start a flow. Returns (public flow payload, binder cookie or '')."""
        if self.config.demo_mode:
            raise ServiceError("Microsoft sign-in is disabled in demo mode")
        auth_mode = self.config.auth_mode
        if auth_mode is None:
            raise ServiceError(
                "Microsoft sign-in is disabled on this server; sign in with email and password"
            )
        if mode == "login" and not self.config.microsoft_signin:
            # Hiding the button is not enough: a login creates a website user,
            # so an open endpoint would bypass invite-only accounts.
            raise Forbidden("website sign-in with Microsoft is disabled on this server")
        if mode == "link":
            if user is None:
                raise Unauthorized("sign-in required to link another account")
            if user.status != "active":
                raise Forbidden("this account is disabled; contact an admin")
            plan = plans.plan_for(user)
            if accounts.count_accounts(self.db, user.id) >= plan.max_accounts:
                raise Conflict(f"you can have at most {plan.max_accounts} linked accounts")

        flow_id = "msf_" + new_token(24)
        binder = new_token(32)
        timestamp = now()
        expires_at = timestamp + self.config.ms_flow_ttl_s

        if auth_mode == "pkce":
            state = new_token(32)
            verifier = secrets.token_urlsafe(48)
            challenge = pkce_challenge(verifier)
            redirect_uri = self.config.ms_redirect
            try:
                authorization_url = self.microsoft.build_authorization_url(
                    state=state, code_challenge=challenge, redirect_uri=redirect_uri
                )
            except AuthError as failure:
                raise UpstreamError(
                    f"could not start the Microsoft sign-in: {failure}"
                ) from failure
            with self.db.connect() as connection:
                connection.execute(
                    "DELETE FROM ms_flows WHERE expires_at < ?", (timestamp - 86400,)
                )
                connection.execute(
                    "INSERT INTO ms_flows(flow_id, mode, auth_mode, user_id, state_hash, "
                    "binder_hash, flow_secret, redirect_uri, interval_s, status, "
                    "next_poll_at, created_at, expires_at) VALUES (?, ?, 'pkce', ?, ?, ?, ?, ?, "
                    "5, 'pending', 0, ?, ?)",
                    (
                        flow_id,
                        mode,
                        user.id if user else None,
                        token_hash(state),
                        token_hash(binder),
                        self.box.seal(verifier, _flow_aad(flow_id)),
                        redirect_uri,
                        timestamp,
                        expires_at,
                    ),
                )
            row = self._get_flow(flow_id)
            return self._flow_out(row, authorization_url=authorization_url), binder

        try:
            code = await self.microsoft.request_device_code()
        except AuthError as failure:
            raise UpstreamError(
                f"could not start the Microsoft sign-in: {failure}"
            ) from failure
        expires_at = timestamp + max(60, int(code.expires_in))
        with self.db.connect() as connection:
            connection.execute(
                "DELETE FROM ms_flows WHERE expires_at < ?", (timestamp - 86400,)
            )
            connection.execute(
                "INSERT INTO ms_flows(flow_id, mode, auth_mode, user_id, state_hash, "
                "binder_hash, flow_secret, interval_s, status, next_poll_at, created_at, "
                "expires_at) VALUES (?, ?, 'device', ?, NULL, ?, ?, ?, 'pending', 0, ?, ?)",
                (
                    flow_id,
                    mode,
                    user.id if user else None,
                    token_hash(binder),
                    self.box.seal(code.device_code, _flow_aad(flow_id)),
                    code.interval,
                    timestamp,
                    expires_at,
                ),
            )
        row = self._get_flow(flow_id)
        return (
            self._flow_out(
                row,
                verification_uri=code.verification_uri,
                user_code=code.user_code,
                message=code.message,
                expires_in=code.expires_in,
            ),
            binder,
        )

    # -- shared completion -------------------------------------------------

    async def _complete(
        self, flow_id: str, row: sqlite3.Row, msa: MsaToken
    ) -> CallbackResult:
        try:
            if row["mode"] == "link":
                owner = users.get_user(self.db, row["user_id"])
                account_id = await accounts.complete_link(
                    self.db,
                    self.box,
                    self.microsoft,
                    owner.id,
                    msa,
                    max_accounts=plans.plan_for(owner).max_accounts,
                )
                self._finish(flow_id, "complete", account_id=account_id)
                if self._on_accounts_changed is not None:
                    self._on_accounts_changed(owner.id)
                log.info("linked Minecraft account %s for %s", account_id, owner.id)
                return CallbackResult(flow_id=flow_id)

            user_id, account_id, _ = await accounts.complete_login(
                self.db,
                self.box,
                self.microsoft,
                msa,
                default_preset=self.config.default_preset,
            )
            self._finish(flow_id, "complete", user_id=user_id, account_id=account_id)
            log.info("Microsoft sign-in completed for %s", user_id)
            return CallbackResult(flow_id=flow_id, login_user_id=user_id)
        except (ServiceError, AuthError) as failure:
            if isinstance(failure, AuthError):
                log.warning("Microsoft sign-in failed: %s", failure)
            self._finish(flow_id, "error", str(failure))
            return CallbackResult(flow_id=flow_id)
        except Exception:
            log.exception("Microsoft sign-in flow failed")
            self._finish(flow_id, "error", "the sign-in failed; start again")
            return CallbackResult(flow_id=flow_id)

    # -- PKCE callback -----------------------------------------------------

    async def callback(
        self,
        *,
        state: str,
        code: str,
        error: str,
        error_description: str,
        binder: str,
    ) -> CallbackResult:
        """Consume a PKCE callback. Returns the flow id, or None if invalid."""
        if not state:
            return CallbackResult(flow_id=None)
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM ms_flows WHERE state_hash = ? AND auth_mode = 'pkce'",
                (token_hash(state),),
            ).fetchone()
        if row is None:
            return CallbackResult(flow_id=None)
        flow_id = row["flow_id"]

        # The flow only completes in the same browser that started it.
        if (
            not binder
            or not row["binder_hash"]
            or not constant_time_equals(token_hash(binder), str(row["binder_hash"]))
        ):
            return CallbackResult(flow_id=None)

        if row["status"] != "pending":
            return CallbackResult(flow_id=flow_id)
        if int(row["expires_at"]) <= now():
            self._finish(flow_id, "error", "the Microsoft sign-in expired; start again")
            return CallbackResult(flow_id=flow_id)
        if not self._consume(flow_id):
            return CallbackResult(flow_id=flow_id)

        if error:
            log.info("Microsoft callback returned error for flow %s: %s", flow_id, error)
            message = (
                "the Microsoft sign-in was declined"
                if error == "access_denied"
                else "the Microsoft sign-in failed; start again"
            )
            self._finish(flow_id, "error", message)
            return CallbackResult(flow_id=flow_id)
        if not code:
            self._finish(flow_id, "error", "Microsoft returned no sign-in code; start again")
            return CallbackResult(flow_id=flow_id)

        try:
            verifier = self.box.unseal(row["flow_secret"], _flow_aad(flow_id))
            msa = await self.microsoft.exchange_code(
                code,
                verifier,
                redirect_uri=row["redirect_uri"] or self.config.ms_redirect,
            )
        except AuthError as failure:
            self._finish(flow_id, "error", str(failure))
            return CallbackResult(flow_id=flow_id)
        except Exception:
            log.exception("Microsoft code exchange failed for flow %s", flow_id)
            self._finish(flow_id, "error", "the Microsoft sign-in failed; start again")
            return CallbackResult(flow_id=flow_id)
        return await self._complete(flow_id, row, msa)

    # -- polling (legacy device flow) --------------------------------------

    def _binder_ok(self, row: sqlite3.Row, binder: str) -> bool:
        return bool(
            binder
            and row["binder_hash"]
            and constant_time_equals(token_hash(binder), str(row["binder_hash"]))
        )

    async def poll(
        self, flow_id: str, user: users.User | None, binder: str
    ) -> PollResult:
        row = self._get_flow(flow_id)
        if row is None:
            raise NotFound("sign-in not found")
        if row["auth_mode"] == "device" and not self._binder_ok(row, binder):
            raise NotFound("sign-in not found")
        if row["mode"] == "link" and (user is None or user.id != row["user_id"]):
            raise NotFound("sign-in not found")
        if row["status"] != "pending":
            return PollResult(self._flow_out(row))

        timestamp = now()
        if int(row["expires_at"]) <= timestamp:
            self._finish(flow_id, "error", "the Microsoft sign-in expired; start again")
            return PollResult(self._flow_out(self._get_flow(flow_id)))

        # PKCE flows finish only in the callback; polling is read-only.
        if (row["auth_mode"] or "device") != "device":
            return PollResult(self._flow_out(row))
        if timestamp < int(row["next_poll_at"]):
            return PollResult(self._flow_out(row))

        with self.db.connect() as connection:
            connection.execute(
                "UPDATE ms_flows SET next_poll_at = ? WHERE flow_id = ?",
                (timestamp + max(1, int(row["interval_s"] or 5)), flow_id),
            )
        try:
            device_code = self.box.unseal(row["flow_secret"], _flow_aad(flow_id))
            msa = await self.microsoft.poll_device_code(device_code)
        except AuthError as failure:
            log.info("Microsoft sign-in failed: %s", failure)
            self._finish(flow_id, "error", str(failure))
            return PollResult(self._flow_out(self._get_flow(flow_id)))
        except Exception:
            log.exception("Microsoft device sign-in failed for flow %s", flow_id)
            self._finish(flow_id, "error", "the sign-in failed; start again")
            return PollResult(self._flow_out(self._get_flow(flow_id)))
        if msa is None:
            return PollResult(self._flow_out(row))

        if not self._consume(flow_id):
            return PollResult(self._flow_out(self._get_flow(flow_id)))
        result = await self._complete(flow_id, row, msa)
        return PollResult(
            self._flow_out(self._get_flow(flow_id)),
            login_user_id=result.login_user_id,
        )

    def cancel(self, flow_id: str, user: users.User | None, binder: str) -> None:
        row = self._get_flow(flow_id)
        if row is None or not self._binder_ok(row, binder):
            raise NotFound("sign-in not found")
        if row["mode"] == "link" and (user is None or user.id != row["user_id"]):
            raise NotFound("sign-in not found")
        with self.db.connect() as connection:
            # A flow that is already processing or finished is kept.
            connection.execute(
                "DELETE FROM ms_flows WHERE flow_id = ? AND status = 'pending'",
                (flow_id,),
            )
