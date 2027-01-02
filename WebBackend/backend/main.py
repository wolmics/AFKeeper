# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import users
from .api import router
from .auth_service import AuthService
from .botserver import BotServerClient
from .config import BOTCRAFT_CLIENT_ID, Config, is_loopback, load_config
from .db import Database
from .demo import DemoBotServer
from .errors import ServiceError
from .microsoft import AuthError, MicrosoftAuth
from .security import RateLimiter, SecretBox
from .service import BotService
from .workers import WorkerPool, make_launcher

log = logging.getLogger(__name__)


def _drop_query(record: logging.LogRecord) -> bool:
    """Keep query strings (OAuth codes, invite and reset tokens) out of the log."""
    if isinstance(record.args, tuple) and len(record.args) == 5:
        client, method, path, *rest = record.args
        record.args = (client, method, str(path).partition("?")[0], *rest)
    return True


def _loopback_redirect(request: Request, public_url: str) -> str | None:
    """Move a page opened on another loopback name to PUBLIC_URL.

    Microsoft only accepts http://localhost as a local redirect URI, but
    cookies set on 127.0.0.1 are not sent to localhost, so a callback that
    arrives on the other name would never find the browser's sign-in.
    """
    path = request.url.path
    if request.method not in {"GET", "HEAD"} or not is_loopback(public_url):
        return None
    if path.startswith("/api/") and path != "/api/auth/microsoft/callback":
        return None
    try:
        host = urlsplit("//" + request.headers.get("host", ""))
        public = urlsplit(public_url)
        same_port = (host.port or 80) == (public.port or 80)
    except ValueError:
        return None
    if not same_port or host.hostname == public.hostname or not is_loopback(host.geturl()):
        return None
    query = f"?{request.url.query}" if request.url.query else ""
    return public_url.rstrip("/") + path + query


def create_app(
    config: Config | None = None,
    *,
    microsoft: MicrosoftAuth | None = None,
    botserver: Any | None = None,
) -> FastAPI:
    config = config or load_config()
    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    owns_microsoft = microsoft is None
    owns_botserver = botserver is None
    db = Database(config.db_path)
    box = SecretBox(config.encryption_key)
    if microsoft is not None:
        ms = microsoft
    elif config.auth_mode == "pkce":
        ms = MicrosoftAuth(
            client_id=config.ms_client_id,
            client_secret=config.ms_client_secret,
            tenant=config.ms_tenant,
            redirect_uri=config.ms_redirect,
        )
    elif config.auth_mode == "device":
        ms = MicrosoftAuth(legacy_device=True, redirect_uri=config.ms_redirect)
    else:
        ms = MicrosoftAuth()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.getLogger("uvicorn.access").addFilter(_drop_query)
        db.init()
        service = BotService(config, db, box, ms, None)
        client = botserver
        if client is None:
            if config.demo_mode:
                client = DemoBotServer(
                    on_event=service.on_event,
                    on_sync=service.on_sync,
                )
            elif config.worker_mode:
                client = WorkerPool(
                    config,
                    make_launcher(config),
                    on_event=service.on_event,
                    on_sync=service.on_sync,
                    on_lost=service.on_lost,
                )
            elif config.botserver_url:
                client = BotServerClient(
                    config,
                    on_event=service.on_event,
                    on_sync=service.on_sync,
                )
        service.bots = client
        app.state.service = service
        app.state.auth = AuthService(
            config, db, box, ms, on_accounts_changed=service.accounts_changed
        )

        await service.start()
        if client is not None:
            await client.start()
        if config.demo_mode:
            log.warning(
                "DEMO MODE: simulated Minecraft accounts and bots; "
                "never expose this process beyond loopback"
            )
        if config.auth_mode == "pkce":
            log.info(
                "Microsoft sign-in mode: Authorization Code + PKCE (app %s, tenant %s)",
                config.ms_client_id,
                config.ms_tenant,
            )
        elif config.auth_mode == "device":
            log.warning(
                "LEGACY Microsoft sign-in: Botcraft public app %s with device code. "
                "It is not phishing-resistant; use MS_CLIENT_ID with an approved app "
                "for browser PKCE sign-in.",
                BOTCRAFT_CLIENT_ID,
            )
        if not config.admin_setup_token:
            log.info(
                "ADMIN_SETUP_TOKEN is empty: first-admin setup is disabled until it is set"
            )
            if not users.has_active_admin(db):
                log.warning(
                    "there is no admin yet; run this program once more with --admin-link "
                    "(and the same --env-file) to get a one-time admin link"
                )
        log.info(
            "backend ready: %s (bot server: %s)",
            config.public_url,
            "simulated" if config.demo_mode else
            f"version workers, {config.worker_mode}" if config.worker_mode else
            ("enabled" if client is not None else "disabled"),
        )
        try:
            yield
        finally:
            if client is not None:
                await client.stop()
            await service.close()
            if owns_microsoft:
                await ms.aclose()

    app = FastAPI(
        title="AFKeeper API",
        version="1.0.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.db = db
    app.state.microsoft = ms
    app.state.limiter = RateLimiter()

    origins = config.origin_list()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type"],
        max_age=600,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        target = _loopback_redirect(request, config.public_url)
        response = RedirectResponse(target) if target else await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if config.public_url.startswith("https://"):
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, error: ServiceError):
        if error.status_code >= 500:
            log.warning("%s %s -> %s: %s", request.method, request.url.path,
                        error.status_code, error)
        return JSONResponse(
            status_code=error.status_code,
            content={"error": error.code, "message": str(error)},
            headers={"WWW-Authenticate": "Session"} if error.status_code == 401 else None,
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, error: AuthError):
        log.warning("auth error on %s: %s", request.url.path, error)
        return JSONResponse(
            status_code=400,
            content={"error": "auth_failed", "message": str(error)},
        )

    app.include_router(router, prefix="/api")

    # The public website lives in the same process. API routes are matched
    # before the mount, so /api/* is unaffected.
    web_dir = Path(__file__).resolve().parent.parent / "web"
    if config.serve_web and (web_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")

    return app


app = create_app  # `uvicorn backend.main:app --factory`
