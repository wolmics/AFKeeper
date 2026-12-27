# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import base64

import pytest

from backend.config import (
    BOTCRAFT_CLIENT_ID,
    Config,
    ConfigError,
    load_config,
    parse_encryption_key,
    validate,
)
from backend.plans import PRESETS


def test_encryption_key_accepts_base64_and_hex():
    raw = bytes(range(32))
    assert parse_encryption_key(base64.b64encode(raw).decode()) == raw
    assert parse_encryption_key(raw.hex()) == raw

    with pytest.raises(ConfigError):
        parse_encryption_key(base64.b64encode(b"short").decode())


def test_remote_plaintext_botserver_is_refused():
    config = Config(
        botserver_url="ws://10.0.0.5:8765",
        botserver_token="secret",
        encryption_key=b"k" * 32,
    )
    with pytest.raises(ConfigError):
        validate(config)

    # wss is accepted; loopback ws is accepted.
    validate(Config(botserver_url="wss://bots.example.com", botserver_token="s",
                    encryption_key=b"k" * 32))
    validate(Config(botserver_url="ws://127.0.0.1:8765", botserver_token="s",
                    encryption_key=b"k" * 32))


def test_demo_mode_is_loopback_only_and_not_for_production():
    key = b"k" * 32
    with pytest.raises(ConfigError, match="loopback"):
        validate(Config(demo_mode=True, public_url="https://bots.example.com",
                        botserver_token="s", encryption_key=key))
    with pytest.raises(ConfigError, match="production"):
        validate(Config(demo_mode=True, env="production",
                        public_url="http://127.0.0.1:8000",
                        botserver_token="s", encryption_key=key))
    validate(Config(demo_mode=True, public_url="http://127.0.0.1:8000",
                    botserver_token="s", encryption_key=key))


def test_empty_botserver_token_is_refused():
    with pytest.raises(ConfigError):
        validate(Config(botserver_url="ws://127.0.0.1:8765", encryption_key=b"k" * 32))


def test_production_needs_public_url_and_admin_setup_token():
    key = b"k" * 32
    secure = dict(cookie_secure=True, botserver_token="s", encryption_key=key)

    with pytest.raises(ConfigError, match="PUBLIC_URL"):
        validate(Config(env="production", public_url="http://127.0.0.1:8000", **secure))
    with pytest.raises(ConfigError, match="ADMIN_SETUP_TOKEN"):
        validate(Config(env="production", public_url="https://bots.example.com", **secure))
    with pytest.raises(ConfigError, match="ADMIN_SETUP_TOKEN"):
        validate(Config(
            env="production", public_url="https://bots.example.com",
            admin_emails=("admin@example.com",), **secure,
        ))

    validate(Config(
        env="production", public_url="https://bots.example.com",
        admin_emails=("admin@example.com",), admin_setup_token="tok", **secure,
    ))
    validate(Config(
        env="production", public_url="https://bots.example.com",
        admin_setup_token="tok", **secure,
    ))


def test_presets_and_invite_ttl_are_validated():
    key = b"k" * 32
    base = dict(botserver_token="s", encryption_key=key)

    validate(Config(**base))
    for preset in PRESETS:
        validate(Config(default_preset=preset, **base))
    with pytest.raises(ConfigError, match="DEFAULT_PRESET"):
        validate(Config(default_preset="gold", **base))
    with pytest.raises(ConfigError, match="INVITE_TTL_HOURS"):
        validate(Config(invite_ttl_hours=0, **base))
    with pytest.raises(ConfigError, match="INVITE_TTL_HOURS"):
        validate(Config(invite_ttl_hours=169, **base))


