# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""HTTP API for the website and admin panel.

Auth model:
* email + password accounts (scrypt hashes), plus optional Microsoft sign-in
  with the public device-code flow (no Azure app, no redirect URI)
* opaque session cookie (HttpOnly, SameSite=Lax), only its SHA-256 is stored
* device sign-in codes are polled server-side and never reach the browser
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

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import accounts, audit, plans, user_tokens, users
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
    UpstreamError,
)
from .microsoft import AuthError, MicrosoftAuth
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


def get_microsoft(request: Request) -> MicrosoftAuth:
    return request.app.state.microsoft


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
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)
    display_name: str | None = Field(default=None, max_length=40)


class SetupIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)
    display_name: str | None = Field(default=None, max_length=40)
    setup_token: str = Field(default="", max_length=200)


class TokenAcceptIn(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


class AuthStartIn(BaseModel):
    mode: Literal["login", "link"] = "login"


class AuthStartOut(BaseModel):
    flow_id: str
    status: str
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


class UsageOut(BaseModel):
    accounts: int
    bots: int
    smart_bots: int = 0


class MeOut(BaseModel):
    id: str
    email: str | None
    display_name: str
    is_admin: bool
    has_password: bool
    created_at: int
    last_login_at: int | None
    plan: dict[str, Any]
    usage: UsageOut
    accounts: list[AccountOut]


class BotcraftFlowOut(BaseModel):
    login_id: str
    status: str
    profile: str
    verification_uri: str
    user_code: str
    message: str
    expires_at: int
    account_id: str | None
    error: str | None
    account: AccountOut | None = None


class BotStartIn(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=25565, ge=1, le=65535)
    # CONNECTION or SMART; AFK and ACTIVE are accepted as legacy aliases.
    kind: str = Field(default="CONNECTION", min_length=1, max_length=20)
    low_health_disconnect: float = Field(default=0.0, ge=0.0, le=20.0)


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
    email: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, max_length=40)
    quota_preset: str = Field(default=plans.DEFAULT_PRESET, max_length=20)
    max_accounts: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    is_admin: bool = False


class AdminUserPatch(BaseModel):
    quota_preset: str | None = Field(default=None, max_length=20)
    max_accounts: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    max_smart_bots: int | None = Field(default=None, ge=0, le=plans.MAX_LIMIT)
    is_admin: bool | None = None


class InviteInfoOut(BaseModel):
    purpose: str
    email: str | None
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


