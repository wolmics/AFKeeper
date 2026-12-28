# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Runtime configuration, loaded once from environment variables."""

from __future__ import annotations

import base64
import binascii
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from . import plans

# Botcraft's public client id; the same value Minecraft's launcher uses. It is
# only accepted for the legacy private device-code fallback behind an explicit
# warning flag.
BOTCRAFT_CLIENT_ID = "a0ad834d-e78a-4881-87f6-390aa0f4b283"


MC_VERSION_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}")


class ConfigError(RuntimeError):
    """Raised when the environment is not usable; the message says how to fix it."""


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from error


def _split(value: str) -> tuple[str, ...]:
    return tuple(part.strip().rstrip("/") for part in value.split(",") if part.strip())


def parse_encryption_key(raw: str) -> bytes:
    """Accept 32 bytes as base64 or hex; explain how to generate a key on failure."""
    value = raw.strip()
    candidates = []
    try:
        candidates.append(base64.b64decode(value, validate=True))
    except (binascii.Error, ValueError):
        pass
    try:
        candidates.append(bytes.fromhex(value))
    except ValueError:
        pass

    for candidate in candidates:
        if len(candidate) == 32:
            return candidate

    raise ConfigError(
        "TOKEN_ENCRYPTION_KEY must be 32 bytes (base64 or hex). Generate one with:\n"
        "  python -c \"import base64,os;print(base64.b64encode(os.urandom(32)).decode())\""
    )


@dataclass(frozen=True)
class Config:
    env: str = "dev"
    host: str = "127.0.0.1"
    port: int = 8000
    public_url: str = "http://127.0.0.1:8000"
    frontend_url: str = "http://127.0.0.1:5173"
    cookie_secure: bool = False
    session_ttl_days: int = 30
    db_path: str = "data/backend.db"

    encryption_key: bytes = b""
    # Microsoft website sign-in is opt-in. Local email + password is the default.
    microsoft_signin: bool = False
    # Approved Microsoft app for browser Authorization Code + PKCE sign-in.
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_tenant: str = "consumers"
    ms_redirect_uri: str = ""
    # Private self-hosting only: allow Botcraft's public app with device code.
    ms_allow_botcraft_client_id: bool = False
    ms_flow_ttl_s: int = 600

    # Reverse proxy addresses trusted for X-Forwarded-For / -Proto (uvicorn).
    forwarded_allow_ips: str = "127.0.0.1"

    botserver_url: str = "ws://127.0.0.1:8765"
    botserver_token: str = ""
    botserver_ca_file: str | None = None
    botserver_client_cert: str | None = None
    botserver_client_key: str | None = None
    botserver_allow_insecure_remote: bool = False
    botserver_request_timeout_s: int = 30

    # Version workers. Empty: one BotServer at botserver_url. "process": local
    # executables in worker_dir. "agent": containers through the worker agent.
    worker_mode: str = ""
    worker_dir: str = "workers"
    worker_agent_socket: str = "/run/afkeeper/agent.sock"
    # Versions users may pick; empty allows every installed one.
    worker_versions: tuple[str, ...] = field(default_factory=tuple)
    default_mc_version: str = ""
    worker_idle_s: int = 300
    worker_max: int = 8
    worker_start_timeout_s: int = 60
    # Give every Smart bot a worker of its own.
    worker_isolate_smart: bool = False

    auto_restore_bots: bool = False
    token_refresh_margin_s: int = 600
    supervisor_interval_s: int = 60
    auth_start_rate_limit: int = 30
    password_change_rate_limit: int = 10

    default_preset: str = "starter"
    invite_ttl_hours: int = 24
    registration_enabled: bool = False
    password_min_length: int = 10
    admin_emails: tuple[str, ...] = field(default_factory=tuple)
    admin_setup_token: str = ""

    serve_web: bool = True
    demo_mode: bool = False
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    log_level: str = "info"

    allowed_origins: tuple[str, ...] = field(default_factory=tuple)

    @property
    def auth_mode(self) -> str | None:
        """Return 'pkce', 'device' or None for the configured Microsoft app."""
        if self.ms_client_id == BOTCRAFT_CLIENT_ID:
            return "device" if self.ms_allow_botcraft_client_id else None
        if self.ms_client_id:
            return "pkce"
        return "device" if self.ms_allow_botcraft_client_id else None

    @property
    def ms_redirect(self) -> str:
        if self.ms_redirect_uri:
            return self.ms_redirect_uri
        return self.public_url.rstrip("/") + "/api/auth/microsoft/callback"

    @property
    def microsoft_configured(self) -> bool:
        return self.auth_mode is not None

    def origin_list(self) -> list[str]:
        origins = list(self.allowed_origins) or list(_split(self.frontend_url))
        if self.public_url:
            origins.append(self.public_url.rstrip("/"))
        # Keep insertion order, drop duplicates.
        seen: set[str] = set()
        result: list[str] = []
        for origin in origins:
            if origin and origin not in seen:
                seen.add(origin)
                result.append(origin)
        return result


