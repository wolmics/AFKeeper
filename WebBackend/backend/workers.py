# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Version workers: one BotServer per Minecraft version, started on demand.

Botcraft picks the Minecraft version when it is compiled, so one BotServer can
only speak one version. `WorkerPool` has the same surface as `BotServerClient`
(connected, snapshot, start/stop/request) but owns many workers. It

* routes each bot to a worker built for that bot's exact version,
* starts the worker when the first bot needs it and stops it when idle,
* restarts a crashed worker without touching the other ones, and gives up on
  a worker that keeps crashing so one bad bot cannot loop forever.

A launcher does the actual starting: `ProcessLauncher` runs local executables,
`AgentLauncher` asks the separate worker agent to run containers. Workers get
a token of their own and short-lived Minecraft tokens, never anything else.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import socket
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

import httpx

from . import plans
from .botserver import BotServerClient, BotServerError
from .config import MC_VERSION_RE, Config
from .versions import sort_key

log = logging.getLogger(__name__)

MONITOR_INTERVAL_S = 5.0
VERSIONS_INTERVAL_S = 60.0
# More unexpected exits than this inside the window stops the restarts.
MAX_CRASHES = 2
CRASH_WINDOW_S = 600.0

# Tells whether a `bots` row (mapping) belongs to the worker being reported.
Belongs = Callable[[Any], bool]


class LauncherUnavailable(BotServerError):
    """The launcher itself cannot be asked; says nothing about a worker."""


@dataclass(frozen=True)
class WorkerSpec:
    key: str
    version: str
    token: str


@dataclass(frozen=True)
class Endpoint:
    url: str
    # Name to check in the TLS certificate when it is not the URL's host.
    server_hostname: str | None = None


class Launcher(Protocol):
    """`launch` returns the running worker when there already is one."""

    async def versions(self) -> list[str]: ...
    async def running(self) -> list[str]: ...
    async def launch(self, spec: WorkerSpec) -> Endpoint: ...
    async def alive(self, key: str) -> bool: ...
    async def stop(self, key: str) -> None: ...
    async def close(self) -> None: ...


# -- local processes -------------------------------------------------------


class ProcessLauncher:
    """Runs `<root>/<version>/bin/BotServer` on a private loopback port."""

    # The backend's environment holds the encryption key and other secrets, so
    # workers only get what a program needs to start.
    ENV_KEYS = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG")

    def __init__(self, root: str) -> None:
        self._root = Path(root).resolve()
        self._processes: dict[str, subprocess.Popen] = {}

    def _executable(self, version: str) -> Path | None:
        name = "BotServer.exe" if os.name == "nt" else "BotServer"
        path = self._root / version / "bin" / name
        return path if path.is_file() else None

    async def versions(self) -> list[str]:
        if not self._root.is_dir():
            return []
        return [
            entry.name
            for entry in self._root.iterdir()
            if MC_VERSION_RE.fullmatch(entry.name) and self._executable(entry.name)
        ]

    async def running(self) -> list[str]:
        return [key for key in self._processes if await self.alive(key)]

    async def launch(self, spec: WorkerSpec) -> Endpoint:
        executable = self._executable(spec.version)
        if executable is None:
            raise BotServerError(f"no worker is installed for Minecraft {spec.version}")
        await self.stop(spec.key)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {key: os.environ[key] for key in self.ENV_KEYS if key in os.environ}
        env["LD_LIBRARY_PATH"] = str(executable.parent)
        env["BOTSERVER_TOKEN"] = spec.token
        try:
            self._processes[spec.key] = subprocess.Popen(
                [str(executable), "--bind", "127.0.0.1", "--port", str(port),
                 "--exit-with-stdin"],
                # Botcraft reads ./Assets/<version>.
                cwd=self._root / spec.version,
                env=env,
                # Closing this pipe stops the worker, also when we crash.
                stdin=subprocess.PIPE,
            )
        except OSError as error:
            raise BotServerError(f"could not start the worker: {error}") from error
        return Endpoint(f"ws://127.0.0.1:{port}")

    async def alive(self, key: str) -> bool:
        process = self._processes.get(key)
        return process is not None and process.poll() is None

    async def stop(self, key: str) -> None:
        process = self._processes.pop(key, None)
        if process is not None:
            await asyncio.to_thread(self._terminate, process)

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    async def close(self) -> None:
        await asyncio.gather(*(self.stop(key) for key in list(self._processes)))


# -- containers ------------------------------------------------------------