def test_loaded_defaults_are_invite_only_and_password_first(tmp_path, monkeypatch):
    for name in (
        "REGISTRATION_ENABLED", "MICROSOFT_SIGNIN", "DEFAULT_PRESET",
        "INVITE_TTL_HOURS", "ADMIN_EMAILS", "ADMIN_SETUP_TOKEN", "APP_ENV",
        "DEMO_MODE", "PUBLIC_URL", "FRONTEND_URL", "BOTSERVER_URL",
        "BOTSERVER_TOKEN", "DB_PATH", "MS_CLIENT_ID", "MS_CLIENT_SECRET",
        "MS_TENANT", "MS_REDIRECT_URI", "MS_ALLOW_BOTCRAFT_CLIENT_ID",
        "MS_FLOW_TTL_S",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("BOTSERVER_TOKEN", "bot-token")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "defaults.db"))

    config = load_config()
    assert config.registration_enabled is False
    assert config.microsoft_signin is False
    assert config.ms_client_id == ""
    assert config.ms_allow_botcraft_client_id is False
    assert config.auth_mode is None
    assert config.microsoft_configured is False
    assert config.ms_tenant == "consumers"
    assert config.ms_redirect == "http://127.0.0.1:8000/api/auth/microsoft/callback"
    assert config.default_preset == "starter"
    assert config.invite_ttl_hours == 24


def test_microsoft_config_requires_an_approved_app_or_explicit_legacy_flag():
    key = b"k" * 32
    base = dict(
        botserver_token="s",
        encryption_key=key,
        public_url="http://127.0.0.1:8000",
        cookie_secure=False,
    )

    # Turning the button on without any Microsoft app is a config error.
    with pytest.raises(ConfigError, match="MS_CLIENT_ID"):
        validate(Config(microsoft_signin=True, **base))

    # Botcraft's public app ID is refused without the explicit private flag.
    with pytest.raises(ConfigError, match="MS_ALLOW_BOTCRAFT_CLIENT_ID"):
        validate(Config(ms_client_id=BOTCRAFT_CLIENT_ID, microsoft_signin=True, **base))

    # Private self-hosting can opt into the legacy device-code fallback.
    legacy = Config(
        ms_allow_botcraft_client_id=True,
        microsoft_signin=True,
        **base,
    )
    validate(legacy)
    assert legacy.auth_mode == "device"
    assert legacy.microsoft_configured is True

    # The same flag with Botcraft's ID also stays in legacy device mode.
    validate(Config(
        ms_client_id=BOTCRAFT_CLIENT_ID,
        ms_allow_botcraft_client_id=True,
        microsoft_signin=True,
        **base,
    ))

    approved = Config(
        ms_client_id="11111111-2222-3333-4444-555555555555",
        ms_redirect_uri="http://127.0.0.1:8000/api/auth/microsoft/callback",
        microsoft_signin=True,
        **base,
    )
    validate(approved)
    assert approved.auth_mode == "pkce"
    assert approved.microsoft_configured is True

    with pytest.raises(ConfigError, match="MS_REDIRECT_URI"):
        validate(Config(
            ms_client_id="11111111-2222-3333-4444-555555555555",
            ms_redirect_uri="not-a-url",
            **base,
        ))
    with pytest.raises(ConfigError, match="MS_FLOW_TTL_S"):
        validate(Config(ms_flow_ttl_s=5, **base))
    with pytest.raises(ConfigError, match="MS_TENANT"):
        validate(Config(ms_tenant="../evil", **base))
    with pytest.raises(ConfigError, match="https"):
        validate(Config(
            env="production",
            public_url="https://bots.example.com",
            cookie_secure=True,
            admin_setup_token="tok",
            ms_client_id="11111111-2222-3333-4444-555555555555",
            ms_redirect_uri="http://bots.example.com/api/auth/microsoft/callback",
            encryption_key=key,
            botserver_token="s",
        ))

    # Production requires HTTPS for the legacy device-code fallback too.
    with pytest.raises(ConfigError, match="https"):
        validate(Config(
            env="production",
            public_url="http://bots.example.com",
            cookie_secure=False,
            admin_setup_token="tok",
            ms_allow_botcraft_client_id=True,
            microsoft_signin=True,
            encryption_key=key,
            botserver_token="s",
        ))
    validate(Config(
        env="production",
        public_url="https://bots.example.com",
        cookie_secure=True,
        admin_setup_token="tok",
        ms_allow_botcraft_client_id=True,
        microsoft_signin=True,
        encryption_key=key,
        botserver_token="s",
    ))