def load_config() -> Config:
    demo_mode = _bool("DEMO_MODE", False)
    public_url = os.environ.get("PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
    # Default to the bundled website, which is served by this same process.
    frontend_url = os.environ.get("FRONTEND_URL", public_url).rstrip("/")

    cookie_secure = _bool("COOKIE_SECURE", public_url.startswith("https://"))

    raw_key = os.environ.get("TOKEN_ENCRYPTION_KEY", "")
    if not raw_key:
        raise ConfigError(
            "TOKEN_ENCRYPTION_KEY is not set. It encrypts stored Minecraft tokens.\n"
            "Generate one with:\n"
            "  python -c \"import base64,os;print(base64.b64encode(os.urandom(32)).decode())\""
        )

    db_path = os.environ.get("DB_PATH", "data/backend.db")
    Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)

    botserver_url = os.environ.get("BOTSERVER_URL", "ws://127.0.0.1:8765").strip()
    botserver_token = os.environ.get("BOTSERVER_TOKEN", "").strip()
    if demo_mode and not botserver_token:
        # Demo mode never opens a BotServer connection; satisfy the guard.
        botserver_token = "demo-mode"

    serve_web = _bool("SERVE_WEB", _bool("SERVE_DEMO", True))

    config = Config(
        env=os.environ.get("APP_ENV", "dev").strip().lower(),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=_int("PORT", 8000),
        public_url=public_url,
        frontend_url=frontend_url,
        cookie_secure=cookie_secure,
        session_ttl_days=_int("SESSION_TTL_DAYS", 30),
        db_path=db_path,
        encryption_key=parse_encryption_key(raw_key),
        microsoft_signin=_bool("MICROSOFT_SIGNIN", False),
        ms_client_id=os.environ.get("MS_CLIENT_ID", "").strip(),
        ms_client_secret=os.environ.get("MS_CLIENT_SECRET", "").strip(),
        ms_tenant=os.environ.get("MS_TENANT", "consumers").strip() or "consumers",
        ms_redirect_uri=os.environ.get("MS_REDIRECT_URI", "").strip(),
        ms_allow_botcraft_client_id=_bool("MS_ALLOW_BOTCRAFT_CLIENT_ID", False),
        ms_flow_ttl_s=_int("MS_FLOW_TTL_S", 600),
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1").strip()
        or "127.0.0.1",
        botserver_url=botserver_url,
        botserver_token=botserver_token,
        botserver_ca_file=os.environ.get("BOTSERVER_CA_FILE") or None,
        botserver_client_cert=os.environ.get("BOTSERVER_CLIENT_CERT_FILE") or None,
        botserver_client_key=os.environ.get("BOTSERVER_CLIENT_KEY_FILE") or None,
        botserver_allow_insecure_remote=_bool("BOTSERVER_ALLOW_INSECURE_REMOTE", False),
        botserver_request_timeout_s=_int("BOTSERVER_REQUEST_TIMEOUT_S", 30),
        worker_mode=os.environ.get("WORKER_MODE", "").strip().lower(),
        worker_dir=os.environ.get("WORKER_DIR", "").strip() or "workers",
        worker_agent_socket=os.environ.get("WORKER_AGENT_SOCKET", "").strip()
        or "/run/afkeeper/agent.sock",
        worker_versions=_split(os.environ.get("WORKER_VERSIONS", "")),
        default_mc_version=os.environ.get("DEFAULT_MC_VERSION", "").strip(),
        worker_idle_s=_int("WORKER_IDLE_S", 300),
        worker_max=_int("WORKER_MAX", 8),
        worker_start_timeout_s=_int("WORKER_START_TIMEOUT_S", 60),
        worker_isolate_smart=_bool("WORKER_ISOLATE_SMART", False),
        auto_restore_bots=_bool("AUTO_RESTORE_BOTS", False),
        token_refresh_margin_s=_int("TOKEN_REFRESH_MARGIN_S", 600),
        supervisor_interval_s=_int("SUPERVISOR_INTERVAL_S", 60),
        auth_start_rate_limit=_int("AUTH_START_RATE_LIMIT", 30),
        password_change_rate_limit=_int("PASSWORD_CHANGE_RATE_LIMIT", 10),
        default_preset=os.environ.get("DEFAULT_PRESET", plans.DEFAULT_PRESET).strip().lower(),
        invite_ttl_hours=_int("INVITE_TTL_HOURS", 24),
        registration_enabled=_bool("REGISTRATION_ENABLED", False),
        password_min_length=_int("PASSWORD_MIN_LENGTH", 10),
        admin_emails=tuple(
            part.strip().lower()
            for part in os.environ.get("ADMIN_EMAILS", "").split(",")
            if part.strip()
        ),
        admin_setup_token=os.environ.get("ADMIN_SETUP_TOKEN", "").strip(),
        serve_web=serve_web,
        demo_mode=demo_mode,
        tls_certfile=os.environ.get("TLS_CERTFILE") or None,
        tls_keyfile=os.environ.get("TLS_KEYFILE") or None,
        log_level=os.environ.get("LOG_LEVEL", "info").strip().lower(),
        allowed_origins=_split(os.environ.get("ALLOWED_ORIGINS", "")),
    )
    validate(config)
    return config