class AgentLauncher:
    """Talks to `backend.worker_agent` over a unix socket.

    The agent is the only part with access to Docker. This public-facing
    process can only ask it for a worker of an allowed version.
    """

    def __init__(self, socket_path: str, http: httpx.AsyncClient | None = None) -> None:
        self._http = http or httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket_path),
            base_url="http://worker-agent",
            timeout=60.0,
        )

    async def _call(self, method: str, path: str, json: dict | None = None) -> Any:
        try:
            response = await self._http.request(method, path, json=json)
        except httpx.HTTPError as error:
            raise LauncherUnavailable(f"the worker agent is not reachable: {error}") from error
        if response.status_code >= 400:
            try:
                message = str(response.json().get("detail"))
            except (ValueError, AttributeError):
                message = f"HTTP {response.status_code}"
            failure = LauncherUnavailable if response.status_code == 503 else BotServerError
            raise failure(f"worker agent: {message}")
        return response.json()

    async def versions(self) -> list[str]:
        return list(await self._call("GET", "/versions"))

    async def running(self) -> list[str]:
        return list(await self._call("GET", "/workers"))

    async def launch(self, spec: WorkerSpec) -> Endpoint:
        reply = await self._call(
            "PUT", f"/workers/{spec.key}", {"version": spec.version, "token": spec.token}
        )
        return Endpoint(reply["url"], reply.get("server_hostname"))

    async def alive(self, key: str) -> bool:
        return key in await self.running()

    async def stop(self, key: str) -> None:
        await self._call("DELETE", f"/workers/{key}")

    async def close(self) -> None:
        # Containers keep running: the next backend start finds them again.
        await self._http.aclose()


# -- pool ------------------------------------------------------------------


@dataclass
class _Worker:
    key: str
    version: str
    client: BotServerClient | None = None
    # Counts against WORKER_MAX, also while the start is still under way.
    active: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idle_since: float | None = None
    crashes: deque[float] = field(default_factory=deque)
    check: asyncio.Task | None = None


