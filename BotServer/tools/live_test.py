#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Live test of one version worker against a vanilla Minecraft server.

    python BotServer/tools/live_test.py 1.21.4 --accept-eula --record

Starts the worker from `workers/<version>/` and Mojang's own server for the
same version, both on loopback, and checks what the website promises: joining,
health and position, chat, commands, respawn, reconnect after a kick and the
low-health stop. The server runs in offline mode, so no Minecraft account is
needed and sign-in is not part of this test.

The server jar comes from Mojang and is cached and checked against its SHA-1.
`--accept-eula` accepts the Minecraft EULA (https://aka.ms/MinecraftEULA) for
that server; without it nothing starts.

`--record` stores a passed run in WebBackend/backend/version_evidence.json.
The website calls a version "Tested" only because of an entry there. A failed
run removes the entry. Needs the `websockets` package and Java.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "WebBackend" / "backend" / "version_evidence.json"
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
VERSION_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}")


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "live-test"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def server_jar(version: str, cache: Path) -> tuple[Path, int]:
    """Return the vanilla server jar and the Java version it needs."""
    cache.mkdir(parents=True, exist_ok=True)
    info_path = cache / f"{version}.json"
    if not info_path.is_file():
        versions = json.loads(fetch(MANIFEST))["versions"]
        entry = next((item for item in versions if item["id"] == version), None)
        if entry is None:
            raise SystemExit(f"Mojang lists no Minecraft version {version}")
        info_path.write_bytes(fetch(entry["url"]))
    info = json.loads(info_path.read_text(encoding="utf-8"))
    download = info["downloads"]["server"]
    jar = cache / f"server-{version}.jar"
    if not jar.is_file():
        log(f"downloading the {version} server ({download['size'] // 1_000_000} MB)")
        data = fetch(download["url"])
        if hashlib.sha1(data).hexdigest() != download["sha1"]:
            raise SystemExit("the downloaded server jar has the wrong checksum")
        jar.write_bytes(data)
    return jar, int(info.get("javaVersion", {}).get("majorVersion", 8))


def java_version(java: str) -> int | None:
    try:
        output = subprocess.run(
            [java, "-version"], capture_output=True, text=True, timeout=20
        ).stderr
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r'version "(?:1\.)?(\d+)', output)
    return int(match.group(1)) if match else None


