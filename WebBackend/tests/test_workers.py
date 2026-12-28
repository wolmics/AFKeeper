# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Version workers: routing, on-demand start and stop, crashes, the agent.

Workers here are real WebSocket servers that speak the BotServer protocol, so
the pool, the client and the service run unchanged. Set WORKER_TEST_DIR to a
folder with real workers (`<version>/bin/BotServer`) to run the last test too.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
import websockets
from fastapi.testclient import TestClient

from backend import plans, workers
from backend.botserver import BotServerError
from backend.config import Config, ConfigError, validate
from backend.main import create_app
from backend.worker_agent import AgentConfig, create_agent
from backend.workers import (
    AgentLauncher,
    Endpoint,
    LauncherUnavailable,
    ProcessLauncher,
    WorkerPool,
    WorkerSpec,
)
from conftest import ORIGIN, SETUP_TOKEN, setup_admin

BASE = Config(
    botserver_token="root-token",
    encryption_key=b"k" * 32,
    worker_mode="process",
    worker_start_timeout_s=5,
)


class FakeWorker:
    """One worker process: a WebSocket server with its own bots."""

    def __init__(self, spec: WorkerSpec, reported_version: str) -> None:
        self.spec = spec
        self.version = reported_version
        self.bots: dict[str, dict] = {}
        self.starts: list[dict] = []
        self.crash_on_start = False
        self.server = None

    async def start(self) -> str:
        self.server = await websockets.serve(self._serve, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}"

    async def _serve(self, ws) -> None:
        if ws.request.headers.get("X-Auth-Token") != self.spec.token:
            await ws.close(4001, "bad token")
            return
        await ws.send(json.dumps({
            "type": "sync", "protocol_version": 4, "mc_version": self.version,
            "features": [], "capabilities": {}, "bots": list(self.bots.values()),
        }))
        async for raw in ws:
            message = json.loads(raw)
            bot_id = message.get("bot_id")
            reply = {"reply_to": message["id"], "ok": True}
            if message["type"] == "bot.start":
                self.starts.append(message["data"])
                if self.crash_on_start:
                    self.kill()
                    return
                self.bots[bot_id] = {"bot_id": bot_id, "state": "online",
                                     "mc_version": self.version}
                await ws.send(json.dumps(
                    {"type": "event.status", "bot_id": bot_id, "data": self.bots[bot_id]}))
            elif bot_id not in self.bots:
                reply = {"reply_to": message["id"], "ok": False,
                         "error": f"unknown bot_id '{bot_id}'"}
            elif message["type"] == "bot.stop":
                self.bots.pop(bot_id)
            await ws.send(json.dumps(reply))

    @property
    def alive(self) -> bool:
        return self.server is not None

    def kill(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None


class FakeLauncher:
    def __init__(self, *versions: str) -> None:
        self.installed = list(versions)
        self.workers: dict[str, FakeWorker] = {}
        self.launches: list[str] = []
        self.stops: list[str] = []
        self.wrong_version: str | None = None
        self.crash_on_start = False
        self.unavailable = False

    def _check(self) -> None:
        if self.unavailable:
            raise LauncherUnavailable("agent is away")

    async def versions(self) -> list[str]:
        self._check()
        return self.installed

    async def running(self) -> list[str]:
        self._check()
        return [key for key, worker in self.workers.items() if worker.alive]

    async def launch(self, spec: WorkerSpec) -> Endpoint:
        self._check()
        worker = FakeWorker(spec, self.wrong_version or spec.version)
        worker.crash_on_start = self.crash_on_start
        url = await worker.start()
        # Only now: tests kill a worker as soon as they see its launch.
        self.workers[spec.key] = worker
        self.launches.append(spec.key)
        return Endpoint(url)

    async def alive(self, key: str) -> bool:
        return key in await self.running()

    async def stop(self, key: str) -> None:
        self.stops.append(key)
        worker = self.workers.pop(key, None)
        if worker is not None:
            worker.kill()

    async def close(self) -> None:
        for key in list(self.workers):
            await self.stop(key)


@pytest.fixture(autouse=True)
def fast_monitor(monkeypatch):
    monkeypatch.setattr(workers, "MONITOR_INTERVAL_S", 0.05)


@asynccontextmanager
async def running_pool(launcher, config: Config = BASE, **callbacks):
    pool = WorkerPool(config, launcher, **callbacks)
    await pool.start()
    try:
        yield pool
    finally:
        await pool.stop()


async def until(condition, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not reached in time"
        await asyncio.sleep(0.02)


def start(pool: WorkerPool, bot_id: str, version: str = "", kind: str = "CONNECTION"):
    return pool.request("bot.start", bot_id, {"kind": kind, "mc_version": version})


# -- pool --------------------------------------------------------------------


def test_bots_run_on_a_worker_for_their_exact_version():
    async def scenario():
        launcher = FakeLauncher("1.21.4", "26.2", "1.9")
        async with running_pool(launcher) as pool:
            assert pool.versions == ["1.9", "1.21.4", "26.2"]
            assert pool.mc_version == "26.2"
            assert launcher.launches == []  # nothing runs before it is needed

            assert (await start(pool, "a", "1.21.4"))["ok"]
            assert (await start(pool, "b"))["ok"]
            assert (await start(pool, "c", "1.21.4"))["ok"]
            assert launcher.launches == ["1.21.4", "26.2"]
            assert set(launcher.workers["1.21.4"].bots) == {"a", "c"}
            assert set(launcher.workers["26.2"].bots) == {"b"}
            # The version picks the worker and is not part of the protocol.
            assert "mc_version" not in launcher.workers["26.2"].starts[0]
            await until(lambda: set(pool.snapshot) == {"a", "b", "c"})

            tokens = {worker.spec.token for worker in launcher.workers.values()}
            assert len(tokens) == 2 and BASE.botserver_token not in tokens

            with pytest.raises(BotServerError, match="1.8 is not available"):
                await start(pool, "d", "1.8")
    asyncio.run(scenario())


def test_simultaneous_starts_share_one_worker():
    async def scenario():
        launcher = FakeLauncher("26.2")
        async with running_pool(launcher) as pool:
            await asyncio.gather(*(start(pool, f"bot{i}") for i in range(5)))
            assert launcher.launches == ["26.2"]
            assert len(launcher.workers["26.2"].bots) == 5
    asyncio.run(scenario())


def test_idle_worker_stops_and_comes_back():
    async def scenario():
        launcher = FakeLauncher("26.2")
        async with running_pool(launcher, replace(BASE, worker_idle_s=0)) as pool:
            await start(pool, "a")
            await asyncio.sleep(0.3)
            assert launcher.stops == []  # in use
            assert (await pool.request("bot.stop", "a"))["ok"]
            await until(lambda: launcher.stops == ["26.2"])
            await start(pool, "a")
            assert launcher.launches == ["26.2", "26.2"]
    asyncio.run(scenario())


def test_worker_limit_evicts_an_idle_worker_only():
    async def scenario():
        launcher = FakeLauncher("1.20.1", "1.21.4", "26.2")
        async with running_pool(launcher, replace(BASE, worker_max=2)) as pool:
            await start(pool, "a", "1.20.1")
            await start(pool, "b", "1.21.4")
            with pytest.raises(BotServerError, match="slots"):
                await start(pool, "c", "26.2")
            await pool.request("bot.stop", "a")
            assert (await start(pool, "c", "26.2"))["ok"]
            assert launcher.stops == ["1.20.1"]
            assert set(pool.snapshot) >= {"b"}
    asyncio.run(scenario())


def test_smart_bots_can_get_their_own_worker():
    async def scenario():
        launcher = FakeLauncher("26.2")
        async with running_pool(launcher, replace(BASE, worker_isolate_smart=True)) as pool:
            await start(pool, "a", kind="SMART")
            await start(pool, "b", kind="SMART")
            await start(pool, "c")
            await start(pool, "d")
            assert sorted(launcher.launches) == ["26.2", "26.2-a", "26.2-b"]
    asyncio.run(scenario())


def test_worker_built_for_another_version_is_refused():
    async def scenario():
        launcher = FakeLauncher("26.2")
        launcher.wrong_version = "1.21.4"
        config = replace(BASE, worker_start_timeout_s=1)
        async with running_pool(launcher, config) as pool:
            with pytest.raises(BotServerError, match="was built for 1.21.4"):
                await start(pool, "a")
    asyncio.run(scenario())


def test_crash_reports_only_the_bots_of_that_worker():
    async def scenario():
        launcher = FakeLauncher("1.21.4", "26.2")
        syncs = []

        async def on_sync(snapshot, belongs):
            syncs.append([bot for bot in ("a", "b") if belongs({"bot_id": bot})])

        config = replace(BASE, auto_restore_bots=True)
        async with running_pool(launcher, config, on_sync=on_sync) as pool:
            await start(pool, "a", "1.21.4")
            await start(pool, "b", "26.2")
            syncs.clear()
            launcher.workers["1.21.4"].kill()
            await until(lambda: launcher.launches.count("1.21.4") == 2 and syncs)
            assert syncs == [["a"]]
            assert launcher.launches.count("26.2") == 1
            assert "b" in pool.snapshot
    asyncio.run(scenario())


def test_worker_that_keeps_crashing_is_given_up():
    async def scenario():
        launcher = FakeLauncher("26.2")
        lost = []
        config = replace(BASE, auto_restore_bots=True)
        async with running_pool(
            launcher, config,
            on_lost=lambda belongs, reason: lost.append((belongs({"bot_id": "a"}), reason)),
        ) as pool:
            await start(pool, "a")
            for count in range(1, 4):
                launcher.workers["26.2"].kill()
                if count < 3:
                    await until(lambda: launcher.launches.count("26.2") == count + 1)
            await until(lambda: lost)
            assert lost[0][0] is True and "3 times" in lost[0][1]
            await asyncio.sleep(0.3)
            assert launcher.launches.count("26.2") == 3
    asyncio.run(scenario())


def test_unreachable_launcher_never_stops_bots():
    async def scenario():
        launcher = FakeLauncher("26.2")
        lost = []
        async with running_pool(
            launcher, on_lost=lambda belongs, reason: lost.append(reason)
        ) as pool:
            await start(pool, "a")
            launcher.unavailable = True
            await asyncio.sleep(0.4)
            assert lost == [] and "a" in pool.snapshot
            # Must be an error: "unknown bot_id" would mark a live bot stopped.
            with pytest.raises(BotServerError, match="away"):
                await pool.request("bot.stop", "a")
            launcher.unavailable = False
            assert (await pool.request("bot.stop", "a"))["ok"]
    asyncio.run(scenario())


def test_bot_nobody_knows_is_stopped():
    async def scenario():
        launcher = FakeLauncher("26.2")
        async with running_pool(launcher) as pool:
            await start(pool, "a")
            await start(pool, "b")
            await until(lambda: "a" in pool.snapshot)
            # As after a start request that timed out: we gave up on the bot.
            pool._assigned.pop("a")
            await until(lambda: set(launcher.workers["26.2"].bots) == {"b"})
    asyncio.run(scenario())


# -- service -----------------------------------------------------------------


@pytest.fixture
def worker_app(tmp_path, fake_microsoft, monkeypatch):
    launcher = FakeLauncher("1.21.4", "26.2")
    monkeypatch.setattr("backend.main.make_launcher", lambda config: launcher)

    def build(**overrides):
        return create_app(
            replace(
                BASE,
                env="test",
                public_url="http://testserver",
                frontend_url="http://frontend.test",
                db_path=str(tmp_path / "test.db"),
                supervisor_interval_s=3600,
                ms_client_id="test-client-id",
                admin_setup_token=SETUP_TOKEN,
                **overrides,
            ),
            microsoft=fake_microsoft,
        )

    build.launcher = launcher
    return build


def link_account(client: TestClient) -> str:
    from conftest import complete_microsoft, start_microsoft

    complete_microsoft(client, start_microsoft(client, "link", "code-alice"))
    return client.get("/api/accounts").json()[0]["id"]


def start_bot(client: TestClient, account_id: str, **fields):
    return client.post(
        "/api/bots",
        json={"account_id": account_id, "host": "mc.example.com", **fields},
        headers=ORIGIN,
    )


def wait_for(condition, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition was not reached in time"
        time.sleep(0.05)


def test_api_starts_a_bot_on_the_requested_version(worker_app):
    with TestClient(worker_app()) as client:
        setup_admin(client)
        account_id = link_account(client)
        assert client.get("/api/health").json()["bot_server"]["mc_versions"] == ["1.21.4", "26.2"]

        refused = start_bot(client, account_id, mc_version="1.8.9")
        assert refused.status_code == 400 and "1.21.4, 26.2" in refused.json()["message"]

        started = start_bot(client, account_id, mc_version="1.21.4")
        assert started.status_code in {200, 201}, started.text
        assert started.json()["mc_version"] == "1.21.4"
        assert worker_app.launcher.launches == ["1.21.4"]
        # The worker gets the short-lived Minecraft token and no other secret.
        assert worker_app.launcher.workers["1.21.4"].starts[0]["auth"] == {
            "token": "mc:code-alice"
        }
        overview = client.get("/api/admin/overview").json()["bot_server"]
        assert [w["mc_version"] for w in overview["workers"]] == ["1.21.4"]
        assert "token" not in json.dumps(overview["workers"])

        stopped = client.delete(f"/api/bots/{started.json()['bot_id']}", headers=ORIGIN)
        assert stopped.status_code in {200, 204}
        assert client.get("/api/bots").json() == []


def test_crashed_worker_restores_its_bots_on_the_same_version(worker_app):
    launcher = worker_app.launcher
    with TestClient(worker_app(auto_restore_bots=True)) as client:
        setup_admin(client)
        bot = start_bot(client, link_account(client), mc_version="1.21.4").json()
        first = launcher.workers["1.21.4"]
        client.portal.call(first.kill)
        wait_for(lambda: launcher.workers["1.21.4"] is not first
                 and bot["bot_id"] in launcher.workers["1.21.4"].bots)
        wait_for(lambda: [b["mc_version"] for b in client.get("/api/bots").json()] == ["1.21.4"])


def test_crash_without_auto_restore_stops_the_bot(worker_app):
    with TestClient(worker_app()) as client:
        setup_admin(client)
        account_id = link_account(client)
        assert start_bot(client, account_id).status_code in {200, 201}
        client.portal.call(worker_app.launcher.workers["26.2"].kill)
        wait_for(lambda: client.get("/api/bots").json() == [])
        assert worker_app.launcher.launches == ["26.2"]
        # The account is free again.
        assert start_bot(client, account_id).status_code in {200, 201}


def test_bot_that_crashes_its_worker_cannot_loop(worker_app):
    worker_app.launcher.crash_on_start = True
    with TestClient(worker_app(auto_restore_bots=True)) as client:
        setup_admin(client)
        failed = start_bot(client, link_account(client))
        assert failed.status_code >= 500, failed.text
        time.sleep(1)
        assert client.get("/api/bots").json() == []
        assert len(worker_app.launcher.launches) <= 3


def test_bots_from_the_last_run_are_restored_after_a_backend_restart(worker_app):
    launcher = worker_app.launcher
    with TestClient(worker_app()) as client:
        setup_admin(client)
        bot = start_bot(client, link_account(client), mc_version="1.21.4").json()
    assert launcher.workers == {}
    with TestClient(worker_app(auto_restore_bots=True)):
        wait_for(lambda: "1.21.4" in launcher.workers
                 and bot["bot_id"] in launcher.workers["1.21.4"].bots)


# -- configuration -----------------------------------------------------------


@pytest.mark.parametrize("change, message", [
    ({"worker_mode": "ssh"}, "WORKER_MODE"),
    ({"worker_versions": ("../etc",)}, "Minecraft version"),
    ({"worker_versions": ("26.2",), "default_mc_version": "1.21.4"}, "one of WORKER_VERSIONS"),
    ({"worker_max": 0}, "WORKER_MAX"),
])
def test_worker_settings_are_checked(change, message):
    validate(BASE)
    with pytest.raises(ConfigError, match=message):
        validate(replace(BASE, **change))


# -- container agent ---------------------------------------------------------


class FakeDocker:
    def __init__(self, *tags: str) -> None:
        self.tags = tags
        self.containers: dict[str, dict] = {}
        self.created: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/images/json":
            return httpx.Response(200, json=[{"RepoTags": [tag]} for tag in self.tags])
        if path == "/containers/json":
            return httpx.Response(200, json=list(self.containers.values()))
        if path == "/containers/create":
            body = json.loads(request.content)
            container_id = f"c{len(self.created)}"
            self.created.append((request.url.params["name"], body))
            self.containers[container_id] = {
                "Id": container_id, "Labels": body["Labels"], "State": "created"}
            return httpx.Response(201, json={"Id": container_id})
        container_id = path.split("/")[2]
        if path.endswith("/start"):
            self.containers[container_id]["State"] = "running"
        elif path.endswith("/stop"):
            self.containers[container_id]["State"] = "exited"
        elif request.method == "DELETE":
            del self.containers[container_id]
        return httpx.Response(204)


@asynccontextmanager
async def agent_launcher(docker, **config):
    http = httpx.AsyncClient(transport=httpx.MockTransport(docker), base_url="http://docker")
    agent = create_agent(AgentConfig(**config), http)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent), base_url="http://worker-agent")
    launcher = AgentLauncher("unused", client)
    try:
        yield launcher
    finally:
        await launcher.close()
        await http.aclose()


def test_agent_runs_locked_down_containers():
    async def scenario():
        docker = FakeDocker("afkeeper-worker:26.2", "afkeeper-worker:1.8", "afkeeper-worker:latest")
        async with agent_launcher(docker, versions=("26.2", "1.21.4")) as launcher:
            assert await launcher.versions() == ["26.2"]
            spec = WorkerSpec("26.2", "26.2", "a" * 64)
            endpoint = await launcher.launch(spec)
            assert endpoint == Endpoint("wss://worker-26-2:8765", "botserver")
            assert await launcher.alive("26.2")

            name, body = docker.created[0]
            host = body["HostConfig"]
            assert name == "afkeeper-worker-26-2"
            assert body["Image"] == "afkeeper-worker:26.2"
            assert "PortBindings" not in host and "ExposedPorts" not in body
            assert host["CapDrop"] == ["ALL"]
            assert host["SecurityOpt"] == ["no-new-privileges"]
            assert host["Binds"] == ["afkeeper-worker-certs:/certs:ro"]
            assert host["Memory"] > 0
            assert spec.token not in json.dumps(body["Labels"])

            # A restarted backend finds the same worker again.
            await launcher.launch(spec)
            assert len(docker.created) == 1
            # Another token means the old worker is unusable: replace it.
            await launcher.launch(WorkerSpec("26.2", "26.2", "b" * 64))
            assert len(docker.created) == 2 and len(docker.containers) == 1

            await launcher.stop("26.2")
            assert docker.containers == {}
    asyncio.run(scenario())


@pytest.mark.parametrize("key, version", [
    ("26.2", "1.21.4"), ("26.2-evil", "26.2"), ("1.8", "1.8"), ("latest", "latest"),
])
def test_agent_refuses_anything_but_allowed_versions(key, version):
    async def scenario():
        docker = FakeDocker("afkeeper-worker:26.2", "afkeeper-worker:1.8")
        async with agent_launcher(docker, versions=("26.2",)) as launcher:
            with pytest.raises(BotServerError):
                await launcher.launch(WorkerSpec(key, version, "a" * 64))
            assert docker.created == []
    asyncio.run(scenario())


def test_agent_enforces_the_worker_limit():
    async def scenario():
        docker = FakeDocker("afkeeper-worker:26.2", "afkeeper-worker:1.8")
        async with agent_launcher(docker, max_workers=1) as launcher:
            await launcher.launch(WorkerSpec("26.2", "26.2", "a" * 64))
            with pytest.raises(BotServerError, match="limit"):
                await launcher.launch(WorkerSpec("1.8", "1.8", "a" * 64))
    asyncio.run(scenario())


def test_missing_docker_is_not_mistaken_for_a_missing_worker():
    def broken(request):
        raise httpx.ConnectError("no docker")

    async def scenario():
        async with agent_launcher(broken) as launcher:
            with pytest.raises(LauncherUnavailable):
                await launcher.alive("26.2")
    asyncio.run(scenario())


# -- real BotServer ----------------------------------------------------------


@pytest.mark.skipif(not os.environ.get("WORKER_TEST_DIR"), reason="WORKER_TEST_DIR is not set")
def test_real_worker_process():
    async def scenario():
        launcher = ProcessLauncher(os.environ["WORKER_TEST_DIR"])
        async with running_pool(launcher, replace(BASE, worker_start_timeout_s=30)) as pool:
            assert pool.versions
            for kind in plans.KINDS:
                reply = await pool.request("bot.start", kind, {
                    "kind": kind, "host": "127.0.0.1", "port": 1, "auth": {"offline": kind}})
                assert reply["ok"], reply
            await until(lambda: set(pool.snapshot) == set(plans.KINDS), 20)
            versions = {bot.get("mc_version") for bot in pool.snapshot.values()}
            assert versions <= {pool.mc_version, None}
            key = pool.mc_version
            process = launcher._processes[key]
            for kind in plans.KINDS:
                assert (await pool.request("bot.stop", kind, timeout=30))["ok"]
            process.kill()
            process.wait()
            assert (await start(pool, "again"))  # any reply: a new worker answered
            process = launcher._processes[key]
        # Closing the pool ends the worker.
        assert process.poll() is not None
    asyncio.run(scenario())