def is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "::1", "localhost"}


def validate(config: Config) -> None:
    if config.env == "production":
        if is_loopback(config.public_url):
            raise ConfigError(
                "APP_ENV=production needs PUBLIC_URL set to your public address "
                "(for example https://bots.example.com), not a loopback URL"
            )
        if not config.admin_setup_token:
            raise ConfigError(
                "ADMIN_SETUP_TOKEN is not set with APP_ENV=production: "
                "set a random secret so only you can create the first admin"
            )
        if config.microsoft_configured and not config.public_url.startswith("https://"):
            raise ConfigError(
                "Microsoft sign-in needs PUBLIC_URL with https:// when "
                "APP_ENV=production, in both PKCE and legacy device-code modes"
            )

    if config.demo_mode:
        if config.env == "production":
            raise ConfigError(
                "DEMO_MODE uses simulated Minecraft accounts and must not run with "
                "APP_ENV=production"
            )
        if not is_loopback(config.public_url):
            raise ConfigError(
                "DEMO_MODE simulates Minecraft accounts and bots, so PUBLIC_URL must "
                "be loopback (http://127.0.0.1:8000 or http://localhost:8000)"
            )

    if config.default_preset not in plans.PRESETS:
        raise ConfigError(
            "DEFAULT_PRESET must be one of: " + ", ".join(plans.PRESETS)
        )
    if not 1 <= config.invite_ttl_hours <= 168:
        raise ConfigError("INVITE_TTL_HOURS must be between 1 and 168")
    if config.password_min_length < 8:
        raise ConfigError("PASSWORD_MIN_LENGTH must be at least 8")
    if config.password_change_rate_limit < 1:
        raise ConfigError("PASSWORD_CHANGE_RATE_LIMIT must be at least 1")

    parsed = urlparse(config.botserver_url)
    if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
        raise ConfigError(f"BOTSERVER_URL must be ws:// or wss://, got {config.botserver_url!r}")
    if parsed.scheme == "ws" and not is_loopback(config.botserver_url) \
            and not config.botserver_allow_insecure_remote:
        raise ConfigError(
            "Refusing to send the bot server token over plaintext ws:// to "
            f"{parsed.hostname}. Use wss:// (BotServer TLS) or, for a trusted private "
            "network only, set BOTSERVER_ALLOW_INSECURE_REMOTE=true."
        )
    if bool(config.botserver_client_cert) != bool(config.botserver_client_key):
        raise ConfigError(
            "BOTSERVER_CLIENT_CERT_FILE and BOTSERVER_CLIENT_KEY_FILE must be set together "
            "(mutual TLS), or both left empty."
        )
    if not config.botserver_token:
        raise ConfigError(
            "BOTSERVER_TOKEN is not set. Run BotServer with --token <random string> and set "
            "the same value here; without it any local process can control the bots."
        )
    if config.worker_mode not in {"", "process", "agent"}:
        raise ConfigError("WORKER_MODE must be empty, 'process' or 'agent'")
    for version in (*config.worker_versions, config.default_mc_version):
        if version and not MC_VERSION_RE.fullmatch(version):
            raise ConfigError(f"{version!r} is not a Minecraft version like 1.21.4 or 26.2")
    if config.default_mc_version and config.worker_versions \
            and config.default_mc_version not in config.worker_versions:
        raise ConfigError("DEFAULT_MC_VERSION must be one of WORKER_VERSIONS")
    if config.worker_idle_s < 0:
        raise ConfigError("WORKER_IDLE_S must be 0 or more")
    if config.worker_max < 1:
        raise ConfigError("WORKER_MAX must be at least 1")
    if config.worker_start_timeout_s < 5:
        raise ConfigError("WORKER_START_TIMEOUT_S must be at least 5")
    if config.cookie_secure is False and config.public_url.startswith("https://"):
        raise ConfigError("PUBLIC_URL is https but COOKIE_SECURE is false.")

    if config.ms_client_id == BOTCRAFT_CLIENT_ID and not config.ms_allow_botcraft_client_id:
        raise ConfigError(
            "MS_CLIENT_ID is Botcraft's public app ID. Use an app ID approved for your "
            "deployment, or for private self-hosting set "
            "MS_ALLOW_BOTCRAFT_CLIENT_ID=true to accept the legacy Botcraft app and "
            "device-code sign-in."
        )
    if config.microsoft_signin and not config.microsoft_configured:
        raise ConfigError(
            "MICROSOFT_SIGNIN=true needs MS_CLIENT_ID for an approved Microsoft app "
            "(or MS_ALLOW_BOTCRAFT_CLIENT_ID=true for the private legacy fallback)."
        )
    if config.ms_client_secret and not config.ms_client_id:
        raise ConfigError("MS_CLIENT_SECRET needs MS_CLIENT_ID")
    if not 60 <= config.ms_flow_ttl_s <= 3600:
        raise ConfigError("MS_FLOW_TTL_S must be between 60 and 3600")
    if not re.fullmatch(r"[A-Za-z0-9.-]{2,253}", config.ms_tenant):
        raise ConfigError(
            "MS_TENANT must be 'consumers', 'organizations', 'common' or a tenant id/domain"
        )
    if config.auth_mode == "pkce":
        redirect = urlparse(config.ms_redirect)
        if redirect.scheme not in {"http", "https"} or not redirect.netloc or redirect.fragment:
            raise ConfigError(
                "MS_REDIRECT_URI must be an absolute http:// or https:// URL without a fragment"
            )
        if config.env == "production" and redirect.scheme != "https":
            raise ConfigError("MS_REDIRECT_URI must use https:// with APP_ENV=production")
