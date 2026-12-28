# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Authenticated WebSocket client for BotServer.

BotServer is the only component that holds Minecraft game state. This client
speaks protocol version 4, correlates request/reply pairs by id, keeps a
last-known snapshot of every bot and forwards events to the service.

Transport rules are enforced here, not left to configuration comments: a
plaintext ws:// URL is only accepted for loopback, and wss:// always verifies
the server certificate against BOTSERVER_CA_FILE (or the system store).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import ssl
import uuid
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse

import websockets
from websockets.exceptions import ConnectionClosed

from .config import Config, is_loopback

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 4


class BotServerError(RuntimeError):
    pass


class BotServerClient:
    def __init__(
        self,
        config: Config,
        on_event: Callable[[dict], Awaitable[None]] | None = None,
        on_sync: Callable[[dict[str, dict]], Awaitable[None]] | None = None,
        *,
        url: str | None = None,
        token: str | None = None,
        server_hostname: str | None = None,
        expected_version: str | None = None,
        max_retry_s: float = 30.0,
    ) -> None:
        self._config = config
        self._url = url or config.botserver_url
        self._token = token or config.botserver_token
        self._server_hostname = server_hostname
        self._expected_version = expected_version
        self._max_retry_s = max_retry_s
        self._on_event = on_event
        self._on_sync = on_sync

        parsed = urlparse(self._url)
        if parsed.scheme == "ws" and not is_loopback(self._url) \
                and not config.botserver_allow_insecure_remote:
            raise BotServerError(
                "refusing plaintext ws:// to a non-loopback bot server; use wss://"
            )

        self._ssl: ssl.SSLContext | bool | None = None
        self._use_tls = parsed.scheme == "wss"

        self._ws: websockets.ClientConnection | None = None
        self._pending: dict[str, asyncio.Future[dict]] = {}
        self._send_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._closing = False
        self.snapshot: dict[str, dict] = {}
        self.features: set[str] = set()
        self.mc_version: str = ""
        self.capabilities: dict[str, list[str]] = {}
        self.connected = False
        self.last_error = ""

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._closing = False
        self._task = asyncio.create_task(self._run(), name="botserver-client")

    async def stop(self) -> None:
        self._closing = True
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._fail_pending("bot server client stopped")
        self.connected = False
        self._ready.clear()

    async def wait_ready(self, timeout: float = 5.0) -> None:
        if self.connected:
            return
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError as error:
            raise BotServerError("bot server is not connected") from error

    # -- protocol ----------------------------------------------------------

    async def request(
        self,
        message_type: str,
        bot_id: str | None,
        data: dict | None = None,
        timeout: float | None = None,
        login_id: str | None = None,
    ) -> dict:
        await self.wait_ready()
        ws = self._ws
        if ws is None:
            raise BotServerError("bot server is not connected")

        request_id = uuid.uuid4().hex
        message: dict = {"id": request_id, "type": message_type}
        if bot_id is not None:
            message["bot_id"] = bot_id
        if login_id is not None:
            message["login_id"] = login_id
        if data is not None:
            message["data"] = data

        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            async with self._send_lock:
                await ws.send(json.dumps(message))
            wait_for = timeout if timeout is not None else self._config.botserver_request_timeout_s
            return await asyncio.wait_for(future, timeout=wait_for)
        except asyncio.TimeoutError as error:
            raise BotServerError(f"bot server did not answer {message_type} in time") from error
        finally:
            self._pending.pop(request_id, None)

    # -- internals ---------------------------------------------------------

    def _build_ssl(self) -> ssl.SSLContext:
        """Build the TLS context at connect time.

        Doing this on each attempt lets the backend start before the BotServer
        container has written its certificate, and picks up a renewed CA file
        without a restart.
        """
        cafile = self._config.botserver_ca_file
        if cafile and not Path(cafile).is_file():
            raise BotServerError(
                f"BOTSERVER_CA_FILE {cafile} does not exist yet; waiting for BotServer"
            )
        # cafile also selects the trust store: only the BotServer CA is
        # trusted, not every public CA.
        context = ssl.create_default_context(cafile=cafile)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if self._config.botserver_client_cert and self._config.botserver_client_key:
            context.load_cert_chain(
                self._config.botserver_client_cert, self._config.botserver_client_key
            )
        return context

    async def _run(self) -> None:
        delay = 1.0
        # Only valid with TLS; websockets rejects it for ws://.
        tls_options = (
            {"server_hostname": self._server_hostname}
            if self._use_tls and self._server_hostname else {}
        )
        while not self._closing:
            try:
                if self._use_tls:
                    self._ssl = self._build_ssl()
                async with websockets.connect(
                    self._url,
                    additional_headers={"X-Auth-Token": self._token},
                    ssl=self._ssl,
                    max_size=4 * 1024 * 1024,
                    open_timeout=10,
                    ping_interval=20,
                    ping_timeout=20,
                    **tls_options,
                ) as ws:
                    self._ws = ws
                    first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    self._validate_sync(first)

                    self.connected = True
                    self.last_error = ""
                    delay = 1.0
                    self._apply_sync(first)
                    self._ready.set()
                    log.info("connected to bot server %s (%d bots)", self._url, len(self.snapshot))
                    if self._on_sync is not None:
                        await self._on_sync(dict(self.snapshot))

                    async for raw in ws:
                        await self._handle(raw)

            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionClosed, BotServerError, ValueError, TimeoutError) as error:
                self.last_error = str(error)
                if not self._closing:
                    log.warning("bot server connection problem: %s", error)
            except Exception:
                log.exception("unexpected bot server client error")
            finally:
                self.connected = False
                self._ready.clear()
                self._ws = None
                self.features = set()
                self.mc_version = ""
                self.capabilities = {}
                self._fail_pending("bot server connection lost")
                self.snapshot = {}

            if self._closing:
                break
            await asyncio.sleep(delay + random.uniform(0, delay / 4))
            delay = min(delay * 2, self._max_retry_s)

    def _validate_sync(self, message: object) -> None:
        if not isinstance(message, dict) or message.get("type") != "sync":
            raise BotServerError("bot server did not send a sync message")
        version = message.get("protocol_version")
        if version != PROTOCOL_VERSION:
            raise BotServerError(
                f"bot server speaks protocol {version!r}, but this backend needs "
                f"protocol {PROTOCOL_VERSION}; update BotServer and WebBackend together"
            )
        mc_version = str(message.get("mc_version") or "")
        if self._expected_version and mc_version != self._expected_version:
            raise BotServerError(
                f"the worker for Minecraft {self._expected_version} was built for "
                f"{mc_version or 'an unknown version'}"
            )

    def _apply_sync(self, message: dict) -> None:
        self.features = set(message.get("features", []))
        self.mc_version = str(message.get("mc_version") or "")
        raw_capabilities = message.get("capabilities")
        if isinstance(raw_capabilities, dict):
            self.capabilities = {
                str(kind): [str(item) for item in caps if isinstance(item, str)]
                for kind, caps in raw_capabilities.items()
                if isinstance(caps, list)
            }
        else:
            self.capabilities = {}
        self.snapshot = {
            bot["bot_id"]: bot
            for bot in message.get("bots", [])
            if isinstance(bot, dict) and "bot_id" in bot
        }

    async def _handle(self, raw: str | bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            log.warning("ignoring non-JSON frame from bot server")
            return
        if not isinstance(message, dict):
            return

        reply_to = message.get("reply_to")
        if reply_to:
            future = self._pending.get(reply_to)
            if future is not None and not future.done():
                future.set_result(message)
            return

        message_type = message.get("type", "")
        bot_id = message.get("bot_id")
        if message_type == "sync":
            self._validate_sync(message)
            self._apply_sync(message)
            if self._on_sync is not None:
                await self._on_sync(dict(self.snapshot))
            return

        if not isinstance(bot_id, str):
            return

        data = message.get("data") or {}
        if message_type == "event.status":
            entry = dict(self.snapshot.get(bot_id, {"bot_id": bot_id}))
            entry.update(data)
            entry["bot_id"] = bot_id
            self.snapshot[bot_id] = entry

        if self._on_event is not None:
            try:
                await self._on_event(message)
            except Exception:
                log.exception("bot event handler failed")

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(BotServerError(reason))
        self._pending.clear()
