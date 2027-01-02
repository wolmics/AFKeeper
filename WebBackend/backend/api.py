# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""HTTP API for the website and admin panel.

Auth model:
* user name + password accounts (scrypt hashes) from public sign-up or an invite
* Microsoft sign-in only links a Minecraft account to the signed-in user:
  browser Authorization Code + PKCE for an approved app, or the legacy Botcraft
  public device-code fallback behind an explicit private-hosting flag
* Minecraft accounts, their instances and chat are visible to their owner only;
  admins get users, limits and counts
* opaque session cookie (HttpOnly, SameSite=Lax), only its SHA-256 is stored
* OAuth state and binder values are stored as hashes; PKCE verifiers and
  legacy device codes are encrypted and consumed atomically
* state-changing requests are checked against an Origin allowlist
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import uuid
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import accounts, audit, plans, registration, user_tokens, users, versions
from .auth_service import (
    MS_BINDER_COOKIE,
    MS_BINDER_PATH,
    AuthService,
)
from .botserver import BotServerClient
from .config import Config
from .db import Database, now
from .errors import (
    Conflict,
    Forbidden,
    NotFound,
    RateLimited,
    ReauthRequired,
    ServiceError,
    Unauthorized,
)
from .security import DUMMY_PASSWORD_HASH, new_token, token_hash, verify_password
from .service import BotService

log = logging.getLogger(__name__)

SESSION_COOKIE = "bs_session"

router = APIRouter()


# -- dependencies ---------------------------------------------------------


def get_service(request: Request) -> BotService:
    return request.app.state.service


def get_config(request: Request) -> Config:
    return request.app.state.config


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_auth(request: Request) -> AuthService:
    return request.app.state.auth


def _session_user(request: Request) -> users.User | None:
    """Resolve the session cookie without raising."""
    service: BotService = request.app.state.service
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None

    digest = token_hash(token)
    with service.db.connect() as connection:
        row = connection.execute(
            "SELECT s.expires_at, s.last_seen_at, u.* "
            "FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ?",
            (digest,),
        ).fetchone()
        if row is None:
            return None
        timestamp = now()
        if int(row["expires_at"]) <= timestamp:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
            return None
        if row["status"] != "active":
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
            return None
        if timestamp - int(row["last_seen_at"]) > 300:
            connection.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (timestamp, digest),
            )
    return users.from_row(row)


def current_user(request: Request) -> users.User:
    user = _session_user(request)
    if user is None:
        raise Unauthorized("sign-in required")
    return user


def current_admin(user: users.User = Depends(current_user)) -> users.User:
    if not user.is_admin:
        raise Forbidden("admin access required")
    return user


def require_same_origin(request: Request) -> None:
    """CSRF defence for cookie-authenticated writes.

    Browsers always attach Origin to fetch()/form POSTs; non-browser clients
    (the tests, curl) may omit it, and they cannot be tricked into sending a
    victim's cookie in the first place.
    """
    origin = request.headers.get("origin")
    if not origin:
        return
    config: Config = request.app.state.config
    if origin.rstrip("/") not in config.origin_list():
        raise Forbidden("origin is not allowed")


# -- models ---------------------------------------------------------------


class RegisterIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class SetupIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)
    setup_token: str = Field(default="", max_length=200)