def find_java(required: int) -> str:
    """Pick the oldest installed Java that is new enough."""
    name = "java.exe" if os.name == "nt" else "java"
    homes = [value for key, value in os.environ.items() if key.startswith("JAVA_HOME")]
    for parent in (r"C:\Program Files\Java", r"C:\Program Files\Eclipse Adoptium", "/usr/lib/jvm"):
        if Path(parent).is_dir():
            homes += [str(path) for path in Path(parent).iterdir()]
    candidates = [str(Path(home) / "bin" / name) for home in homes]
    if shutil.which("java"):
        candidates.append(shutil.which("java"))
    found = {}
    for java in candidates:
        major = java_version(java) if Path(java).is_file() else None
        if major is not None:
            found.setdefault(major, java)
    usable = [major for major in found if major >= required]
    if not usable:
        raise SystemExit(f"Java {required} or newer is needed; found {sorted(found) or 'none'}")
    return found[min(usable)]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Program:
    """A child process with its output collected line by line."""

    def __init__(self, name: str, command: list[str], cwd: Path, logs: Path,
                 env: dict | None = None) -> None:
        self.name = name
        self.lines: list[str] = []
        self._log = open(logs / f"{name}.log", "w", encoding="utf-8")
        self.process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._reader = asyncio.get_running_loop().run_in_executor(None, self._read)

    def _read(self) -> None:
        for raw in self.process.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            self.lines.append(line)
            self._log.write(line + "\n")
            self._log.flush()

    def send(self, line: str) -> None:
        self.process.stdin.write((line + "\n").encode())
        self.process.stdin.flush()

    async def wait_line(self, pattern: str, timeout: float, start: int = 0) -> str:
        deadline = time.monotonic() + timeout
        while True:
            for line in self.lines[start:]:
                if re.search(pattern, line):
                    return line
            if self.process.poll() is not None:
                raise AssertionError(f"{self.name} stopped (see {self.name}.log)")
            if time.monotonic() > deadline:
                raise AssertionError(f"{self.name} did not print {pattern!r}")
            await asyncio.sleep(0.1)

    async def close(self, timeout: float = 30) -> None:
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            await asyncio.to_thread(self.process.wait, timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        await self._reader
        self._log.close()


class Worker:
    """Manager connection to the worker under test."""

    def __init__(self, ws, logs: Path) -> None:
        self.ws = ws
        self._log = open(logs / "events.log", "w", encoding="utf-8", buffering=1)
        self.bots: dict[str, dict] = {}
        self.events: list[dict] = []
        self.replies: dict[str, dict] = {}
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        # Ends without an exception when either side closes the connection.
        while True:
            try:
                raw = await self.ws.recv()
            except websockets.ConnectionClosed:
                self._log.close()
                return
            message = json.loads(raw)
            if message.get("reply_to"):
                self.replies[message["reply_to"]] = message
                continue
            self.events.append(message)
            self._log.write(raw + "\n")
            if message.get("type") == "event.status":
                self.bots.setdefault(message["bot_id"], {}).update(message["data"])

    async def until(self, what: str, condition, timeout: float = 30):
        deadline = time.monotonic() + timeout
        while True:
            value = condition()
            if value:
                return value
            if self._task.done():
                raise AssertionError(f"the worker disconnected while waiting for: {what}")
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for: {what} (bots: {self.bots})")
            await asyncio.sleep(0.05)

    async def request(self, message_type: str, bot_id: str, data: dict | None = None) -> None:
        request_id = uuid.uuid4().hex
        await self.ws.send(json.dumps(
            {"id": request_id, "type": message_type, "bot_id": bot_id, "data": data or {}}))
        reply = await self.until(
            f"a reply to {message_type}", lambda: self.replies.get(request_id), 60)
        if not reply.get("ok"):
            raise AssertionError(f"{message_type} failed: {reply.get('error')}")

    def seen(self, message_type: str, bot_id: str, text: str, start: int) -> bool:
        return any(
            event.get("type") == message_type and event.get("bot_id") == bot_id
            and text in json.dumps(event["data"], ensure_ascii=False)
            for event in self.events[start:]
        )


def write_server_files(folder: Path, version: str, port: int) -> None:
    numbers = version_tuple(version)
    flat = "FLAT" if numbers < (1, 16) else "flat" if numbers < (1, 19) else "minecraft\\:flat"
    settings = {
        "server-ip": "127.0.0.1",
        "server-port": port,
        # Bots join with plain names; the server is only reachable locally.
        "online-mode": "false",
        "enforce-secure-profile": "false",
        "level-type": flat,
        "generate-structures": "false",
        "difficulty": "peaceful",
        "gamemode": "survival" if numbers >= (1, 14) else "0",
        "spawn-protection": "0",
        "view-distance": "5",
        "simulation-distance": "5",
        "allow-nether": "false",
        "white-list": "false",
        "max-players": "5",
        "network-compression-threshold": "256",
    }
    (folder / "server.properties").write_text(
        "".join(f"{key}={value}\n" for key, value in settings.items()), encoding="utf-8")
    (folder / "eula.txt").write_text("eula=true\n", encoding="utf-8")


async def run_checks(version: str, worker: Worker, server: Program, port: int) -> list[str]:
    """Run every check in order; the first failure raises AssertionError."""
    light, smart = "LiveLight", "LiveSmart"
    passed: list[str] = []

    def done(name: str) -> None:
        passed.append(name)
        log(f"ok: {name}")

    def ready(bot: str) -> bool:
        info = worker.bots.get(bot, {})
        return (info.get("state") == "connected" and (info.get("health") or 0) > 0
                and info.get("pos") is not None)

    async def join(bot: str, kind: str, **extra) -> None:
        await worker.request("bot.start", bot, {
            "kind": kind, "host": "127.0.0.1", "port": port,
            "auth": {"offline": bot}, "reconnect_delay": 5, **extra})

    def position(bot: str) -> list[float]:
        return worker.bots[bot]["pos"]

    mark = len(server.lines)
    await join(light, "CONNECTION")
    await worker.until("the Connection bot to join", lambda: ready(light), 60)
    await server.wait_line(rf"{light} joined the game", 10, mark)
    done("connection-join")

    mark = len(server.lines)
    await join(smart, "SMART")
    await worker.until("the Smart bot to join", lambda: ready(smart), 180)
    await server.wait_line(rf"{smart} joined the game", 10, mark)
    done("smart-join")

    start = len(worker.events)
    server.send("say hello from the console")
    for bot in (light, smart):
        await worker.until(
            f"{bot} to read a server message",
            lambda: worker.seen("event.chat", bot, "hello from the console", start))
    done("read-server-chat")

    start, mark = len(worker.events), len(server.lines)
    await worker.request("bot.command", smart, {"action": "say", "message": "hello from the bot"})
    await server.wait_line(rf"<{smart}> hello from the bot", 30, mark)
    await worker.until(
        "the Connection bot to read player chat",
        lambda: worker.seen("event.chat", light, "hello from the bot", start))
    chat = next(event["data"] for event in worker.events[start:]
                if event["type"] == "event.chat" and event["bot_id"] == light
                and "hello from the bot" in event["data"].get("message", ""))
    if chat.get("sender") != smart:
        raise AssertionError(f"player chat has the wrong sender: {chat}")
    done("player-chat")

    # Since 1.19 a command needs its own packet; as chat it would print "/me".
    mark = len(server.lines)
    await worker.request("bot.command", smart, {"action": "say", "message": "/me waves"})
    await server.wait_line(rf"\* {smart} waves", 30, mark)
    done("server-command")

    x, y, z = position(smart)
    target = (int(x) + 6, round(y), int(z) + 4)
    await worker.request("bot.command", smart, {
        "action": "goto", "x": target[0], "y": target[1], "z": target[2]})
    await worker.until(
        f"the Smart bot to walk to {target}",
        lambda: abs(position(smart)[0] - target[0]) < 2 and abs(position(smart)[2] - target[2]) < 2,
        45)
    # The server has to agree, or it would have moved the bot back.
    await asyncio.sleep(2)
    if abs(position(smart)[0] - target[0]) >= 2 or abs(position(smart)[2] - target[2]) >= 2:
        raise AssertionError(f"the server moved the bot back to {position(smart)}")
    done("goto")

    await worker.request("bot.command", smart, {"action": "follow", "player": light})
    await worker.until("follow to start", lambda: worker.bots[smart].get("following"))
    lx, ly, lz = position(light)
    server.send(f"tp {light} {lx - 12:.1f} {ly:.1f} {lz:.1f}")
    await worker.until("the teleport", lambda: position(light)[0] < lx - 10)
    await worker.until(
        "the Smart bot to follow",
        lambda: abs(position(smart)[0] - position(light)[0]) < 5
        and abs(position(smart)[2] - position(light)[2]) < 5, 45)
    await worker.request("bot.command", smart, {"action": "cancel"})
    await worker.until("cancel to stop following", lambda: not worker.bots[smart].get("following"))
    done("follow-and-cancel")

    for bot in (light, smart):
        mark, start = len(server.lines), len(worker.events)
        server.send(f"kill {bot}")
        await server.wait_line(rf"{bot}.*(fell out|killed|died|Killed)", 15, mark)
        await worker.until(
            f"{bot} to respawn",
            lambda: any(e["type"] == "event.status" and e["bot_id"] == bot
                        and (e["data"].get("health") or 0) >= 20 for e in worker.events[start + 1:])
            and ready(bot))
    # A dead player cannot chat, so this proves the respawn reached the server.
    mark = len(server.lines)
    await worker.request("bot.command", smart, {"action": "say", "message": "alive again"})
    await server.wait_line(rf"<{smart}> alive again", 20, mark)
    done("respawn")

    for bot in (light, smart):
        mark, start = len(server.lines), len(worker.events)
        server.send(f"kick {bot} live test kick")
        await worker.until(
            f"{bot} to report the kick reason",
            lambda: worker.seen("event.kicked", bot, "live test kick", start), 20)
        await worker.until(
            f"{bot} to notice the disconnect",
            lambda: any(e["type"] == "event.status" and e["bot_id"] == bot
                        and e["data"].get("state") == "reconnecting"
                        for e in worker.events[start:]), 20)
        await server.wait_line(rf"{bot} joined the game", 60, mark)
        await worker.until(f"{bot} to be back", lambda: ready(bot), 30)
    done("kick-and-reconnect")

    for bot in (light, smart):
        mark = len(server.lines)
        await worker.request("bot.stop", bot)
        await server.wait_line(rf"{bot} left the game", 20, mark)
    done("stop")

    # Full health is 20, so this threshold must stop the bot right away.
    mark = len(server.lines)
    await join("LiveLow", "CONNECTION", low_health_disconnect=20)
    await worker.until(
        "the low-health stop",
        lambda: worker.bots.get("LiveLow", {}).get("state") == "stopped", 60)
    await server.wait_line(r"LiveLow left the game", 20, mark)
    done("low-health-disconnect")
    return passed


async def test_version(args: argparse.Namespace) -> list[str]:
    version = args.version
    folder = (Path(args.worker_dir) / version).resolve()
    executable = folder / "bin" / ("BotServer.exe" if os.name == "nt" else "BotServer")
    if not executable.is_file():
        raise SystemExit(f"no worker at {executable}; build it with scripts/build-worker.sh")
    jar, required = server_jar(version, Path(args.cache).resolve())
    java = args.java or find_java(required)
    log(f"Minecraft {version}: {java}")

    run = Path(args.run_dir).resolve() / f"{version}-{secrets.token_hex(3)}"
    run.mkdir(parents=True)
    game_port, worker_port = free_port(), free_port()
    write_server_files(run, version, game_port)

    token = secrets.token_hex(16)
    env = dict(os.environ, BOTSERVER_TOKEN=token, LD_LIBRARY_PATH=str(executable.parent))
    programs: list[Program] = []
    try:
        server = Program("server", [java, "-Xmx1500M", "-jar", str(jar), "nogui"], run, run)
        programs.append(server)
        await server.wait_line(r"Done \(", 240)
        log("the server is up")

        # Botcraft reads ./Assets, so the worker runs in its own folder.
        worker_run = Program(
            "worker", [str(executable), "--port", str(worker_port), "--exit-with-stdin"],
            folder, run, env)
        programs.append(worker_run)
        await worker_run.wait_line(r"listening on", 30)

        async with websockets.connect(
            f"ws://127.0.0.1:{worker_port}", additional_headers={"X-Auth-Token": token}
        ) as ws:
            sync = json.loads(await ws.recv())
            if sync.get("mc_version") != version:
                raise AssertionError(f"the worker was built for {sync.get('mc_version')}")
            passed = await run_checks(version, Worker(ws, run), server, game_port)
        server.send("stop")
        return passed
    except AssertionError as error:
        raise AssertionError(f"{error}\n  logs: {run}") from error
    finally:
        for program in reversed(programs):
            await program.close()


@contextlib.contextmanager
def evidence_lock():
    """Several versions may be tested at the same time."""
    lock = EVIDENCE.with_suffix(".lock")
    deadline = time.monotonic() + 30
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):
            if time.monotonic() > deadline:
                raise SystemExit(f"{lock} is still there; delete it if no test is running")
            time.sleep(0.1)
    try:
        yield
    finally:
        lock.unlink()


