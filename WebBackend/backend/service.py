# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Website-facing business logic: accounts, bots, auth flows and admin stats."""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
import sqlite3
import time
from typing import Any

from . import accounts, audit, plans, users
from .botserver import BotServerClient, BotServerError
from .config import Config
from .db import Database, now
from .errors import (
    Conflict,
    Forbidden,
    NotFound,
    ReauthRequired,
    ServiceError,
    UpstreamError,
)
from .microsoft import MicrosoftAuth
from .security import SecretBox

log = logging.getLogger(__name__)

# BotServer reports the last connect failure in `error`. These are the ones a
# fresh token can plausibly fix, so they are worth an automatic restart.
AUTH_ERROR_HINTS = (
    "token",
    "authenticat",
    "invalid credential",
    "session",
    "401",
    "403",
    "expired",
)

SUPPORTED_COMMANDS = set(plans.COMMANDS)


def _as_bot(row: sqlite3.Row, live: dict[str, dict]) -> dict[str, Any]:
    current = live.get(row["bot_id"], {})
    kind = plans.normalize_kind(str(row["kind"])) or str(row["kind"])
    capabilities = current.get("capabilities")
    if not isinstance(capabilities, list):
        capabilities = plans.capabilities_for(kind)
    return {
        "bot_id": row["bot_id"],
        "account_id": row["account_id"],
        "kind": kind,
        "mc_version": current.get("mc_version") or row["mc_version"] or None,
        "capabilities": [str(item) for item in capabilities],
        "host": row["host"],
        "port": int(row["port"]),
        "state": current.get("state") or row["last_state"] or "starting",
        "name": current.get("name") or None,
        "health": current.get("health"),
        "pos": current.get("pos"),
        "following": bool(current.get("following", False)),
        "low_health_disconnect": float(row["low_health_disconnect"] or 0),
        "error": current.get("error") or row["last_error"] or None,
        "created_at": int(row["created_at"]),
    }