class TokenAcceptIn(BaseModel):
    # Only used when the user has no name yet.
    username: str | None = Field(default=None, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


class AuthStartIn(BaseModel):
    mode: Literal["link"] = "link"


class AuthStartOut(BaseModel):
    flow_id: str
    mode: str = "link"
    auth_mode: str = ""
    status: str
    authorization_url: str = ""
    verification_uri: str = ""
    user_code: str = ""
    message: str = ""
    expires_in: int = 0
    interval: int = 5
    error: str | None = None
    account_id: str | None = None


class AccountOut(BaseModel):
    id: str
    mc_uuid: str
    mc_name: str
    auth_source: str
    reauth_required: bool
    created_at: int
    last_used_at: int | None
    mc_token_expires_at: int
    # Settings of the newest bot of this account; only filled in by /me.
    last_run: dict[str, Any] | None = None


class ChatLineOut(BaseModel):
    id: int
    at: int
    account_id: str
    # host:port of the instance that saw it.
    server: str
    sender: str
    message: str
    system: bool


class UsageOut(BaseModel):
    accounts: int
    bots: int
    smart_bots: int = 0


class MeOut(BaseModel):
    id: str
    username: str | None
    display_name: str
    is_admin: bool
    has_password: bool
    created_at: int
    last_login_at: int | None
    plan: dict[str, Any]
    usage: UsageOut
    accounts: list[AccountOut]


class BotStartIn(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=25565, ge=1, le=65535)
    # CONNECTION or SMART; AFK and ACTIVE are accepted as legacy aliases.
    kind: str = Field(default="CONNECTION", min_length=1, max_length=20)
    low_health_disconnect: float = Field(default=0.0, ge=0.0, le=20.0)
    # Exact Minecraft version; omitted means the server's default.
    mc_version: str | None = Field(default=None, max_length=20)


class CommandIn(BaseModel):
    action: Literal["follow", "unfollow", "goto", "say", "cancel"]
    player: str | None = Field(default=None, max_length=32)
    x: float | None = None
    y: float | None = None
    z: float | None = None
    message: str | None = Field(default=None, max_length=240)


class BotOut(BaseModel):
    bot_id: str
    account_id: str
    kind: str
    mc_version: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    host: str
    port: int
    state: str
    name: str | None
    health: float | None
    pos: list[float] | None
    following: bool
    low_health_disconnect: float
    error: str | None
    created_at: int


class AdminUserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    max_accounts: int = Field(ge=0, le=plans.MAX_LIMIT)
    max_bots: int = Field(ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int = Field(ge=0, le=plans.MAX_LIMIT)
    is_admin: bool = False


class AdminRegistrationIn(BaseModel):
    enabled: bool
    max_accounts: int = Field(ge=0, le=plans.MAX_LIMIT)
    max_bots: int = Field(ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int = Field(ge=0, le=plans.MAX_LIMIT)


class AdminUserPatch(BaseModel):
    max_accounts: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    is_admin: bool | None = None


class InviteInfoOut(BaseModel):
    purpose: str
    username: str | None
    display_name: str
    expires_at: int


# -- helpers --------------------------------------------------------------


def _create_session(
    connection: sqlite3.Connection, user_id: str, request: Request, config: Config
) -> str:
    timestamp = now()
    token = new_token(32)
    connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (timestamp,))
    connection.execute(
        "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, "
        "last_seen_at, user_agent, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            token_hash(token),
            user_id,
            timestamp,
            timestamp + config.session_ttl_days * 86400,
            timestamp,
            request.headers.get("user-agent", "")[:300],
            _client_ip(request),
        ),
    )
    return token


def _session_cookie(response: Response, token: str, config: Config) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=config.session_ttl_days * 86400,
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
    )


def _clear_cookie(response: Response, name: str, config: Config, path: str = "/") -> None:
    response.delete_cookie(name, path=path, secure=config.cookie_secure, httponly=True)


def _account_out(
    account: accounts.Account, last_run: dict[str, Any] | None = None
) -> AccountOut:
    return AccountOut(
        id=account.id,
        mc_uuid=account.mc_uuid,
        mc_name=account.mc_name,
        auth_source=account.token_source,
        reauth_required=account.reauth_required,
        created_at=account.created_at,
        last_used_at=account.last_used_at,
        mc_token_expires_at=account.mc_token_expires_at,
        last_run=last_run,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _me_out(service: BotService, user: users.User) -> MeOut:
    rows = accounts.list_accounts(service.db, user.id)
    plan = plans.plan_for(user)
    bots = service.user_bots(user.id)
    last_runs = service.last_runs(user.id)
    return MeOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_admin=user.is_admin,
        has_password=user.has_password,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        plan=plan.as_dict(),
        usage=UsageOut(
            accounts=len(rows),
            bots=len(bots),
            smart_bots=sum(1 for bot in bots if bot["kind"] == plans.KIND_SMART),
        ),
        accounts=[_account_out(account, last_runs.get(account.id)) for account in rows],
    )