@evidence_lock()
def update_evidence(version: str, checks: list[str] | None) -> None:
    evidence = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    evidence.pop(version, None)
    if checks is not None:
        evidence[version] = {
            "date": datetime.date.today().isoformat(),
            "platform": f"{platform.system()} {platform.machine()}",
            "botcraft": (ROOT / "botcraft.lock").read_text(encoding="utf-8").strip(),
            "checks": checks,
        }
    ordered = {key: evidence[key] for key in sorted(evidence, key=version_tuple)}
    EVIDENCE.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("version")
    parser.add_argument("--worker-dir", default=str(ROOT / "workers"))
    parser.add_argument("--cache", default=str(ROOT / "workers" / ".servers"),
                        help="folder for downloaded server jars")
    parser.add_argument("--run-dir", default=str(ROOT / "workers" / ".runs"),
                        help="folder for the test worlds and logs")
    parser.add_argument("--java", help="Java program to use instead of searching for one")
    parser.add_argument("--accept-eula", action="store_true",
                        help="accept https://aka.ms/MinecraftEULA for the test server")
    parser.add_argument("--record", action="store_true",
                        help="store the result as evidence for the website's support label")
    args = parser.parse_args()
    if not VERSION_RE.fullmatch(args.version):
        parser.error("version must look like 1.21.4")
    if not args.accept_eula:
        parser.error("read https://aka.ms/MinecraftEULA and pass --accept-eula to continue")

    try:
        checks = asyncio.run(test_version(args))
    except AssertionError as error:
        log(f"FAILED {args.version}: {error}")
        if args.record:
            update_evidence(args.version, None)
        return 1
    log(f"PASSED {args.version}: {len(checks)} checks")
    if args.record:
        update_evidence(args.version, checks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
