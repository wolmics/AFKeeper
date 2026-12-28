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
from collections import deque
from typing import Any, Callable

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

# Recent chat lines kept in memory per Minecraft account.
CHAT_HISTORY = 300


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
        self._chat: dict[str, deque[dict]] = {}
        self._last_chat_id = 0
        self._state_since: dict[str, float] = {}
        self._last_state: dict[str, str] = {}
        self._last_recovery: dict[str, float] = {}
        self._supervisor: asyncio.Task | None = None
        self._started_at = time.time()
        self._start_lock = asyncio.Lock()
        self._restore_lock = asyncio.Lock()
        # Bots with a start request in flight; a sync may not list them yet.
        self._starting: set[str] = set()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT bot_id, user_id, kind, mc_version FROM bots WHERE stopped_at IS NULL"
            ).fetchall()
        self._owners = {row["bot_id"]: row["user_id"] for row in rows}
        adopt = getattr(self.bots, "adopt", None)
        if adopt is not None:
            for row in rows:
                adopt(row["bot_id"], row["mc_version"], row["kind"])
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
        elif message_type == "event.chat":
            data = self._remember_chat(bot_id, data)

        self._publish(
            {"type": message_type, "bot_id": bot_id, "data": data, "user_id": owner}
        )

    def _remember_chat(self, bot_id: str, data: dict) -> dict:
        """Keep a chat line for the account's panel and return it with an id."""
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT account_id FROM bots WHERE bot_id = ?", (bot_id,)
            ).fetchone()
        if row is None:
            return data
        # Time-based, so ids keep growing across restarts of this process.
        self._last_chat_id = max(self._last_chat_id + 1, time.time_ns() // 1000)
        line = {
            "id": self._last_chat_id,
            "at": now(),
            "account_id": row["account_id"],
            "sender": str(data.get("sender") or ""),
            "message": str(data.get("message") or ""),
            "system": bool(data.get("system")),
        }
        self._chat.setdefault(row["account_id"], deque(maxlen=CHAT_HISTORY)).append(line)
        return line

    def chat_history(self, account_id: str) -> list[dict]:
        return list(self._chat.get(account_id, ()))

    def forget_chat(self, account_id: str) -> None:
        self._chat.pop(account_id, None)

    def last_runs(self, user_id: str) -> dict[str, dict[str, Any]]:
        """The newest bot of each account: its settings and how it ended."""
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bots WHERE user_id = ? ORDER BY created_at, rowid",
                (user_id,),
            ).fetchall()
        return {
            row["account_id"]: {
                "kind": plans.normalize_kind(str(row["kind"])) or str(row["kind"]),
                "host": row["host"],
                "port": int(row["port"]),
                "mc_version": row["mc_version"] or None,
                "low_health_disconnect": float(row["low_health_disconnect"] or 0),
                "stopped_at": row["stopped_at"],
                "error": row["last_error"] or None,
            }
            for row in rows
        }

    def _active_rows(self, belongs: Callable[[Any], bool] | None) -> list[sqlite3.Row]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bots WHERE stopped_at IS NULL"
            ).fetchall()
        return [row for row in rows if belongs is None or belongs(row)]

    async def on_sync(
        self, snapshot: dict[str, dict], belongs: Callable[[Any], bool] | None = None
    ) -> None:
        """Reconcile the database after a (re)connect to BotServer.

        `belongs` limits this to the bots of one version worker, so the restart
        of one worker says nothing about bots on the others.
        """
        for row in self._active_rows(belongs):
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
            if row["bot_id"] in self._starting:
                continue  # its start request reports the outcome

            log.warning("bot %s is gone from the bot server", row["bot_id"])
            self._lose(row, "bot server no longer has this bot")
            if self.config.auto_restore_bots:
                asyncio.create_task(self._restore(dict(row)))

    def on_lost(self, belongs: Callable[[Any], bool], reason: str) -> None:
        """A worker is gone for good: stop its bots without restoring them."""
        for row in self._active_rows(belongs):
            if row["bot_id"] not in self._starting:
                self._lose(row, reason)

    def _lose(self, row: Any, reason: str) -> None:
        self._mark_stopped(row["bot_id"], reason)
        self._publish(
            {
                "type": "event.status",
                "bot_id": row["bot_id"],
                "data": {"state": "stopped", "error": reason},
                "user_id": row["user_id"],
            }
        )

    # -- read --------------------------------------------------------------

    def server_mc_version(self) -> str | None:
        if self.bots is None:
            return None
        version = str(getattr(self.bots, "mc_version", "") or "")
        return version or None

    def server_mc_versions(self) -> list[str]:
        versions = getattr(self.bots, "versions", None)
        if versions is not None:
            return list(versions)
        version = self.server_mc_version()
        return [version] if version else []

    def _pick_version(self, requested: str | None) -> str | None:
        """Resolve the version for a new bot, or explain why it cannot run."""
        requested = (requested or "").strip()
        if not requested:
            return self.server_mc_version()
        available = self.server_mc_versions()
        if requested not in available:
            raise ServiceError(
                f"Minecraft {requested} is not available on this server"
                + (f" (available: {', '.join(available)})" if available else "")
            )
        return requested

    async def _request_start(
        self,
        bot_id: str,
        *,
        kind: str,
        host: str,
        port: int,
        low_health_disconnect: float,
        auth: dict[str, str],
        mc_version: str | None,
    ) -> dict:
        assert self.bots is not None
        data: dict[str, Any] = {
            "kind": kind,
            "host": host,
            "port": port,
            "auth": auth,
            "low_health_disconnect": low_health_disconnect,
        }
        if mc_version and hasattr(self.bots, "prepare"):
            # Picks the worker; never sent to a BotServer.
            data["mc_version"] = mc_version
        self._starting.add(bot_id)
        try:
            return await self.bots.request("bot.start", bot_id, data)
        finally:
            self._starting.discard(bot_id)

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

    # -- writes ------------------------------------------------------------

    async def _auth_payload(self, account: accounts.Account, *, force: bool = False) -> dict[str, str]:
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
                    f"you can run at most {plan.max_bots} bots at the same time"
                )
            if kind == plans.KIND_SMART:
                smart = connection.execute(
                    "SELECT COUNT(*) AS count FROM bots WHERE user_id = ? AND kind = 'SMART' "
                    "AND stopped_at IS NULL",
                    (user.id,),
                ).fetchone()
                if int(smart["count"]) >= plan.max_smart_bots:
                    raise Conflict(
                        f"you can run at most {plan.max_smart_bots} Smart bots at the same time"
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
        mc_version: str | None = None,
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
                "your user has no Smart bots; ask an admin to raise your Smart bot limit"
            )
        if low_health_disconnect < 0 or low_health_disconnect > 20:
            raise ServiceError("low_health_disconnect must be between 0 (off) and 20")

        version = self._pick_version(mc_version)

        account = accounts.get_account(self.db, account_id, user.id)
        if account.reauth_required:
            raise ReauthRequired(f"{account.mc_name} has to sign in again")
        self._check_start_quota(user, plan, kind, account_id)

        # Resolve credentials before touching BotServer; a reauth failure must
        # not leave a half-created bot behind.
        auth = await self._auth_payload(account)

        bot_id = "bot_" + secrets.token_hex(8)
        if hasattr(self.bots, "prepare"):
            # Starting a worker can take a while; do it before taking the lock
            # so it does not hold up starts on other versions.
            try:
                await self.bots.prepare(bot_id, version or "", kind)
            except BotServerError as error:
                raise UpstreamError(str(error)) from error

        async with self._start_lock:
            # Re-check under the lock so two simultaneous starts cannot pass
            # the total or Smart limit together.
            try:
                self._check_start_quota(user, plan, kind, account_id)
            except ServiceError:
                self._forget(bot_id)
                raise
            with self.db.connect() as connection:
                connection.execute(
                    "INSERT INTO bots(bot_id, user_id, account_id, kind, mc_version, host, port, "
                    "low_health_disconnect, created_at, last_state) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        bot_id, user.id, account_id, kind, version, host, port,
                        low_health_disconnect, now(), "starting",
                    ),
                )
            self._owners[bot_id] = user.id
            self._state_since[bot_id] = time.monotonic()

            try:
                reply = await self._request_start(
                    bot_id,
                    kind=kind,
                    host=host,
                    port=port,
                    low_health_disconnect=low_health_disconnect,
                    auth=auth,
                    mc_version=version,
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
                "your user cannot send Smart commands; ask an admin to raise your Smart bot limit"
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
        self._forget(bot_id)
        self._owners.pop(bot_id, None)
        self._state_since.pop(bot_id, None)

    def _forget(self, bot_id: str) -> None:
        forget = getattr(self.bots, "forget", None)
        if forget is not None:
            forget(bot_id)
        elif self.bots is not None:
            self.bots.snapshot.pop(bot_id, None)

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
                    "SELECT COUNT(*) AS count FROM ms_flows WHERE status = 'pending'"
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
                "mc_versions": self.server_mc_versions(),
                "workers": self.bots.describe() if hasattr(self.bots, "describe") else [],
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
        stopped = False
        try:
            user = users.get_user(self.db, row["user_id"])
            if user.status != "active":
                raise ServiceError("the owner account is not active")
            account = accounts.get_account(self.db, row["account_id"])
            auth = await self._auth_payload(account, force=True)
            if self.bots is None or not self.bots.connected:
                return
            try:
                reply = await self.bots.request("bot.stop", bot_id, timeout=60)
                stopped = bool(reply.get("ok")) or "unknown bot_id" in str(reply.get("error"))
            except BotServerError:
                pass
            kind = plans.normalize_kind(str(row["kind"])) or str(row["kind"])
            reply = await self._request_start(
                bot_id,
                kind=kind,
                host=row["host"],
                port=row["port"],
                low_health_disconnect=float(row["low_health_disconnect"] or 0),
                auth=auth,
                mc_version=row["mc_version"],
            )
            if not reply.get("ok"):
                raise ServiceError(str(reply.get("error") or "restart rejected"))
            log.info("bot %s restarted with fresh credentials", bot_id)
        except (ServiceError, ReauthRequired, BotServerError) as error:
            log.warning("restart of bot %s failed: %s", bot_id, error)
            if stopped:
                # Nothing runs any more; do not leave the bot looking active.
                self._lose(row, f"automatic restart failed: {error}")
                return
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
                reply = await self._request_start(
                    row["bot_id"],
                    kind=kind,
                    host=row["host"],
                    port=row["port"],
                    low_health_disconnect=float(row["low_health_disconnect"] or 0),
                    auth=auth,
                    mc_version=row["mc_version"],
                )
                if not reply.get("ok"):
                    raise ServiceError(str(reply.get("error") or "restore rejected"))
                with self.db.connect() as connection:
                    connection.execute(
                        "UPDATE bots SET stopped_at = NULL, last_state = 'starting', "
                        "last_error = NULL, mc_version = COALESCE(?, mc_version) WHERE bot_id = ?",
                        (
                            # Workers restore the exact version; a single
                            # BotServer only has the one it was built for.
                            None if hasattr(self.bots, "prepare") else self.server_mc_version(),
                            row["bot_id"],
                        ),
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