def _session_response(payload: dict[str, Any], token: str, config: Config) -> JSONResponse:
    response = JSONResponse(payload, status_code=200)
    _session_cookie(response, token, config)
    response.headers["Cache-Control"] = "no-store"
    return response


# -- health ---------------------------------------------------------------


@router.get("/health")
async def health(
    request: Request, config: Config = Depends(get_config)
) -> dict[str, Any]:
    service: BotService = request.app.state.service
    client: BotServerClient | None = service.bots
    connected = bool(client and client.connected)
    ms_ready = bool(not config.demo_mode and config.microsoft_configured)
    capabilities: list[str] = []
    if connected and client is not None:
        caps_by_kind = getattr(client, "capabilities", None)
        if isinstance(caps_by_kind, dict):
            capabilities = sorted({
                str(item)
                for caps in caps_by_kind.values()
                if isinstance(caps, list)
                for item in caps
            })
    return {
        "status": "ok",
        "time": now(),
        "bot_server": {
            "connected": connected,
            "bots": len(client.snapshot) if connected and client else 0,
            "mc_version": (getattr(client, "mc_version", "") or None)
            if connected and client else None,
            "mc_versions": service.server_mc_versions() if connected else [],
            "version_support": versions.describe(
                service.server_mc_versions() if connected else []
            ),
            "capabilities": capabilities,
            "features": sorted(getattr(client, "features", set())) if client else [],
        },
        "demo_mode": config.demo_mode,
        "password_signin": True,
        "registration": registration.load(service.db, config).enabled,
        "microsoft_auth": ms_ready,
        "microsoft_auth_mode": config.auth_mode if ms_ready else None,
        "microsoft_legacy": bool(ms_ready and config.auth_mode == "device"),
        # Without a setup token the form could never succeed.
        "setup_required": bool(config.admin_setup_token)
        and not users.has_active_admin(service.db),
        "password_min_length": config.password_min_length,
        "invite_ttl_hours": config.invite_ttl_hours,
    }


# -- auth -----------------------------------------------------------------


