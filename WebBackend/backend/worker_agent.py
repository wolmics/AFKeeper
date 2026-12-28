# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Starts and stops version worker containers for WebBackend.

Access to Docker is as good as root on the host, so the public website must not
have it. This small process holds the Docker socket instead and listens on a
unix socket that only the backend container shares. A caller can ask for one
thing: a worker for an allowed Minecraft version. Image, network, mounts,
limits and privileges are fixed here.

    python -m backend.worker_agent
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .config import MC_VERSION_RE

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,3}){1,3})(-bot_[0-9a-f]{16})?")
LABEL = "afkeeper.worker"
TOKEN_LABEL = "afkeeper.token-sha256"
PORT = 8765


@dataclass(frozen=True)
class AgentConfig:
    docker_socket: str = "/var/run/docker.sock"
    listen: str = "/run/afkeeper/agent.sock"
    image: str = "afkeeper-worker"
    network: str = "afkeeper-workers"
    certs_volume: str = "afkeeper-worker-certs"
    versions: tuple[str, ...] = ()
    max_workers: int = 8
    memory_mb: int = 2048


def load_agent_config() -> AgentConfig:
    env = os.environ.get
    return AgentConfig(
        docker_socket=env("DOCKER_SOCKET") or AgentConfig.docker_socket,
        listen=env("WORKER_AGENT_SOCKET") or AgentConfig.listen,
        image=env("WORKER_IMAGE") or AgentConfig.image,
        network=env("WORKER_NETWORK") or AgentConfig.network,
        certs_volume=env("WORKER_CERTS_VOLUME") or AgentConfig.certs_volume,
        versions=tuple(v.strip() for v in env("WORKER_VERSIONS", "").split(",") if v.strip()),
        max_workers=int(env("WORKER_MAX") or AgentConfig.max_workers),
        memory_mb=int(env("WORKER_MEMORY_MB") or AgentConfig.memory_mb),
    )


class WorkerIn(BaseModel):
    version: str = Field(max_length=20)
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


class DockerWorkers:
    def __init__(self, config: AgentConfig, http: httpx.AsyncClient | None = None) -> None:
        self._config = config
        self._http = http or httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=config.docker_socket),
            base_url="http://docker",
            timeout=60.0,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _docker(self, method: str, path: str, *, ok: tuple[int, ...] = (), **kwargs) -> Any:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise HTTPException(503, f"Docker is not reachable: {error}") from error
        if response.status_code >= 400 and response.status_code not in ok:
            log.warning("docker %s %s: %s", method, path, response.text)
            raise HTTPException(502, f"Docker refused the request ({response.status_code})")
        return response.json() if response.content else None

    async def versions(self) -> list[str]:
        prefix = self._config.image + ":"
        images = await self._docker(
            "GET", "/images/json",
            params={"filters": json.dumps({"reference": [prefix + "*"]})},
        )
        tags = {
            tag.removeprefix(prefix)
            for image in images
            for tag in image.get("RepoTags") or []
            if tag.startswith(prefix)
        }
        return sorted(
            tag for tag in tags
            if MC_VERSION_RE.fullmatch(tag)
            and (not self._config.versions or tag in self._config.versions)
        )

    async def containers(self) -> list[dict]:
        return await self._docker(
            "GET", "/containers/json",
            params={"all": "true", "filters": json.dumps({"label": [LABEL]})},
        )

    async def running(self) -> list[str]:
        return [
            entry["Labels"][LABEL]
            for entry in await self.containers()
            if entry.get("State") == "running"
        ]

    async def launch(self, key: str, version: str, token: str) -> dict[str, str]:
        match = KEY_RE.fullmatch(key)
        if match is None or match.group(1) != version:
            raise HTTPException(400, "invalid worker key")
        if version not in await self.versions():
            raise HTTPException(404, f"no worker image for Minecraft {version}")

        # DNS name inside the worker network.
        host = "worker-" + re.sub(r"[^0-9a-z]", "-", key)
        endpoint = {"url": f"wss://{host}:{PORT}", "server_hostname": "botserver"}
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        others = 0
        for entry in await self.containers():
            labels = entry["Labels"]
            if labels[LABEL] != key:
                others += entry.get("State") == "running"
            elif entry.get("State") == "running" and labels.get(TOKEN_LABEL) == token_hash:
                return endpoint
            else:
                await self._remove(entry["Id"])
        if others >= self._config.max_workers:
            raise HTTPException(409, "the worker limit is reached")

        created = await self._docker(
            "POST", "/containers/create",
            params={"name": f"afkeeper-{host}"},
            json={
                "Image": f"{self._config.image}:{version}",
                "Cmd": ["--bind", "0.0.0.0", "--port", str(PORT)],
                "Env": [f"BOTSERVER_TOKEN={token}"],
                "Labels": {LABEL: key, TOKEN_LABEL: token_hash},
                "HostConfig": {
                    "NetworkMode": self._config.network,
                    "Binds": [f"{self._config.certs_volume}:/certs:ro"],
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                    "ReadonlyRootfs": True,
                    "Memory": self._config.memory_mb * 1024 * 1024,
                    "PidsLimit": 512,
                    "Init": True,
                    # The backend decides about restarts.
                    "RestartPolicy": {"Name": "no"},
                    "LogConfig": {
                        "Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"},
                    },
                },
                "NetworkingConfig": {
                    "EndpointsConfig": {self._config.network: {"Aliases": [host]}}
                },
            },
        )
        try:
            await self._docker("POST", f"/containers/{created['Id']}/start")
        except HTTPException:
            await self._remove(created["Id"])
            raise
        log.info("started worker %s", key)
        return endpoint

    async def _remove(self, container_id: str) -> None:
        # Stop first so bots leave their servers cleanly. 304: not running.
        await self._docker(
            "POST", f"/containers/{container_id}/stop", params={"t": "15"}, ok=(304, 404)
        )
        await self._docker(
            "DELETE", f"/containers/{container_id}", params={"force": "true"}, ok=(404, 409)
        )

    async def stop(self, key: str) -> None:
        for entry in await self.containers():
            if entry["Labels"][LABEL] == key:
                await self._remove(entry["Id"])
                log.info("stopped worker %s", key)


def create_agent(config: AgentConfig, http: httpx.AsyncClient | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    workers = DockerWorkers(config, http)
    app.state.workers = workers

    @app.get("/versions")
    async def versions() -> list[str]:
        return await workers.versions()

    @app.get("/workers")
    async def running() -> list[str]:
        return await workers.running()

    @app.put("/workers/{key}")
    async def launch(key: str, payload: WorkerIn) -> dict[str, str]:
        return await workers.launch(key, payload.version, payload.token)

    @app.delete("/workers/{key}")
    async def stop(key: str) -> dict[str, bool]:
        await workers.stop(key)
        return {"ok": True}

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load_agent_config()
    uvicorn.run(create_agent(config), uds=config.listen, access_log=False)


if __name__ == "__main__":
    main()