class WorkerPool:
    def __init__(
        self,
        config: Config,
        launcher: Launcher,
        *,
        on_event: Callable[[dict], Awaitable[None]] | None = None,
        on_sync: Callable[[dict[str, dict], Belongs], Awaitable[None]] | None = None,
        on_lost: Callable[[Belongs, str], None] | None = None,
    ) -> None:
        self._config = config
        self._launcher = launcher
        self._on_event = on_event
        self._on_sync = on_sync
        self._on_lost = on_lost
        self._workers: dict[str, _Worker] = {}
        self._assigned: dict[str, tuple[str, str]] = {}  # bot_id -> (key, version)
        self._monitor: asyncio.Task | None = None
        self._versions_checked = float("-inf")
        # True once at least one worker version can be started.
        self.connected = False
        self.versions: list[str] = []
        self.features = {"low-health-disconnect"}
        self.capabilities = {kind: plans.capabilities_for(kind) for kind in plans.KINDS}

    # -- BotServerClient surface -------------------------------------------

    @property
    def mc_version(self) -> str:
        """Version for bots that do not name one."""
        if self._config.default_mc_version:
            return self._config.default_mc_version
        return self.versions[-1] if self.versions else ""

    @property
    def snapshot(self) -> dict[str, dict]:
        merged: dict[str, dict] = {}
        for worker in self._workers.values():
            if worker.client is not None:
                merged.update(worker.client.snapshot)
        return merged

    async def start(self) -> None:
        await self._refresh_versions()
        self._monitor = asyncio.create_task(self._run(), name="worker-monitor")

    async def stop(self) -> None:
        self.connected = False
        tasks = [worker.check for worker in self._workers.values() if worker.check]
        if self._monitor is not None:
            tasks.append(self._monitor)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for worker in self._workers.values():
            await self._drop_client(worker)
        self._workers.clear()
        await self._launcher.close()

    async def request(
        self,
        message_type: str,
        bot_id: str | None,
        data: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        bot_id = bot_id or ""
        if message_type == "bot.start":
            data = dict(data or {})
            version = str(data.pop("mc_version", "") or self.mc_version)
            worker = await self.prepare(bot_id, version, str(data.get("kind") or ""))
            try:
                reply = await self._client(worker).request(message_type, bot_id, data, timeout)
            except BotServerError:
                self.forget(bot_id)
                raise
            if not reply.get("ok"):
                self.forget(bot_id)
            return reply

        key = self._assigned.get(bot_id, ("", ""))[0]
        if not key or not await self._launcher.alive(key):
            # The process is gone and its bots with it.
            return {"ok": False, "error": f"unknown bot_id '{bot_id}'"}
        worker = self._workers.get(key)
        if worker is None or worker.client is None:
            raise BotServerError("the bot's worker is still being connected; try again shortly")
        reply = await worker.client.request(message_type, bot_id, data, timeout)
        if message_type == "bot.stop" and reply.get("ok"):
            self.forget(bot_id)
        return reply

    # -- scheduling --------------------------------------------------------

    def _key(self, version: str, kind: str, bot_id: str) -> str:
        if self._config.worker_isolate_smart and plans.normalize_kind(kind) == plans.KIND_SMART:
            return f"{version}-{bot_id}"
        return version

    def _token(self, key: str) -> str:
        """Per-worker token. Derived, so it survives a backend restart."""
        secret = self._config.botserver_token.encode()
        return hmac.new(secret, b"worker:" + key.encode(), hashlib.sha256).hexdigest()

    def adopt(self, bot_id: str, version: str | None, kind: str) -> None:
        """Register a bot from the database before `start`."""
        version = version or self._config.default_mc_version
        if version:
            self._assigned[bot_id] = (self._key(version, kind, bot_id), version)

    def forget(self, bot_id: str) -> None:
        assigned = self._assigned.pop(bot_id, None)
        worker = self._workers.get(assigned[0]) if assigned else None
        if worker is not None and worker.client is not None:
            worker.client.snapshot.pop(bot_id, None)

    async def prepare(self, bot_id: str, version: str, kind: str) -> _Worker:
        """Assign a bot and wait until the worker for it is ready."""
        if not version:
            raise BotServerError("no Minecraft version is installed on this server")
        if version not in self.versions:
            raise BotServerError(f"Minecraft {version} is not available on this server")
        key = self._key(version, kind, bot_id)
        # Assign first: a worker with bots is never retired as idle.
        self._assigned[bot_id] = (key, version)
        worker = self._workers.setdefault(key, _Worker(key, version))
        try:
            await self._ensure(worker)
        except BaseException:
            self.forget(bot_id)
            raise
        self._assigned[bot_id] = (key, version)
        return worker

    def _bots_of(self, worker: _Worker) -> list[str]:
        return [bot for bot, (key, _) in self._assigned.items() if key == worker.key]

    @staticmethod
    def _client(worker: _Worker) -> BotServerClient:
        if worker.client is None:
            raise BotServerError(f"the Minecraft {worker.version} worker is not running")
        return worker.client

    async def _drop_client(self, worker: _Worker) -> None:
        client, worker.client = worker.client, None
        worker.active = False
        if client is not None:
            await client.stop()

    async def _ensure(self, worker: _Worker) -> None:
        async with worker.lock:
            if worker.client is not None and not await self._launcher.alive(worker.key):
                await self._crashed(worker)
            if worker.client is None:
                await self._launch(worker)
            client = self._client(worker)
            try:
                await client.wait_ready(self._config.worker_start_timeout_s)
            except BotServerError as error:
                raise BotServerError(
                    f"the Minecraft {worker.version} worker did not become ready"
                    + (f": {client.last_error}" if client.last_error else "")
                ) from error

    async def _launch(self, worker: _Worker) -> None:
        await self._take_slot(worker)
        log.info("starting worker %s (Minecraft %s)", worker.key, worker.version)
        token = self._token(worker.key)
        try:
            endpoint = await self._launcher.launch(WorkerSpec(worker.key, worker.version, token))
        except BaseException:
            worker.active = False
            raise

        def belongs(row: Any) -> bool:
            return self._assigned.get(row["bot_id"], ("", ""))[0] == worker.key

        async def on_sync(snapshot: dict[str, dict]) -> None:
            if self._on_sync is not None:
                await self._on_sync(snapshot, belongs)

        worker.idle_since = None
        worker.client = BotServerClient(
            self._config,
            on_event=self._on_event,
            on_sync=on_sync,
            url=endpoint.url,
            token=token,
            server_hostname=endpoint.server_hostname,
            expected_version=worker.version,
            max_retry_s=2.0,
        )
        await worker.client.start()

    async def _take_slot(self, worker: _Worker) -> None:
        def active() -> list[_Worker]:
            return [other for other in self._workers.values() if other.active]

        if len(active()) >= self._config.worker_max:
            for other in active():
                if other.client is not None and not self._bots_of(other):
                    await self._retire(other)
                    break
        if len(active()) >= self._config.worker_max:
            raise BotServerError("all worker slots are in use; try again later")
        worker.active = True

    async def _crashed(self, worker: _Worker) -> None:
        """Account for an unexpected exit. Raises when the worker is given up."""
        await self._drop_client(worker)
        self._count_failure(worker, "stopped unexpectedly")

    def _count_failure(self, worker: _Worker, what: str) -> None:
        moment = time.monotonic()
        worker.crashes.append(moment)
        while moment - worker.crashes[0] > CRASH_WINDOW_S:
            worker.crashes.popleft()
        reason = f"the Minecraft {worker.version} worker {what}"
        log.warning("%s (worker %s, %d recent)", reason, worker.key, len(worker.crashes))
        if len(worker.crashes) <= MAX_CRASHES:
            return
        reason += f" {len(worker.crashes)} times; its bots were not restarted"
        self._give_up(worker, reason)
        raise BotServerError(reason)

    def _give_up(self, worker: _Worker, reason: str) -> None:
        if self._on_lost is not None:
            self._on_lost(
                lambda row: self._assigned.get(row["bot_id"], ("", ""))[0] == worker.key, reason
            )
        for bot_id in self._bots_of(worker):
            self.forget(bot_id)

    # -- monitoring --------------------------------------------------------

    async def _refresh_versions(self) -> None:
        if self.versions and time.monotonic() - self._versions_checked < VERSIONS_INTERVAL_S:
            return
        self._versions_checked = time.monotonic()
        try:
            found = await self._launcher.versions()
        except BotServerError as error:
            log.warning("cannot list worker versions: %s", error)
            return
        allowed = self._config.worker_versions
        self.versions = sorted(
            {version for version in found if not allowed or version in allowed},
            key=sort_key,
        )
        self.connected = bool(self.versions)

    async def _run(self) -> None:
        cleaned = False
        while True:
            try:
                await self._refresh_versions()
                if not cleaned:
                    await self._stop_leftovers()
                    cleaned = True
                self._check_all()
            except asyncio.CancelledError:
                raise
            except BotServerError as error:
                log.warning("worker monitor: %s", error)
            except Exception:
                log.exception("worker monitor failed")
            await asyncio.sleep(MONITOR_INTERVAL_S)

    async def _stop_leftovers(self) -> None:
        """Stop workers from an earlier run that no known bot needs."""
        wanted = {key for key, _ in self._assigned.values()} | set(self._workers)
        for key in await self._launcher.running():
            if key not in wanted:
                await self._launcher.stop(key)

    def _check_all(self) -> None:
        for key, version in set(self._assigned.values()):
            self._workers.setdefault(key, _Worker(key, version))
        for worker in list(self._workers.values()):
            if worker.check is None or worker.check.done():
                worker.check = asyncio.create_task(self._check(worker))

    async def _check(self, worker: _Worker) -> None:
        try:
            if self._bots_of(worker):
                worker.idle_since = None
                if worker.client is None or not await self._launcher.alive(worker.key):
                    await self._revive(worker)
                elif worker.client.connected:
                    await self._stop_strays(worker, worker.client)
                return
            if worker.idle_since is None:
                worker.idle_since = time.monotonic()
            if time.monotonic() - worker.idle_since >= self._config.worker_idle_s:
                await self._retire(worker)
        except BotServerError as error:
            log.warning("worker %s: %s", worker.key, error)
        except Exception:
            log.exception("check of worker %s failed", worker.key)

    async def _revive(self, worker: _Worker) -> None:
        async with worker.lock:
            if worker.client is not None:
                if await self._launcher.alive(worker.key):
                    return
                await self._crashed(worker)
            if not self._bots_of(worker):
                return
            if not self._config.auto_restore_bots and not await self._launcher.alive(worker.key):
                # Its bots are gone and nothing would start them again, so
                # there is no reason to run an empty worker.
                self._give_up(worker, f"the Minecraft {worker.version} worker stopped")
                return
            try:
                await self._launch(worker)
            except LauncherUnavailable:
                raise
            except BotServerError as error:
                self._count_failure(worker, f"could not be started ({error})")

    async def _stop_strays(self, worker: _Worker, client: BotServerClient) -> None:
        """Stop bots the worker still runs but nothing here knows, for example
        after a start request that timed out."""
        for bot_id in list(client.snapshot):
            if self._assigned.get(bot_id, ("", ""))[0] != worker.key:
                await client.request("bot.stop", bot_id, timeout=60)
                client.snapshot.pop(bot_id, None)

    async def _retire(self, worker: _Worker) -> None:
        async with worker.lock:
            if self._bots_of(worker):
                return
            if worker.client is not None:
                log.info("stopping idle worker %s", worker.key)
                await self._launcher.stop(worker.key)
                await self._drop_client(worker)
            if self._bots_of(worker):
                return  # a bot arrived meanwhile and waits for the lock
            # Forget the worker, but keep a recent crash history.
            if not worker.crashes or time.monotonic() - worker.crashes[-1] > CRASH_WINDOW_S:
                self._workers.pop(worker.key, None)

    def describe(self) -> list[dict[str, Any]]:
        """Worker list for the admin overview."""
        return [
            {
                "key": worker.key,
                "mc_version": worker.version,
                "running": worker.client is not None,
                "connected": bool(worker.client and worker.client.connected),
                "bots": len(self._bots_of(worker)),
                "recent_crashes": len(worker.crashes),
            }
            for worker in self._workers.values()
        ]


def make_launcher(config: Config) -> Launcher:
    if config.worker_mode == "agent":
        return AgentLauncher(config.worker_agent_socket)
    return ProcessLauncher(config.worker_dir)
