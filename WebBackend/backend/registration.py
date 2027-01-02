# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Public sign-up: whether it is open, and the limits a new user gets.

Admins change this in the admin panel, so it lives in the database.
REGISTRATION_ENABLED only applies until an admin saves it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import Any

from . import plans
from .config import Config
from .db import Database

META_KEY = "registration"


@dataclass(frozen=True)
class Registration:
    enabled: bool
    max_accounts: int
    max_bots: int
    max_smart_bots: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def load(db: Database, config: Config) -> Registration:
    with db.connect() as connection:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = ?", (META_KEY,)
        ).fetchone()
    if row is None:
        return Registration(config.registration_enabled, *plans.DEFAULT_LIMITS)
    stored = json.loads(row["value"])
    return Registration(**{field.name: stored[field.name] for field in fields(Registration)})


def save(
    db: Database,
    *,
    enabled: bool,
    max_accounts: int,
    max_bots: int,
    max_smart_bots: int,
) -> Registration:
    plans.validate_limits(max_accounts, max_bots, max_smart_bots)
    settings = Registration(enabled, max_accounts, max_bots, max_smart_bots)
    with db.connect() as connection:
        connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (META_KEY, json.dumps(settings.as_dict())),
        )
    return settings