def _validate_command(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action", ""))
    if action not in SUPPORTED_COMMANDS:
        raise ServiceError(f"unknown action '{action}'")

    if action == "cancel":
        return {"action": action}

    if action == "follow":
        player = str(payload.get("player", "")).strip()
        if not player or len(player) > 32:
            raise ServiceError("follow needs a player name")
        return {"action": action, "player": player}

    if action == "goto":
        try:
            x = float(payload["x"])
            y = float(payload["y"])
            z = float(payload["z"])
        except (KeyError, TypeError, ValueError) as error:
            raise ServiceError("goto needs numeric x, y and z") from error
        if not all(math.isfinite(value) and abs(value) < 30_000_000 for value in (x, y, z)):
            raise ServiceError("goto coordinates are out of range")
        return {"action": action, "x": x, "y": y, "z": z}

    if action == "say":
        message = str(payload.get("message", ""))
        if not message.strip() or len(message) > 240:
            raise ServiceError("say needs a message of at most 240 characters")
        return {"action": action, "message": message}

    return {"action": "unfollow"}


class BotService:
    def __init__(
        self,
        config: Config,
        db: Database,
        box: SecretBox,
        microsoft: MicrosoftAuth,
        botserver: BotServerClient | None,
    ) -> None:
        self.config = config
        self.db = db
        self.box = box
        self.microsoft = microsoft
        self.bots = botserver

        self._subscribers: set[asyncio.Queue[dict]] = set()
        self._owners: dict[str, str] = {}
        self._state_since: dict[str, float] = {}
        self._last_state: dict[str, str] = {}
        self._last_recovery: dict[str, float] = {}
        self._supervisor: asyncio.Task | None = None
        self._started_at = time.time()
        self._start_lock = asyncio.Lock()
        self._restore_lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT bot_id, user_id FROM bots WHERE stopped_at IS NULL"
            ).fetchall()
        self._owners = {row["bot_id"]: row["user_id"] for row in rows}
        self._supervisor = asyncio.create_task(self._supervise(), name="token-supervisor")

    async def close(self) -> None:
        if self._supervisor is not None:
            self._supervisor.cancel()
            try:
                await self._supervisor
            except (asyncio.CancelledError, Exception):
                pass
            self._supervisor = None

    # -- event fan-out -----------------------------------------------------

    def subscribe(self) -> asyncio.Queue[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict]) -> None:
        self._subscribers.discard(queue)

    def publish(self, payload: dict) -> None:
        self._publish(payload)

    def accounts_changed(self, user_id: str) -> None:
        self._publish({"type": "event.accounts", "user_id": user_id, "data": {}})

    def _publish(self, payload: dict) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(payload)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    async def on_event(self, message: dict) -> None:
        bot_id = message.get("bot_id")
        message_type = message.get("type", "")
        if not isinstance(bot_id, str):
            return

        owner = self._owners.get(bot_id)
        if owner is None:
            # Not one of the bots this service created: ignore it instead of
            # leaking another manager's bot activity.
            return

        data = message.get("data") or {}
        if message_type == "event.status":
            state = str(data.get("state", ""))
            if state and self._last_state.get(bot_id) != state:
                self._last_state[bot_id] = state
                self._state_since[bot_id] = time.monotonic()
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE bots SET last_state = ?, last_error = ? "
                    "WHERE bot_id = ? AND stopped_at IS NULL",
                    (state or None, (data.get("error") or None), bot_id),
                )
        elif message_type == "event.kicked":
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE bots SET last_error = ? WHERE bot_id = ? AND stopped_at IS NULL",
                    (data.get("reason") or "kicked", bot_id),
                )

        self._publish(
            {"type": message_type, "bot_id": bot_id, "data": data, "user_id": owner}
        )

    async def on_auth(self, message: dict) -> None:
        """Handle `event.auth` from BotServer's Botcraft device flow."""
        login_id = message.get("login_id")
        if not isinstance(login_id, str):
            return
        data = message.get("data") or {}
        status = str(data.get("status", ""))

        with self.db.connect() as connection:
            flow = connection.execute(
                "SELECT * FROM auth_flows WHERE login_id = ?", (login_id,)
            ).fetchone()
        if flow is None or flow["status"] in {"success", "error", "cancelled"}:
            return
        owner = flow["user_id"]

        if status == "code":
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE auth_flows SET status = 'pending', verification_uri = ?, "
                    "user_code = ?, message = ?, error = NULL WHERE login_id = ?",
                    (
                        str(data.get("verification_uri") or ""),
                        str(data.get("user_code") or ""),
                        str(data.get("message") or ""),
                        login_id,
                    ),
                )
            self._publish(
                {
                    "type": "event.auth",
                    "login_id": login_id,
                    "user_id": owner,
                    "data": {"status": "pending", "user_code": data.get("user_code")},
                }
            )
            return

        if status == "cancelled":
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE auth_flows SET status = 'cancelled' WHERE login_id = ?",
                    (login_id,),
                )
            self._publish(
                {"type": "event.auth", "login_id": login_id, "user_id": owner,
                 "data": {"status": "cancelled"}}
            )
            return

        if status != "success":
            reason = str(data.get("error") or "Botcraft sign-in failed")
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE auth_flows SET status = 'error', error = ? WHERE login_id = ?",
                    (reason, login_id),
                )
            self._publish(
                {"type": "event.auth", "login_id": login_id, "user_id": owner,
                 "data": {"status": "error", "error": reason}}
            )
            return

        mc_name = str(data.get("mc_name") or "")
        mc_uuid = str(data.get("mc_uuid") or "")
        try:
            user = users.get_user(self.db, owner)
            if user.status != "active":
                raise Forbidden("this account is disabled; contact an admin")
            plan = plans.plan_for(user)
            with self.db.connect() as connection:
                existing = connection.execute(
                    "SELECT user_id FROM accounts WHERE mc_uuid = ?", (mc_uuid,)
                ).fetchone()
                count = int(
                    connection.execute(
                        "SELECT COUNT(*) AS count FROM accounts WHERE user_id = ?",
                        (owner,),
                    ).fetchone()["count"]
                )
            if existing is None and count >= plan.max_accounts:
                raise Conflict(
                    f"your plan allows at most {plan.max_accounts} linked accounts"
                )

            account = accounts.upsert_botcraft_account(
                self.db,
                self.box,
                user_id=owner,
                profile=str(data.get("profile") or flow["profile"]),
                mc_name=mc_name,
                mc_uuid=mc_uuid,
            )
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE auth_flows SET status = 'success', account_id = ? "
                    "WHERE login_id = ?",
                    (account.id, login_id),
                )
            self.accounts_changed(owner)
            log.info("linked %s (%s) to %s through Botcraft", account.mc_name, account.mc_uuid, owner)
        except (Conflict, ServiceError) as error:
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE auth_flows SET status = 'error', error = ? WHERE login_id = ?",
                    (str(error), login_id),
                )
            self._publish(
                {"type": "event.auth", "login_id": login_id, "user_id": owner,
                 "data": {"status": "error", "error": str(error)}}
            )
        except Exception:
            log.exception("could not store Botcraft account for %s", login_id)
            self._fail_flow(login_id, "could not store the Minecraft account")

    async def on_sync(self, snapshot: dict[str, dict]) -> None:
        """Reconcile the database after a (re)connect to BotServer."""
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bots WHERE stopped_at IS NULL"
            ).fetchall()

        for row in rows:
            live = snapshot.get(row["bot_id"])
            if live is not None:
                live_version = str(live.get("mc_version") or "")
                if live_version and live_version != (row["mc_version"] or ""):
                    with self.db.connect() as connection:
                        connection.execute(
                            "UPDATE bots SET mc_version = ? WHERE bot_id = ?",
                            (live_version, row["bot_id"]),
                        )
                continue
            if now() - int(row["created_at"]) < 30:
                continue  # still starting, the next sync will tell

            log.warning("bot %s is gone from the bot server", row["bot_id"])
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE bots SET stopped_at = ?, last_state = 'stopped', "
                    "last_error = ? WHERE bot_id = ?",
                    (now(), "bot server no longer has this bot", row["bot_id"]),
                )
            self._state_since.pop(row["bot_id"], None)
            self._publish(
                {
                    "type": "event.status",
                    "bot_id": row["bot_id"],
                    "data": {"state": "stopped", "error": "bot server no longer has this bot"},
                    "user_id": row["user_id"],
                }
            )
            if self.config.auto_restore_bots:
                asyncio.create_task(self._restore(dict(row)))

    # -- read --------------------------------------------------------------

    def server_mc_version(self) -> str | None:
        if self.bots is None:
            return None
        version = str(getattr(self.bots, "mc_version", "") or "")
        return version or None

    def user_bots(self, user_id: str) -> list[dict]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bots WHERE user_id = ? AND stopped_at IS NULL "
                "ORDER BY created_at",
                (user_id,),
            ).fetchall()
        live = self.bots.snapshot if self.bots is not None else {}
        return [_as_bot(row, live) for row in rows]

    def get_bot(self, user_id: str, bot_id: str) -> dict:
        row = self._bot_row(user_id, bot_id)
        live = self.bots.snapshot if self.bots is not None else {}
        return _as_bot(row, live)

    def _bot_row(self, user_id: str, bot_id: str) -> sqlite3.Row:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM bots WHERE bot_id = ? AND user_id = ? AND stopped_at IS NULL",
                (bot_id, user_id),
            ).fetchone()
        if row is None:
            raise NotFound("bot not found")
        return row

    # -- Botcraft account linking -----------------------------------------

    def botcraft_auth_available(self) -> bool:
        if not self.config.botcraft_auth or self.bots is None:
            return False
        return "botcraft-auth" in getattr(self.bots, "features", set())

    def _flow_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        status = row["status"]
        if status in {"starting", "pending"} and int(row["expires_at"]) <= now():
            status = "expired"
        return {
            "login_id": row["login_id"],
            "status": status,
            "profile": row["profile"],
            "verification_uri": row["verification_uri"] or "",
            "user_code": row["user_code"] or "",
            "message": row["message"] or "",
            "expires_at": int(row["expires_at"]),
            "account_id": row["account_id"],
            "error": row["error"],
        }

    def _flow_row(self, user_id: str, login_id: str) -> sqlite3.Row:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM auth_flows WHERE login_id = ? AND user_id = ?",
                (login_id, user_id),
            ).fetchone()
        if row is None:
            raise NotFound("sign-in not found")
        return row

    async def start_botcraft_login(self, user: users.User) -> dict[str, Any]:
        if not self.config.botcraft_auth:
            raise Forbidden("Botcraft sign-in is disabled on this server")
        if self.bots is None or not self.bots.connected:
            raise UpstreamError("the bot server is not connected")
        if not self.botcraft_auth_available():
            raise UpstreamError(
                "the bot server was started without --botcraft-auth; restart it with that flag"
            )

        if user.status != "active":
            raise Forbidden("this account is disabled; contact an admin")
        plan = plans.plan_for(user)
        if accounts.count_accounts(self.db, user.id) >= plan.max_accounts:
            raise Conflict(f"your plan allows at most {plan.max_accounts} linked accounts")

        login_id = "login_" + secrets.token_hex(12)
        profile = "bs-" + secrets.token_hex(10)
        timestamp = now()
        with self.db.connect() as connection:
            connection.execute(
                "DELETE FROM auth_flows WHERE expires_at < ?", (timestamp - 86400,)
            )
            connection.execute(
                "INSERT INTO auth_flows(login_id, user_id, profile, status, expires_at, "
                "created_at) VALUES (?, ?, ?, 'starting', ?, ?)",
                (login_id, user.id, profile, timestamp + self.config.botcraft_login_ttl_s, timestamp),
            )

        try:
            reply = await self.bots.request(
                "auth.start", None, {"profile": profile}, login_id=login_id, timeout=20
            )
        except BotServerError as error:
            self._fail_flow(login_id, str(error))
            raise UpstreamError(str(error)) from error

        if not reply.get("ok"):
            message = str(reply.get("error") or "bot server rejected the sign-in")
            self._fail_flow(login_id, message)
            raise UpstreamError(message)

        return self._flow_dict(self._flow_row(user.id, login_id))

    async def get_botcraft_login(self, user_id: str, login_id: str) -> dict[str, Any]:
        return self._flow_dict(self._flow_row(user_id, login_id))

    async def cancel_botcraft_login(self, user_id: str, login_id: str) -> None:
        row = self._flow_row(user_id, login_id)
        if row["status"] not in {"starting", "pending"}:
            return
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE auth_flows SET status = 'cancelled' WHERE login_id = ?",
                (login_id,),
            )
        if self.bots is not None and self.bots.connected:
            try:
                await self.bots.request("auth.cancel", None, login_id=login_id, timeout=5)
            except BotServerError:
                pass

    def _fail_flow(self, login_id: str, error: str) -> None:
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE auth_flows SET status = 'error', error = ? WHERE login_id = ?",
                (error, login_id),
            )

    # -- writes ------------------------------------------------------------

    async def _auth_payload(self, account: accounts.Account, *, force: bool = False) -> dict[str, str]:
        if account.token_source == accounts.BOTCRAFT_TOKEN_SOURCE:
            if not account.auth_profile:
                raise ReauthRequired(f"{account.mc_name} has to be linked again")
            return {"profile": account.auth_profile}
        token = await accounts.ensure_mc_token(
            self.db,
            self.box,
            self.microsoft,
            account.id,
            margin_s=self.config.token_refresh_margin_s,
            force=force,
        )
        return {"token": token}

    def _check_start_quota(
        self,
        user: users.User,
        plan: plans.Plan,
        kind: str,
        account_id: str,
    ) -> None:
        with self.db.connect() as connection:
            active = connection.execute(
                "SELECT COUNT(*) AS count FROM bots WHERE user_id = ? AND stopped_at IS NULL",
                (user.id,),
            ).fetchone()
            if int(active["count"]) >= plan.max_bots:
                raise Conflict(
                    f"your plan allows at most {plan.max_bots} bots at the same time"
                )
            if kind == plans.KIND_SMART:
                smart = connection.execute(
                    "SELECT COUNT(*) AS count FROM bots WHERE user_id = ? AND kind = 'SMART' "
                    "AND stopped_at IS NULL",
                    (user.id,),
                ).fetchone()
                if int(smart["count"]) >= plan.max_smart_bots:
                    raise Conflict(
                        f"your plan allows at most {plan.max_smart_bots} Smart bots at the same time"
                    )
            busy = connection.execute(
                "SELECT bot_id FROM bots WHERE account_id = ? AND stopped_at IS NULL",
                (account_id,),
            ).fetchone()
            if busy is not None:
                raise Conflict("this account already has a running bot")

    async def start_bot(
        self,
        user: users.User,
        account_id: str,
        host: str,
        port: int,
        kind: str,
        low_health_disconnect: float = 0.0,
    ) -> dict:
        if self.bots is None or not self.bots.connected:
            raise UpstreamError("the bot server is not connected")
        if user.status != "active":
            raise Forbidden("this account is disabled; contact an admin")

        plan = plans.plan_for(user)
        normalized = plans.normalize_kind(kind)
        if normalized is None:
            raise ServiceError("kind must be CONNECTION or SMART (legacy aliases AFK and ACTIVE are accepted)")
        kind = normalized
        if kind not in plan.allowed_kinds:
            raise Forbidden(
                "your plan does not include Smart bots; ask an admin to raise your Smart bot limit"
            )
        if low_health_disconnect < 0 or low_health_disconnect > 20:
            raise ServiceError("low_health_disconnect must be between 0 (off) and 20")

        account = accounts.get_account(self.db, account_id, user.id)
        if account.reauth_required:
            raise ReauthRequired(f"{account.mc_name} has to sign in again")
        self._check_start_quota(user, plan, kind, account_id)

        # Resolve credentials before touching BotServer; a reauth failure must
        # not leave a half-created bot behind.
        auth = await self._auth_payload(account)

        async with self._start_lock:
            # Re-check under the lock so two simultaneous starts cannot pass
            # the total or Smart limit together.
            self._check_start_quota(user, plan, kind, account_id)
            bot_id = "bot_" + secrets.token_hex(8)
            with self.db.connect() as connection:
                connection.execute(
                    "INSERT INTO bots(bot_id, user_id, account_id, kind, mc_version, host, port, "
                    "low_health_disconnect, created_at, last_state) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        bot_id, user.id, account_id, kind, self.server_mc_version(), host, port,
                        low_health_disconnect, now(), "starting",
                    ),
                )
            self._owners[bot_id] = user.id
            self._state_since[bot_id] = time.monotonic()

            try:
                reply = await self.bots.request(
                    "bot.start",
                    bot_id,
                    {
                        "kind": kind,
                        "host": host,
                        "port": port,
                        "auth": auth,
                        "low_health_disconnect": low_health_disconnect,
                    },
                )
            except BotServerError as error:
                self._mark_stopped(bot_id, f"bot server did not accept the bot: {error}")
                raise UpstreamError(str(error)) from error

            if not reply.get("ok"):
                message = str(reply.get("error") or "bot server rejected the bot")
                self._mark_stopped(bot_id, message)
                raise UpstreamError(message)

        log.info(
            "user %s started bot %s (%s, %s) on %s:%d",
            user.id, bot_id, account.mc_name, kind, host, port,
        )
        return self.get_bot(user.id, bot_id)

    async def stop_bot(self, user_id: str, bot_id: str) -> None:
        row = self._bot_row(user_id, bot_id)
        if self.bots is None:
            raise UpstreamError("the bot server is not connected")

        error: str | None = None
        try:
            reply = await self.bots.request("bot.stop", bot_id, timeout=60)
            if not reply.get("ok"):
                error = str(reply.get("error") or "bot server rejected the request")
        except BotServerError as failure:
            error = str(failure)

        if error is not None and "unknown bot_id" not in error:
            raise UpstreamError(error)

        self._mark_stopped(bot_id, error)
        self._publish(
            {
                "type": "event.status",
                "bot_id": bot_id,
                "data": {"state": "stopped"},
                "user_id": row["user_id"],
            }
        )

    async def send_command(self, user: users.User, bot_id: str, payload: dict) -> None:
        plan = plans.plan_for(user)
        if user.status != "active" or not plan.can_send_commands:
            raise Forbidden(
                "your plan does not include Smart commands; ask an admin to raise your Smart bot limit"
            )

        row = self._bot_row(user.id, bot_id)
        if plans.normalize_kind(str(row["kind"])) != plans.KIND_SMART:
            raise Conflict("CONNECTION bots do not run commands; start a SMART bot instead")
        if self.bots is None or not self.bots.connected:
            raise UpstreamError("the bot server is not connected")
        if bot_id not in self.bots.snapshot:
            raise Conflict("the bot is not running on the bot server")

        data = _validate_command(payload)
        try:
            reply = await self.bots.request("bot.command", bot_id, data)
        except BotServerError as error:
            raise UpstreamError(str(error)) from error
        if not reply.get("ok"):
            raise ServiceError(str(reply.get("error") or "bot server rejected the command"))

    def _mark_stopped(self, bot_id: str, error: str | None) -> None:
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE bots SET stopped_at = ?, last_state = 'stopped', last_error = ? "
                "WHERE bot_id = ? AND stopped_at IS NULL",
                (now(), error, bot_id),
            )
        if self.bots is not None:
            self.bots.snapshot.pop(bot_id, None)
        self._owners.pop(bot_id, None)
        self._state_since.pop(bot_id, None)

    async def stop_user_bots(
        self, user_id: str, *, reason: str = "account disabled"
    ) -> int:
        """Stop every running bot of a user. Used when an admin disables them."""
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT bot_id FROM bots WHERE user_id = ? AND stopped_at IS NULL",
                (user_id,),
            ).fetchall()
        stopped = 0
        for row in rows:
            bot_id = row["bot_id"]
            error: str | None = None
            if self.bots is not None and self.bots.connected:
                try:
                    reply = await self.bots.request("bot.stop", bot_id, timeout=10)
                    failure = str(reply.get("error") or "")
                    if not reply.get("ok") and "unknown bot_id" not in failure:
                        error = failure or reason
                except BotServerError as failure:
                    error = str(failure)
            self._mark_stopped(bot_id, error or reason)
            self._publish(
                {
                    "type": "event.status",
                    "bot_id": bot_id,
                    "data": {"state": "stopped", "error": reason},
                    "user_id": user_id,
                }
            )
            stopped += 1
        return stopped

    # -- admin -------------------------------------------------------------

    def admin_overview(self) -> dict[str, Any]:
        timestamp = now()
        with self.db.connect() as connection:
            users_rows = connection.execute(
                "SELECT u.*, "
                "(SELECT COUNT(*) FROM accounts a WHERE a.user_id = u.id) AS account_count, "
                "(SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id AND b.stopped_at IS NULL) "
                "AS bot_count, "
                "(SELECT COUNT(*) FROM bots b WHERE b.user_id = u.id AND b.stopped_at IS NULL "
                "AND b.kind = 'SMART') AS smart_bot_count, "
                "EXISTS(SELECT 1 FROM user_tokens t WHERE t.user_id = u.id "
                "AND t.purpose = 'reset' AND t.used_at IS NULL AND t.expires_at > ?) "
                "AS reset_pending, "
                "EXISTS(SELECT 1 FROM user_tokens t WHERE t.user_id = u.id "
                "AND t.purpose = 'invite' AND t.used_at IS NULL AND t.expires_at > ?) "
                "AS invite_pending "
                "FROM users u ORDER BY u.created_at DESC",
                (timestamp, timestamp),
            ).fetchall()
            accounts_total = int(
                connection.execute("SELECT COUNT(*) AS count FROM accounts").fetchone()["count"]
            )
            running_rows = connection.execute(
                "SELECT b.*, u.email AS owner_email, u.display_name AS owner_name, "
                "a.mc_name FROM bots b JOIN users u ON u.id = b.user_id "
                "JOIN accounts a ON a.id = b.account_id WHERE b.stopped_at IS NULL "
                "ORDER BY b.created_at"
            ).fetchall()
            pending_logins = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM auth_flows WHERE status IN ('starting','pending')"
                ).fetchone()["count"]
            )

        live = self.bots.snapshot if self.bots is not None else {}
        running: list[dict] = []
        by_state: dict[str, int] = {}
        by_kind: dict[str, int] = {}
        known: set[str] = set()
        for row in running_rows:
            known.add(row["bot_id"])
            bot = _as_bot(row, live)
            bot["owner_email"] = row["owner_email"]
            bot["owner_name"] = row["owner_name"]
            bot["mc_name"] = row["mc_name"]
            running.append(bot)
            by_state[bot["state"]] = by_state.get(bot["state"], 0) + 1
            by_kind[bot["kind"]] = by_kind.get(bot["kind"], 0) + 1

        # Bots started by another manager still belong on the admin board.
        for bot_id, entry in live.items():
            if bot_id in known:
                continue
            kind = plans.normalize_kind(str(entry.get("kind") or "")) or str(entry.get("kind") or "?")
            capabilities = entry.get("capabilities")
            if not isinstance(capabilities, list):
                capabilities = plans.capabilities_for(kind)
            running.append(
                {
                    "bot_id": bot_id,
                    "account_id": "",
                    "kind": kind,
                    "mc_version": entry.get("mc_version") or self.server_mc_version(),
                    "capabilities": [str(item) for item in capabilities],
                    "host": entry.get("host", "?"),
                    "port": int(entry.get("port") or 0),
                    "state": entry.get("state", "unknown"),
                    "name": entry.get("name"),
                    "health": entry.get("health"),
                    "pos": entry.get("pos"),
                    "following": bool(entry.get("following", False)),
                    "low_health_disconnect": float(entry.get("low_health_disconnect") or 0),
                    "error": entry.get("error"),
                    "created_at": 0,
                    "owner_email": "—",
                    "owner_name": "external manager",
                    "mc_name": entry.get("name") or "—",
                }
            )
            by_state[entry.get("state", "unknown")] = by_state.get(entry.get("state", "unknown"), 0) + 1
            by_kind[kind] = by_kind.get(kind, 0) + 1

        user_list = []
        stats: dict[str, Any] = {
            "total": 0,
            "active": 0,
            "invited": 0,
            "disabled": 0,
            "reset_required": 0,
            "admins": 0,
            "new_24h": 0,
            "by_preset": {},
        }
        for row in users_rows:
            status = row["status"] or "active"
            preset = row["quota_preset"] or plans.DEFAULT_PRESET
            stats["total"] += 1
            if status in {"active", "invited", "disabled"}:
                stats[status] += 1
            if row["is_admin"] and status == "active":
                stats["admins"] += 1
            if row["reset_pending"] and status == "active":
                stats["reset_required"] += 1
            if timestamp - int(row["created_at"]) < 86400:
                stats["new_24h"] += 1
            stats["by_preset"][preset] = stats["by_preset"].get(preset, 0) + 1
            user_list.append(
                {
                    "id": row["id"],
                    "email": row["email"],
                    "display_name": row["display_name"] or row["email"] or row["id"],
                    "status": status,
                    "quota_preset": preset,
                    "max_accounts": int(row["max_accounts"] or 0),
                    "max_bots": int(row["max_bots"] or 0),
                    "max_smart_bots": int(row["max_smart_bots"] or 0),
                    "is_admin": bool(row["is_admin"]),
                    "has_password": bool(row["password_hash"]),
                    "created_at": int(row["created_at"]),
                    "last_login_at": int(row["last_login_at"]) if row["last_login_at"] else None,
                    "accounts": int(row["account_count"]),
                    "running_bots": int(row["bot_count"]),
                    "smart_bots": int(row["smart_bot_count"]),
                    "invite_pending": bool(row["invite_pending"]),
                    "reset_pending": bool(row["reset_pending"]),
                }
            )

        return {
            "generated_at": timestamp,
            "uptime_s": int(time.time() - self._started_at),
            "stats": {
                "users": stats,
                "accounts": accounts_total,
                "bots": {
                    "running": len(running),
                    "by_state": by_state,
                    "by_kind": by_kind,
                },
                "pending_logins": pending_logins,
            },
            "bot_server": {
                "connected": bool(self.bots and self.bots.connected),
                "bots": len(live),
                "mc_version": self.server_mc_version(),
                "features": sorted(getattr(self.bots, "features", set())) if self.bots else [],
                "capabilities": {
                    str(kind): [str(item) for item in caps]
                    for kind, caps in (getattr(self.bots, "capabilities", {}) or {}).items()
                    if isinstance(caps, list)
                } if self.bots else {},
            },
            "users": user_list,
            "bots": running,
            "presets": plans.preset_list(),
            "audit": audit.recent(self.db, 50),
        }

    # -- background recovery ----------------------------------------------

    async def _supervise(self) -> None:
        interval = max(10, self.config.supervisor_interval_s)
        while True:
            try:
                await asyncio.sleep(interval)
                await self._supervise_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("token supervisor iteration failed")

    async def _supervise_once(self) -> None:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bots WHERE stopped_at IS NULL"
            ).fetchall()
        if not rows:
            return

        accounts_with_bots = {row["account_id"] for row in rows}
        for account_id in accounts_with_bots:
            account = accounts.get_account(self.db, account_id)
            if account.token_source == accounts.BOTCRAFT_TOKEN_SOURCE:
                # Botcraft refreshes its own cache when a bot reconnects.
                continue
            if account.reauth_required:
                continue
            if account.mc_token_expires_at - now() > self.config.token_refresh_margin_s:
                continue
            try:
                await accounts.ensure_mc_token(
                    self.db, self.box, self.microsoft, account_id,
                    margin_s=self.config.token_refresh_margin_s,
                )
            except (ReauthRequired, ServiceError) as error:
                log.warning("could not refresh token for %s: %s", account_id, error)

        if self.bots is None or not self.bots.connected:
            return

        for row in rows:
            bot_id = row["bot_id"]
            live = self.bots.snapshot.get(bot_id)
            if not live or live.get("state") != "reconnecting":
                continue
            error = str(live.get("error") or "")
            if not any(hint in error.lower() for hint in AUTH_ERROR_HINTS):
                continue
            since = self._state_since.get(bot_id)
            if since is not None and time.monotonic() - since < 30:
                continue
            last = self._last_recovery.get(bot_id, 0.0)
            if time.monotonic() - last < 600:
                continue
            self._last_recovery[bot_id] = time.monotonic()
            log.warning("restarting bot %s after auth failure: %s", bot_id, error)
            await self._restart(dict(row))

    async def _restart(self, row: dict) -> None:
        bot_id = row["bot_id"]
        try:
            user = users.get_user(self.db, row["user_id"])
            if user.status != "active":
                raise ServiceError("the owner account is not active")
            account = accounts.get_account(self.db, row["account_id"])
            auth = await self._auth_payload(account, force=True)
            if self.bots is None or not self.bots.connected:
                return
            try:
                await self.bots.request("bot.stop", bot_id, timeout=60)
            except BotServerError:
                pass
            kind = plans.normalize_kind(str(row["kind"])) or str(row["kind"])
            reply = await self.bots.request(
                "bot.start",
                bot_id,
                {
                    "kind": kind,
                    "host": row["host"],
                    "port": row["port"],
                    "low_health_disconnect": float(row["low_health_disconnect"] or 0),
                    "auth": auth,
                },
            )
            if not reply.get("ok"):
                raise ServiceError(str(reply.get("error") or "restart rejected"))
            log.info("bot %s restarted with fresh credentials", bot_id)
        except (ServiceError, ReauthRequired, BotServerError) as error:
            log.warning("restart of bot %s failed: %s", bot_id, error)
            with self.db.connect() as connection:
                connection.execute(
                    "UPDATE bots SET last_error = ? WHERE bot_id = ?",
                    (f"automatic restart failed: {error}", bot_id),
                )

    async def _restore(self, row: dict) -> None:
        """Restore one bot after a BotServer reconnect, in line with the plan."""
        async with self._restore_lock:
            try:
                user = users.get_user(self.db, row["user_id"])
                if user.status != "active":
                    raise ServiceError("the owner account is not active")
                plan = plans.plan_for(user)
                kind = plans.normalize_kind(str(row["kind"])) or str(row["kind"])
                if kind not in plan.allowed_kinds:
                    raise ServiceError("the owner's plan does not include this client kind")
                with self.db.connect() as connection:
                    active = connection.execute(
                        "SELECT COUNT(*) AS count FROM bots WHERE user_id = ? "
                        "AND stopped_at IS NULL",
                        (row["user_id"],),
                    ).fetchone()
                    if int(active["count"]) >= plan.max_bots:
                        raise ServiceError("the owner's bot limit is already reached")
                    if kind == plans.KIND_SMART:
                        smart = connection.execute(
                            "SELECT COUNT(*) AS count FROM bots WHERE user_id = ? "
                            "AND kind = 'SMART' AND stopped_at IS NULL",
                            (row["user_id"],),
                        ).fetchone()
                        if int(smart["count"]) >= plan.max_smart_bots:
                            raise ServiceError("the owner's Smart bot limit is already reached")
                account = accounts.get_account(self.db, row["account_id"])
                auth = await self._auth_payload(account)
                if self.bots is None or not self.bots.connected:
                    return
                reply = await self.bots.request(
                    "bot.start",
                    row["bot_id"],
                    {
                        "kind": kind,
                        "host": row["host"],
                        "port": row["port"],
                        "low_health_disconnect": float(row["low_health_disconnect"] or 0),
                        "auth": auth,
                    },
                )
                if not reply.get("ok"):
                    raise ServiceError(str(reply.get("error") or "restore rejected"))
                with self.db.connect() as connection:
                    connection.execute(
                        "UPDATE bots SET stopped_at = NULL, last_state = 'starting', "
                        "last_error = NULL, mc_version = COALESCE(?, mc_version) WHERE bot_id = ?",
                        (self.server_mc_version(), row["bot_id"]),
                    )
                self._owners[row["bot_id"]] = row["user_id"]
                self._state_since[row["bot_id"]] = time.monotonic()
            except Exception as error:
                log.warning("auto-restore of %s failed: %s", row["bot_id"], error)
                with self.db.connect() as connection:
                    connection.execute(
                        "UPDATE bots SET last_error = ? WHERE bot_id = ?",
                        (f"auto-restore skipped: {error}", row["bot_id"]),
                    )
