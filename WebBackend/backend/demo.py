# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Simulated BotServer for DEMO_MODE.

Same surface as `BotServerClient` (connected, snapshot, start/stop/request), but
no socket, no Minecraft account and no game server. Bots immediately report as
connected, drift their position every few seconds and accept every supported
command. Smart bots run commands; Connection bots refuse them, like the real
BotServer. This exists so the website can be exercised without a real
Minecraft account or server; it is refused on non-loopback hosts and in
production by the config guard.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from . import plans

log = logging.getLogger(__name__)

DEMO_MC_VERSION = "26.2"


class DemoBotServer:
    def __init__(
        self,
        on_event: Callable[[dict], Awaitable[None]] | None = None,
        on_sync: Callable[[dict[str, dict]], Awaitable[None]] | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_sync = on_sync
        self.connected = True
        self.features = {"low-health-disconnect"}
        self.mc_version = DEMO_MC_VERSION
        self.capabilities = {
            kind: plans.capabilities_for(kind) for kind in plans.KINDS
        }
        self.snapshot: dict[str, dict] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    async def start(self) -> None:
        self.connected = True
        log.info("demo bot server started: bots are simulated")
        if self._on_sync is not None:
            await self._on_sync(dict(self.snapshot))

    async def stop(self) -> None:
        self.connected = False
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self.snapshot.clear()

    async def request(
        self,
        message_type: str,
        bot_id: str | None,
        data: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        data = data or {}

        if message_type == "bot.start":
            kind = plans.normalize_kind(str(data.get("kind") or ""))
            if kind is None:
                return {
                    "ok": False,
                    "error": "kind must be CONNECTION or SMART",
                }
            if bot_id in self.snapshot:
                return {"ok": False, "error": "bot already exists"}

            name = "Demo" + bot_id.removeprefix("bot_")[:4]
            self.snapshot[bot_id] = {
                "bot_id": bot_id,
                "kind": kind,
                "mc_version": self.mc_version,
                "capabilities": plans.capabilities_for(kind),
                "host": data.get("host"),
                "port": data.get("port"),
                "state": "connected",
                "name": name,
                "health": 20.0,
                "pos": [0.5, 64.0, 0.5],
                "following": False,
                "low_health_disconnect": data.get("low_health_disconnect", 0),
                "error": None,
            }
            await self._emit(
                bot_id,
                {
                    "state": "connected",
                    "name": name,
                    "health": 20.0,
                    "pos": [0.5, 64.0, 0.5],
                    "following": False,
                },
            )
            self._tasks[bot_id] = asyncio.create_task(
                self._tick(bot_id), name=f"demo-bot-{bot_id}"
            )
            return {"ok": True}

        if message_type == "bot.stop":
            if bot_id not in self.snapshot:
                return {"ok": False, "error": f"unknown bot_id {bot_id}"}
            self.snapshot.pop(bot_id, None)
            task = self._tasks.pop(bot_id, None)
            if task is not None:
                task.cancel()
            await self._emit(bot_id, {"state": "stopped"})
            return {"ok": True}

        if message_type == "bot.command":
            entry = self.snapshot.get(bot_id)
            if entry is None:
                return {"ok": False, "error": f"unknown bot_id {bot_id}"}
            if entry.get("kind") != plans.KIND_SMART:
                return {"ok": False, "error": "CONNECTION bots do not run commands"}
            if entry.get("state") != "connected":
                return {"ok": False, "error": "the bot is not connected"}

            action = data.get("action")
            if action == "follow":
                entry["following"] = True
            elif action == "unfollow":
                entry["following"] = False
            elif action == "cancel":
                entry["following"] = False
            elif action == "goto":
                entry["pos"] = [float(data["x"]), float(data["y"]), float(data["z"])]
            elif action == "say":
                await self._emit(
                    bot_id,
                    {"sender": entry["name"], "message": str(data.get("message", ""))},
                    message_type="event.chat",
                )
            else:
                return {"ok": False, "error": f"unknown action {action}"}

            await self._status(bot_id)
            return {"ok": True}

        return {"ok": False, "error": f"unsupported message type {message_type}"}

    async def _tick(self, bot_id: str) -> None:
        while True:
            await asyncio.sleep(5)
            entry = self.snapshot.get(bot_id)
            if entry is None:
                return
            entry["pos"][0] = round((float(entry["pos"][0]) + 0.25) % 128, 2)
            entry["health"] = round(min(20.0, float(entry["health"]) + 0.5), 1)
            await self._status(bot_id)

    async def _status(self, bot_id: str) -> None:
        entry = self.snapshot.get(bot_id)
        if entry is None:
            return
        await self._emit(
            bot_id,
            {
                "state": entry["state"],
                "name": entry["name"],
                "health": entry["health"],
                "pos": list(entry["pos"]),
                "following": entry["following"],
            },
        )

    async def _emit(
        self, bot_id: str, data: dict, message_type: str = "event.status"
    ) -> None:
        if self._on_event is not None:
            await self._on_event({"type": message_type, "bot_id": bot_id, "data": data})