def _account_out(account: accounts.Account) -> AccountOut:
    return AccountOut(
        id=account.id,
        mc_uuid=account.mc_uuid,
        mc_name=account.mc_name,
        auth_source=account.token_source,
        reauth_required=account.reauth_required,
        created_at=account.created_at,
        last_used_at=account.last_used_at,
        mc_token_expires_at=account.mc_token_expires_at,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _me_out(service: BotService, user: users.User) -> MeOut:
    rows = accounts.list_accounts(service.db, user.id)
    plan = plans.plan_for(user)
    bots = service.user_bots(user.id)
    return MeOut(
        id=user.id,
        email=user.email,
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
        accounts=[_account_out(account) for account in rows],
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
            "capabilities": capabilities,
            "features": sorted(getattr(client, "features", set())) if client else [],
        },
        "demo_mode": config.demo_mode,
        "password_signin": True,
        "registration": config.registration_enabled,
        "microsoft_signin": bool(
            not config.demo_mode and config.microsoft_configured
        ),
        "botcraft_auth": service.botcraft_auth_available(),
        "setup_required": not users.has_active_admin(service.db),
        "password_min_length": config.password_min_length,
        "presets": plans.preset_list(),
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
    if not config.registration_enabled:
        raise Forbidden("registration is disabled; ask an admin for an invite link")
    limiter = request.app.state.limiter
    if not limiter.allow("register:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many sign-up attempts, wait a few minutes")

    user = users.register_user(
        service.db,
        config,
        email=payload.email,
        password=payload.password,
        display_name=payload.display_name,
    )
    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    log.info("new website account %s (preset %s)", user.id, user.quota_preset)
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
        email=payload.email,
        password=payload.password,
        display_name=payload.display_name,
        setup_token=payload.setup_token,
    )
    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    audit.record(
        service.db,
        actor=user,
        action="admin.setup",
        target=user,
        detail={"email": user.email},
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
        email=info["email"],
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

    user, purpose = user_tokens.accept(
        service.db, config, token, password=payload.password
    )
    with service.db.connect() as connection:
        session = _create_session(connection, user.id, request, config)
    audit.record(
        service.db,
        actor=user,
        action="auth.invite_accepted" if purpose == "invite" else "auth.password_reset",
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
    address = payload.email.strip().lower()
    if not limiter.allow("login_ip:" + _client_ip(request), config.auth_start_rate_limit) \
            or not limiter.allow("login_email:" + address, config.auth_start_rate_limit):
        raise RateLimited("too many sign-in attempts, wait a few minutes")

    user = users.authenticate(service.db, address, payload.password)
    if user is None:
        raise Unauthorized("invalid email or password")

    with service.db.connect() as connection:
        token = _create_session(connection, user.id, request, config)
    return _session_response({"ok": True, "user_id": user.id}, token, config)


@router.post("/auth/microsoft/start", response_model=AuthStartOut,
             dependencies=[Depends(require_same_origin)])
async def auth_start(
    payload: AuthStartIn,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
    microsoft: MicrosoftAuth = Depends(get_microsoft),
) -> AuthStartOut:
    if config.demo_mode:
        raise ServiceError("Microsoft sign-in is disabled in demo mode")
    if not config.microsoft_configured:
        raise ServiceError(
            "Microsoft sign-in is disabled on this server; sign in with email and password"
        )

    user = _session_user(request)
    if payload.mode == "link" and user is None:
        raise Unauthorized("sign-in required to link another account")
    if payload.mode == "link" and user is not None:
        plan = plans.plan_for(user)
        if accounts.count_accounts(service.db, user.id) >= plan.max_accounts:
            raise Conflict(f"your plan allows at most {plan.max_accounts} linked accounts")

    limiter = request.app.state.limiter
    if not limiter.allow("auth_start:" + _client_ip(request), config.auth_start_rate_limit):
        raise RateLimited("too many sign-in attempts, wait a few minutes")

    try:
        code = await microsoft.request_device_code()
    except AuthError as failure:
        raise UpstreamError(f"could not start the Microsoft sign-in: {failure}") from failure

    flow_id = "msf_" + new_token(24)
    timestamp = now()
    with service.db.connect() as connection:
        connection.execute("DELETE FROM ms_flows WHERE expires_at < ?", (timestamp - 86400,))
        connection.execute(
            "INSERT INTO ms_flows(flow_id, mode, user_id, device_code, interval_s, "
            "status, next_poll_at, created_at, expires_at) VALUES (?, ?, ?, ?, ?, "
            "'pending', 0, ?, ?)",
            (
                flow_id,
                payload.mode,
                user.id if user else None,
                code.device_code,
                code.interval,
                timestamp,
                timestamp + code.expires_in,
            ),
        )
    return AuthStartOut(
        flow_id=flow_id,
        status="pending",
        verification_uri=code.verification_uri,
        user_code=code.user_code,
        message=code.message,
        expires_in=code.expires_in,
        interval=code.interval,
    )


def _flow_row(service: BotService, flow_id: str) -> sqlite3.Row | None:
    with service.db.connect() as connection:
        return connection.execute(
            "SELECT * FROM ms_flows WHERE flow_id = ?", (flow_id,)
        ).fetchone()


def _auth_flow_out(row: sqlite3.Row) -> AuthStartOut:
    return AuthStartOut(
        flow_id=row["flow_id"],
        status=row["status"],
        interval=int(row["interval_s"] or 5),
        error=row["error"],
        account_id=row["account_id"],
    )


def _finish_flow(
    service: BotService, flow_id: str, status: str, error: str | None = None,
    *, user_id: str | None = None, account_id: str | None = None,
) -> None:
    with service.db.connect() as connection:
        if user_id is not None:
            connection.execute(
                "UPDATE ms_flows SET status = ?, error = ?, device_code = '', "
                "user_id = ?, account_id = ? WHERE flow_id = ?",
                (status, error, user_id, account_id, flow_id),
            )
        elif account_id is not None:
            connection.execute(
                "UPDATE ms_flows SET status = ?, error = ?, device_code = '', "
                "account_id = ? WHERE flow_id = ?",
                (status, error, account_id, flow_id),
            )
        else:
            connection.execute(
                "UPDATE ms_flows SET status = ?, error = ?, device_code = '' "
                "WHERE flow_id = ?",
                (status, error, flow_id),
            )


@router.get("/auth/microsoft/{flow_id}", response_model=AuthStartOut)
async def auth_poll(
    flow_id: str,
    request: Request,
    response: Response,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
    microsoft: MicrosoftAuth = Depends(get_microsoft),
) -> AuthStartOut:
    if config.demo_mode or not config.microsoft_configured:
        raise NotFound("not found")

    row = _flow_row(service, flow_id)
    if row is None:
        raise NotFound("sign-in not found")
    user = _session_user(request)
    if row["mode"] == "link" and (user is None or user.id != row["user_id"]):
        raise NotFound("sign-in not found")
    if row["status"] != "pending":
        return _auth_flow_out(row)

    timestamp = now()
    if int(row["expires_at"]) <= timestamp:
        _finish_flow(service, flow_id, "error", "the Microsoft sign-in code expired; start again")
        return _auth_flow_out(_flow_row(service, flow_id))

    if timestamp < int(row["next_poll_at"]):
        return _auth_flow_out(row)

    with service.db.connect() as connection:
        connection.execute(
            "UPDATE ms_flows SET next_poll_at = ? WHERE flow_id = ?",
            (timestamp + max(1, int(row["interval_s"] or 5)), flow_id),
        )

    try:
        msa = await microsoft.poll_device_code(row["device_code"])
    except AuthError as failure:
        log.info("Microsoft sign-in failed: %s", failure)
        _finish_flow(service, flow_id, "error", str(failure))
        return _auth_flow_out(_flow_row(service, flow_id))
    if msa is None:
        return _auth_flow_out(row)

    try:
        if row["mode"] == "link":
            owner = users.get_user(service.db, row["user_id"])
            account_id = await accounts.complete_link(
                service.db,
                service.box,
                microsoft,
                row["user_id"],
                msa,
                max_accounts=plans.plan_for(owner).max_accounts,
            )
            _finish_flow(service, flow_id, "complete", account_id=account_id)
            service.accounts_changed(row["user_id"])
            return _auth_flow_out(_flow_row(service, flow_id))

        user_id, account_id, _ = await accounts.complete_login(
            service.db, service.box, microsoft, msa, default_preset=config.default_preset
        )
        with service.db.connect() as connection:
            session_token = _create_session(connection, user_id, request, config)
        _finish_flow(service, flow_id, "complete", user_id=user_id, account_id=account_id)
        _session_cookie(response, session_token, config)
        log.info("Microsoft sign-in completed for %s", user_id)
    except ServiceError as failure:
        _finish_flow(service, flow_id, "error", str(failure))
    except AuthError as failure:
        log.warning("Microsoft sign-in failed: %s", failure)
        _finish_flow(service, flow_id, "error", str(failure))
    except Exception:
        log.exception("Microsoft sign-in flow failed")
        _finish_flow(service, flow_id, "error", "the sign-in failed; start again")
    return _auth_flow_out(_flow_row(service, flow_id))


@router.delete("/auth/microsoft/{flow_id}", status_code=204,
               dependencies=[Depends(require_same_origin)])
async def auth_cancel(
    flow_id: str,
    request: Request,
    service: BotService = Depends(get_service),
    config: Config = Depends(get_config),
) -> Response:
    if config.demo_mode or not config.microsoft_configured:
        raise NotFound("not found")
    user = _session_user(request)
    row = _flow_row(service, flow_id)
    if row is None:
        raise NotFound("sign-in not found")
    if row["mode"] == "link" and (user is None or user.id != row["user_id"]):
        raise NotFound("sign-in not found")
    with service.db.connect() as connection:
        connection.execute("DELETE FROM ms_flows WHERE flow_id = ?", (flow_id,))
    return Response(status_code=204)


class DemoLoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    preset: str | None = Field(default=None, max_length=20)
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
    slug, accounts_limit, bots_limit, smart_limit = plans.resolve_limits(
        payload.preset or config.default_preset
    )
    admin_flag = 1 if payload.is_admin else 0
    with service.db.connect() as connection:
        row = connection.execute(
            "SELECT user_id FROM demo_users WHERE username_key = ?", (key,)
        ).fetchone()
        if row is None:
            user_id = "usr_" + secrets.token_hex(12)
            timestamp = now()
            connection.execute(
                "INSERT INTO users(id, display_name, status, quota_preset, max_accounts, "
                "max_bots, max_smart_bots, is_admin, created_at, last_login_at) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id, username, slug, accounts_limit, bots_limit, smart_limit,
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
                "UPDATE users SET last_login_at = ?, status = 'active', quota_preset = ?, "
                "max_accounts = ?, max_bots = ?, max_smart_bots = ?, is_admin = ? WHERE id = ?",
                (
                    now(), slug, accounts_limit, bots_limit, smart_limit, admin_flag, user_id,
                ),
            )
        session_token = _create_session(connection, user_id, request, config)

    response = JSONResponse(
        {"ok": True, "user_id": user_id, "preset": slug, "is_admin": bool(payload.is_admin)}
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
    return Response(status_code=204)


@router.post("/accounts/botcraft/start", response_model=BotcraftFlowOut, status_code=201,
             dependencies=[Depends(require_same_origin)])
async def start_botcraft_login(
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> BotcraftFlowOut:
    flow = await service.start_botcraft_login(user)
    return BotcraftFlowOut(**flow)


@router.get("/accounts/botcraft/{login_id}", response_model=BotcraftFlowOut)
async def get_botcraft_login(
    login_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> BotcraftFlowOut:
    flow = await service.get_botcraft_login(user.id, login_id)
    account = None
    if flow.get("account_id"):
        try:
            account = _account_out(accounts.get_account(service.db, flow["account_id"], user.id))
        except NotFound:
            account = None
    return BotcraftFlowOut(**flow, account=account)


@router.delete("/accounts/botcraft/{login_id}", status_code=204,
               dependencies=[Depends(require_same_origin)])
async def cancel_botcraft_login(
    login_id: str,
    user: users.User = Depends(current_user),
    service: BotService = Depends(get_service),
) -> Response:
    await service.cancel_botcraft_login(user.id, login_id)
    return Response(status_code=204)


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
        raise Conflict(f"your plan allows at most {plan.max_accounts} linked accounts")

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
    return service.admin_overview()


def _admin_user_out(user: users.User) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "status": user.status,
        "quota_preset": user.quota_preset,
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
        config,
        email=payload.email,
        display_name=payload.display_name,
        preset=payload.quota_preset,
        max_accounts=payload.max_accounts,
        max_bots=payload.max_bots,
        max_smart_bots=payload.max_smart_bots,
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
            "quota_preset": target.quota_preset,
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
        quota_preset=payload.quota_preset,
        max_accounts=payload.max_accounts,
        max_bots=payload.max_bots,
        max_smart_bots=payload.max_smart_bots,
        is_admin=payload.is_admin,
    )
    changes: dict[str, Any] = {}
    for name in ("quota_preset", "max_accounts", "max_bots", "max_smart_bots", "is_admin"):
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