@router.post("/auth/register", dependencies=[Depends(require_same_origin)])
async def register(
    payload: RegisterIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    limiter = request.app.state.limiter
    if not limiter.allow("register:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many sign-up attempts, wait a few minutes")

    user = users.register_user(
        service.db,
        config,
        username=payload.username,
        password=payload.password,
    )
    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    log.info("new website account %s", user.id)
    return _session_response({"ok": True, "user_id": user.id}, token, config)


@router.post("/auth/setup", dependencies=[Depends(require_same_origin)])
async def setup_first_admin(
    payload: SetupIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    """Create the first admin. Needs ADMIN_SETUP_TOKEN and no active admin."""
    limiter = request.app.state.limiter
    if not limiter.allow("setup:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many setup attempts, wait a few minutes")

    user = users.setup_admin(
        service.db,
        config,
        username=payload.username,
        password=payload.password,
        setup_token=payload.setup_token,
    )
    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    audit.record(
        service.db,
        actor=user,
        action="admin.setup",
        target=user,
    )
    log.info("first admin created: %s", user.id)
    return _session_response({"ok": True, "user_id": user.id}, token, config)


@router.get("/auth/invites/{token}", response_model=InviteInfoOut)
async def invite_info(
    token: str, service: BotService = Depends(get_service)
) -> InviteInfoOut:
    info = user_tokens.inspect(service.db, token)
    if info is None:
        raise NotFound("this link is invalid or has expired")
    return InviteInfoOut(
        purpose=info["purpose"],
        username=info["username"],
        display_name=info["display_name"],
        expires_at=info["expires_at"],
    )


@router.post("/auth/invites/{token}", dependencies=[Depends(require_same_origin)])
async def accept_invite(
    token: str,
    payload: TokenAcceptIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    limiter = request.app.state.limiter
    if not limiter.allow("invite:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many attempts, wait a few minutes")

    info = user_tokens.inspect(service.db, token)
    linked: list[accounts.Account] = []
    if info is not None and info["purpose"] != "admin":
        # Accepting removes the linked accounts, so stop what uses them first.
        users.validate_password(payload.password, config)
        linked = accounts.list_accounts(service.db, info["user_id"])
        await service.stop_user_bots(info["user_id"], reason="the password was reset")
    user, purpose = user_tokens.accept(
        service.db, config, token, password=payload.password, username=payload.username
    )
    for account in linked:
        service.forget_chat(account.id)
    with service.db.connect() as connection:
        session = _create_session(connection, user.id, request, config)
    audit.record(
        service.db,
        actor=user,
        action={
            "invite": "auth.invite_accepted",
            "admin": "auth.admin_link_accepted",
        }.get(purpose, "auth.password_reset"),
        target=user,
    )
    log.info("%s completed for %s", purpose, user.id)
    return _session_response(
        {"ok": True, "user_id": user.id, "purpose": purpose}, session, config
    )


@router.post("/auth/login", dependencies=[Depends(require_same_origin)])
async def login(
    payload: LoginIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    limiter = request.app.state.limiter
    name = payload.username.strip().lower()
    # User names are easy to guess, so failures are counted too: a few from one
    # address, and more in total, so one stranger cannot lock the owner out.
    by_address = f"login_fail:{_client_ip(request)}:{name}"
    by_name = "login_fail:" + name
    if not limiter.allow("login_ip:" + _client_ip(request), config.auth_start_rate_limit) \
            or limiter.count(by_address) >= config.login_failure_limit \
            or limiter.count(by_name) >= config.login_failure_limit * 5:
        raise RateLimited("too many sign-in attempts, wait a few minutes")

    user = users.authenticate(service.db, name, payload.password)
    if user is None:
        limiter.hit(by_address)
        limiter.hit(by_name)
        raise Unauthorized("wrong user name or password")
    limiter.clear(by_address)

    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    return _session_response({"ok": True, "user_id": user.id}, token, config)


@router.post("/auth/microsoft/start", response_model=AuthStartOut,
             dependencies=[Depends(require_same_origin)])
async def auth_start(
    payload: AuthStartIn,
    request: Request,
    response: Response,
    user: users.User = Depends(current_user),
    config: Config = Depends(get_config),
    auth: AuthService = Depends(get_auth),
) -> AuthStartOut:
    """Link a Minecraft account to the signed-in user. Not a website login."""
    limiter = request.app.state.limiter
    if not limiter.allow("auth_start:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many sign-in attempts, wait a few minutes")
    flow, binder = await auth.start(user)
    if binder:
        response.set_cookie(
            MS_BINDER_COOKIE,
            binder,
            # Device codes outlive MS_FLOW_TTL_S; the cookie must last as long
            # as the flow or polling fails halfway through.
            max_age=max(config.ms_flow_ttl_s, int(flow["expires_in"])),
            httponly=True,
            secure=config.cookie_secure,
            samesite="lax",
            path=MS_BINDER_PATH,
        )
    return AuthStartOut(**flow)


def _frontend_base(config: Config) -> str:
    return (config.frontend_url or config.public_url).rstrip("/")


@router.get("/auth/microsoft/callback")
async def auth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
    config: Config = Depends(get_config),
    auth: AuthService = Depends(get_auth),
) -> RedirectResponse:
    """Finish browser Authorization Code + PKCE sign-in and return to the app."""
    if config.demo_mode or not config.microsoft_configured:
        raise NotFound("not found")
    result = await auth.callback(
        state=state,
        code=code,
        error=error,
        binder=request.cookies.get(MS_BINDER_COOKIE, ""),
        user=_session_user(request),
    )
    base = _frontend_base(config)
    target = (
        f"{base}/?ms_flow={quote(result.flow_id, safe='')}"
        if result.flow_id
        else f"{base}/?ms_auth_error=invalid"
    )
    redirect = RedirectResponse(target, status_code=303)
    _clear_cookie(redirect, MS_BINDER_COOKIE, config, path=MS_BINDER_PATH)
    return redirect


@router.get("/auth/microsoft/{flow_id}", response_model=AuthStartOut)
async def auth_poll(
    flow_id: str,
    request: Request,
    response: Response,
    config: Config = Depends(get_config),
    auth: AuthService = Depends(get_auth),
) -> AuthStartOut:
    if config.demo_mode or not config.microsoft_configured:
        raise NotFound("not found")
    result = await auth.poll(
        flow_id,
        _session_user(request),
        request.cookies.get(MS_BINDER_COOKIE, ""),
    )
    if result.flow["status"] in {"complete", "error", "expired", "cancelled"}:
        _clear_cookie(response, MS_BINDER_COOKIE, config, path=MS_BINDER_PATH)
    return AuthStartOut(**result.flow)


@router.delete("/auth/microsoft/{flow_id}", status_code=204,
               dependencies=[Depends(require_same_origin)])
async def auth_cancel(
    flow_id: str,
    request: Request,
    config: Config = Depends(get_config),
    auth: AuthService = Depends(get_auth),
) -> Response:
    if config.demo_mode or not config.microsoft_configured:
        raise NotFound("not found")
    auth.cancel(
        flow_id,
        _session_user(request),
        request.cookies.get(MS_BINDER_COOKIE, ""),
    )
    response = Response(status_code=204)
    _clear_cookie(response, MS_BINDER_COOKIE, config, path=MS_BINDER_PATH)
    return response


class DemoLoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    max_accounts: int = Field(default=plans.ADMIN_LIMITS[0], ge=0, le=plans.MAX_LIMIT)
    max_bots: int = Field(default=plans.ADMIN_LIMITS[1], ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int = Field(default=plans.ADMIN_LIMITS[2], ge=0, le=plans.MAX_LIMIT)
    is_admin: bool = False


@router.post("/auth/demo", dependencies=[Depends(require_same_origin)])
async def demo_login(
    payload: DemoLoginIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    if not config.demo_mode:
        raise NotFound("not found")

    username = payload.username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", username):
        raise ServiceError("username may only contain letters, digits, '.', '_' and '-'")

    limiter = request.app.state.limiter
    if not limiter.allow("demo_auth:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many sign-in attempts, wait a few minutes")

    key = username.lower()
    limits = (payload.max_accounts, payload.max_bots, payload.max_smart_bots)
    plans.validate_limits(*limits)
    admin_flag = 1 if payload.is_admin else 0
    with service.db.connect() as connection:
        row = connection.execute(
            "SELECT user_id FROM demo_users WHERE username_key = ?", (key,)
        ).fetchone()
        if row is None:
            user_id = "usr_" + secrets.token_hex(12)
            timestamp = now()
            connection.execute(
                "INSERT INTO users(id, display_name, status, max_accounts, "
                "max_bots, max_smart_bots, is_admin, created_at, last_login_at) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?)",
                (
                    user_id, username, *limits,
                    admin_flag, timestamp, timestamp,
                ),
            )
            connection.execute(
                "INSERT INTO demo_users(username_key, username, user_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (key, username, user_id, timestamp),
            )
        else:
            user_id = row["user_id"]
            connection.execute(
                "UPDATE users SET last_login_at = ?, status = 'active', "
                "max_accounts = ?, max_bots = ?, max_smart_bots = ?, is_admin = ? WHERE id = ?",
                (
                    now(), *limits, admin_flag, user_id,
                ),
            )
        session_token = _create_session(connection, user_id, request, config)

    response = JSONResponse(
        {"ok": True, "user_id": user_id, "is_admin": bool(payload.is_admin)}
    )
    _session_cookie(response, session_token, config)
    return response


@router.post("/auth/logout", dependencies=[Depends(require_same_origin)])
async def logout(
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        with service.db.connect() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),)
            )
    response = JSONResponse({"ok": True})
    _clear_cookie(response, SESSION_COOKIE, config)
    return response


@router.post("/auth/password", dependencies=[Depends(require_same_origin)])
async def change_password(
    payload: PasswordChangeIn,
    request: Request,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    """Change the password of a password account and rotate its session."""
    limiter = request.app.state.limiter
    limit = config.password_change_rate_limit
    if not limiter.allow("password_user:" + user.id, limit) \
            or not limiter.allow("password_ip:" + _client_ip(request), limit):
        raise RateLimited("too many password attempts, wait a few minutes")

    users.change_password(
        service.db,
        config,
        user.id,
        current_password=payload.current_password,
        new_password=payload.new_password,
    )
    # All old sessions were revoked; give this browser a fresh cookie.
    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    log.info("password changed for %s", user.id)
    return _session_response({"ok": True}, token, config)


# -- me / accounts --------------------------------------------------------


@router.get("/me", response_model=MeOut)
async def me(
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> MeOut:
    return _me_out(service, user)


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> list[AccountOut]:
    return [_account_out(account) for account in accounts.list_accounts(service.db, user.id)]


@router.delete("/accounts/{account_id}", status_code=204,
               dependencies=[Depends(require_same_origin)])
async def remove_account(
    account_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> Response:
    accounts.delete_account(service.db, user.id, account_id)
    service.forget_chat(account_id)
    return Response(status_code=204)


@router.get("/accounts/{account_id}/chat", response_model=list[ChatLineOut])
async def account_chat(
    account_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> list[ChatLineOut]:
    """Recent chat seen by this account's bots, oldest first. Not persisted."""
    accounts.get_account(service.db, account_id, user.id)
    return [ChatLineOut(**line) for line in service.chat_history(account_id)]


class DemoAccountIn(BaseModel):
    name: str | None = Field(default=None, max_length=16)


@router.post("/accounts/demo", response_model=AccountOut, status_code=201,
             dependencies=[Depends(require_same_origin)])
async def create_demo_account(
    payload: DemoAccountIn,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> AccountOut:
    if not config.demo_mode:
        raise NotFound("not found")

    plan = plans.plan_for(user)
    if accounts.count_accounts(service.db, user.id) >= plan.max_accounts:
        raise Conflict(f"you can have at most {plan.max_accounts} linked accounts")

    name = (payload.name or "").strip() or "Demo" + secrets.token_hex(2)
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", name):
        raise ServiceError("name must be 3-16 letters, digits or underscores")

    account_id = "acc_" + secrets.token_hex(12)
    timestamp = now()
    with service.db.connect() as connection:
        connection.execute(
            "INSERT INTO accounts(id, user_id, mc_uuid, mc_name, refresh_token, "
            "token_source, mc_token, mc_token_expires_at, created_at, updated_at, "
            "last_used_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account_id,
                user.id,
                uuid.uuid4().hex,
                name,
                service.box.seal("demo", account_id),
                accounts.DEMO_TOKEN_SOURCE,
                service.box.seal("demo", account_id),
                timestamp + 365 * 86400,
                timestamp,
                timestamp,
                timestamp,
            ),
        )
    return _account_out(accounts.get_account(service.db, account_id, user.id))


# -- bots -----------------------------------------------------------------


@router.get("/bots", response_model=list[BotOut])
async def list_bots(
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> list[BotOut]:
    return [BotOut(**bot) for bot in service.user_bots(user.id)]


@router.post("/bots", response_model=BotOut, status_code=201,
             dependencies=[Depends(require_same_origin)])
async def start_bot(
    payload: BotStartIn,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> BotOut:
    host = payload.host.strip()
    if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_" for ch in host):
        raise ServiceError("host must be a hostname or IPv4 address")
    return BotOut(
        **await service.start_bot(
            user,
            payload.account_id,
            host,
            payload.port,
            payload.kind,
            payload.low_health_disconnect,
            payload.mc_version,
        )
    )


@router.get("/bots/{bot_id}", response_model=BotOut)
async def get_bot(
    bot_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> BotOut:
    return BotOut(**service.get_bot(user.id, bot_id))


@router.delete("/bots/{bot_id}", status_code=204,
               dependencies=[Depends(require_same_origin)])
async def stop_bot(
    bot_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> Response:
    await service.stop_bot(user.id, bot_id)
    return Response(status_code=204)


@router.post("/bots/{bot_id}/commands", status_code=204,
             dependencies=[Depends(require_same_origin)])
async def send_command(
    bot_id: str,
    payload: CommandIn,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> Response:
    await service.send_command(
        user, bot_id, payload.model_dump(exclude_none=True)
    )
    return Response(status_code=204)


# -- admin ----------------------------------------------------------------


@router.get("/admin/overview")
async def admin_overview(
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    return {
        **service.admin_overview(),
        "registration": registration.load(service.db, service.config).as_dict(),
    }


@router.post("/admin/registration", dependencies=[Depends(require_same_origin)])
async def admin_set_registration(
    payload: AdminRegistrationIn,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    """Open or close public sign-up and set the limits new users get."""
    before = registration.load(service.db, service.config).as_dict()
    after = registration.save(service.db, **payload.model_dump()).as_dict()
    changes = {
        name: {"from": before[name], "to": value}
        for name, value in after.items()
        if before[name] != value
    }
    if changes:
        audit.record(service.db, actor=admin, action="registration.update", detail=changes)
    return {"registration": after}


def _admin_user_out(user: users.User) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "status": user.status,
        "max_accounts": user.max_accounts,
        "max_bots": user.max_bots,
        "max_smart_bots": user.max_smart_bots,
        "is_admin": user.is_admin,
        "has_password": user.has_password,
        "created_at": user.created_at,
        "last_login_at": user.last_login_at,
    }


def _link_response(
    config: Config, kind: str, token: str, expires_at: int
) -> dict[str, Any]:
    base = (config.frontend_url or config.public_url).rstrip("/")
    param = "invite" if kind == "invite" else "reset"
    return {
        "url": f"{base}/?{param}={token}",
        "expires_at": expires_at,
        "purpose": kind,
    }


@router.post("/admin/users", status_code=201, dependencies=[Depends(require_same_origin)])
async def admin_create_user(
    payload: AdminUserCreate,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> dict[str, Any]:
    target = users.create_invited_user(
        service.db,
        username=payload.username,
        limits=(payload.max_accounts, payload.max_bots, payload.max_smart_bots),
        is_admin=payload.is_admin,
    )
    token, expires_at = user_tokens.create_invite(
        service.db, config, target, created_by=admin.id
    )
    audit.record(
        service.db,
        actor=admin,
        action="user.create",
        target=target,
        detail={
            "max_accounts": target.max_accounts,
            "max_bots": target.max_bots,
            "max_smart_bots": target.max_smart_bots,
            "is_admin": target.is_admin,
            "invite_expires_at": expires_at,
        },
    )
    log.info("admin %s created user %s", admin.id, target.id)
    return {
        **_link_response(config, "invite", token, expires_at),
        "user": _admin_user_out(target),
    }


@router.patch("/admin/users/{user_id}", dependencies=[Depends(require_same_origin)])
async def admin_update_user(
    user_id: str,
    payload: AdminUserPatch,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    if not payload.model_dump(exclude_none=True):
        raise ServiceError("provide at least one field to change")
    if payload.is_admin is False and user_id == admin.id:
        raise Forbidden("you cannot remove your own admin access")
    before = users.get_user(service.db, user_id)
    target = users.update_user(
        service.db,
        user_id,
        max_accounts=payload.max_accounts,
        max_bots=payload.max_bots,
        max_smart_bots=payload.max_smart_bots,
        is_admin=payload.is_admin,
    )
    changes: dict[str, Any] = {}
    for name in ("max_accounts", "max_bots", "max_smart_bots", "is_admin"):
        old_value = getattr(before, name)
        new_value = getattr(target, name)
        if old_value != new_value:
            changes[name] = {"from": old_value, "to": new_value}
    if changes:
        audit.record(
            service.db, actor=admin, action="user.update", target=target, detail=changes
        )
    return {"user": _admin_user_out(target)}


@router.post("/admin/users/{user_id}/disable", dependencies=[Depends(require_same_origin)])
async def admin_disable_user(
    user_id: str,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    if user_id == admin.id:
        raise Forbidden("you cannot disable your own account")
    target = users.disable_user(service.db, admin, user_id)
    stopped = await service.stop_user_bots(
        target.id, reason="account disabled by an admin"
    )
    audit.record(
        service.db,
        actor=admin,
        action="user.disable",
        target=target,
        detail={"bots_stopped": stopped},
    )
    log.info("admin %s disabled user %s (stopped %d bots)", admin.id, target.id, stopped)
    return {"user": _admin_user_out(target), "bots_stopped": stopped}


@router.post("/admin/users/{user_id}/enable", dependencies=[Depends(require_same_origin)])
async def admin_enable_user(
    user_id: str,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    target = users.enable_user(service.db, user_id)
    audit.record(
        service.db,
        actor=admin,
        action="user.enable",
        target=target,
        detail={"status": target.status},
    )
    return {"user": _admin_user_out(target)}


@router.post(
    "/admin/users/{user_id}/reset-password", dependencies=[Depends(require_same_origin)]
)
async def admin_reset_password(
    user_id: str,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> dict[str, Any]:
    target = users.get_user(service.db, user_id)
    if target.id == admin.id:
        raise Forbidden("use Settings to change your own password")
    token, expires_at = user_tokens.create_reset(
        service.db, config, target, created_by=admin.id
    )
    audit.record(
        service.db,
        actor=admin,
        action="user.reset_password",
        target=target,
        detail={"expires_at": expires_at},
    )
    return _link_response(config, "reset", token, expires_at)


@router.post("/admin/users/{user_id}/invite", dependencies=[Depends(require_same_origin)])
async def admin_new_invite(
    user_id: str,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> dict[str, Any]:
    target = users.get_user(service.db, user_id)
    token, expires_at = user_tokens.create_invite(
        service.db, config, target, created_by=admin.id
    )
    audit.record(
        service.db,
        actor=admin,
        action="user.invite",
        target=target,
        detail={"expires_at": expires_at},
    )
    return _link_response(config, "invite", token, expires_at)


@router.post(
    "/admin/users/{user_id}/revoke-sessions", dependencies=[Depends(require_same_origin)]
)
async def admin_revoke_sessions(
    user_id: str,
    admin: users.User = Depends(current_admin),
    service: BotService = Depends(get_service),
) -> dict[str, Any]:
    target = users.get_user(service.db, user_id)
    revoked = users.revoke_sessions(service.db, user_id)
    audit.record(
        service.db,
        actor=admin,
        action="user.revoke_sessions",
        target=target,
        detail={"sessions_revoked": revoked},
    )
    return {"ok": True, "sessions_revoked": revoked}


# -- events ---------------------------------------------------------------


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


@router.get("/events")
async def events(
    request: Request,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> StreamingResponse:
    async def stream():
        queue = service.subscribe()
        try:
            yield "retry: 3000\n\n"
            yield _sse("snapshot", {"bots": service.user_bots(user.id)})
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
                    continue
                if item.get("user_id") != user.id:
                    continue
                item.pop("user_id", None)
                yield _sse("bot", item)
                if await request.is_disconnected():
                    break
        finally:
            service.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
