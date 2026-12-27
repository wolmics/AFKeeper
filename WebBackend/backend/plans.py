# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Quota presets and per-user plans.

A user has one preset plus three effective limits stored on the user row:
max_accounts, max_bots and max_smart_bots. Presets are starting points; an
admin can override any limit.

Bots have one of two kinds: CONNECTION (light connection-only client) or SMART
(full client with commands). The old AFK/ACTIVE names are accepted as input
aliases and are stored in their canonical form.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .errors import ServiceError

MAX_LIMIT = 1000

KIND_CONNECTION = "CONNECTION"
KIND_SMART = "SMART"
KINDS = (KIND_CONNECTION, KIND_SMART)
KIND_ALIASES = {"AFK": KIND_CONNECTION, "ACTIVE": KIND_SMART}

COMMANDS = ("follow", "unfollow", "goto", "say", "cancel")

# Capabilities per kind. These match what BotServer reports in its sync and
# bot info messages; they are the fallback for bots not yet listed by a sync
# snapshot. A test checks them against BotServer's source.
CAPABILITIES: dict[str, tuple[str, ...]] = {
    KIND_CONNECTION: (
        "auto-respawn", "chat-read", "low-health-disconnect", "reconnect",
    ),
    KIND_SMART: (
        "auto-respawn", "cancel", "chat-read", "chat-send", "commands",
        "follow", "goto", "low-health-disconnect", "reconnect", "say", "unfollow",
    ),
}


def normalize_kind(value: str) -> str | None:
    """Return the canonical kind, or None for an unknown name."""
    kind = (value or "").strip().upper()
    kind = KIND_ALIASES.get(kind, kind)
    return kind if kind in KINDS else None


def capabilities_for(kind: str) -> list[str]:
    return list(CAPABILITIES.get(normalize_kind(kind) or KIND_CONNECTION, CAPABILITIES[KIND_CONNECTION]))


@dataclass(frozen=True)
class Preset:
    slug: str
    name: str
    max_accounts: int
    max_bots: int
    max_smart_bots: int

    def as_dict(self) -> dict:
        return asdict(self)


PRESETS: dict[str, Preset] = {
    "starter": Preset("starter", "Starter", max_accounts=3, max_bots=3, max_smart_bots=0),
    "standard": Preset("standard", "Standard", max_accounts=10, max_bots=6, max_smart_bots=2),
    "full": Preset("full", "Full", max_accounts=20, max_bots=10, max_smart_bots=10),
}
DEFAULT_PRESET = "starter"


def preset_list() -> list[dict]:
    return [preset.as_dict() for preset in PRESETS.values()]


def require_preset(value: str) -> Preset:
    preset = PRESETS.get((value or "").strip().lower())
    if preset is None:
        raise ServiceError("quota preset must be one of: " + ", ".join(PRESETS))
    return preset


def validate_limits(max_accounts: int, max_bots: int, max_smart_bots: int) -> None:
    for name, value in (
        ("max_accounts", max_accounts),
        ("max_bots", max_bots),
        ("max_smart_bots", max_smart_bots),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ServiceError(f"{name} must be a whole number")
        if value < 0 or value > MAX_LIMIT:
            raise ServiceError(f"{name} must be between 0 and {MAX_LIMIT}")
    if max_smart_bots > max_bots:
        raise ServiceError("max_smart_bots cannot be higher than max_bots")


def resolve_limits(
    preset: str,
    max_accounts: int | None = None,
    max_bots: int | None = None,
    max_smart_bots: int | None = None,
) -> tuple[str, int, int, int]:
    """Return (preset_slug, max_accounts, max_bots, max_smart_bots).

    A missing limit takes the preset value; explicit values override it.
    """
    base = require_preset(preset)
    accounts = base.max_accounts if max_accounts is None else max_accounts
    bots = base.max_bots if max_bots is None else max_bots
    smart = base.max_smart_bots if max_smart_bots is None else max_smart_bots
    validate_limits(accounts, bots, smart)
    return base.slug, accounts, bots, smart


@dataclass(frozen=True)
class Plan:
    preset: str
    name: str
    max_accounts: int
    max_bots: int
    max_smart_bots: int
    allowed_kinds: tuple[str, ...]
    can_send_commands: bool
    can_view_chat: bool
    low_health_disconnect: bool
    commands: tuple[str, ...]

    def as_dict(self) -> dict:
        data = asdict(self)
        data["allowed_kinds"] = list(self.allowed_kinds)
        data["commands"] = list(self.commands)
        return data


def plan_for(user: Any) -> Plan:
    """Build the effective plan from the limits stored on a user row."""
    preset = PRESETS.get(getattr(user, "quota_preset", "") or DEFAULT_PRESET)
    if preset is None:
        preset = PRESETS[DEFAULT_PRESET]
    smart = max(0, int(getattr(user, "max_smart_bots", 0) or 0))
    smart_enabled = smart > 0
    return Plan(
        preset=preset.slug,
        name=preset.name,
        max_accounts=max(0, int(getattr(user, "max_accounts", 0) or 0)),
        max_bots=max(0, int(getattr(user, "max_bots", 0) or 0)),
        max_smart_bots=smart,
        allowed_kinds=KINDS if smart_enabled else (KIND_CONNECTION,),
        can_send_commands=smart_enabled,
        can_view_chat=True,
        low_health_disconnect=True,
        commands=COMMANDS if smart_enabled else (),
    )
