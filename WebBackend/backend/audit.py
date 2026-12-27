# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Admin audit log.

Only metadata is stored: who did what, to whom and when. Passwords, session
tokens and invite/reset tokens must never be passed in `detail`.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import Database, now


def _label(user: Any) -> str:
    if user is None:
        return ""
    email = getattr(user, "email", None)
    if email:
        return str(email)
    display_name = getattr(user, "display_name", None)
    if display_name:
        return str(display_name)
    return str(getattr(user, "id", ""))


def _insert(
    connection: sqlite3.Connection,
    *,
    actor: Any,
    action: str,
    target: Any = None,
    detail: dict[str, Any] | None = None,
    actor_label: str | None = None,
    target_label: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO audit_log(at, actor_id, actor_label, action, target_user_id, "
        "target_label, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            now(),
            getattr(actor, "id", None),
            _label(actor) if actor_label is None else actor_label,
            action,
            getattr(target, "id", None),
            _label(target) if target_label is None else target_label,
            json.dumps(detail or {}, sort_keys=True, default=str)[:4000],
        ),
    )


def record(
    db: Database,
    *,
    actor: Any,
    action: str,
    target: Any = None,
    detail: dict[str, Any] | None = None,
) -> None:
    with db.connect() as connection:
        _insert(connection, actor=actor, action=action, target=target, detail=detail)


def recent(db: Database, limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 200))
    with db.connect() as connection:
        rows = connection.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        entries.append(
            {
                "id": int(row["id"]),
                "at": int(row["at"]),
                "actor_id": row["actor_id"],
                "actor_label": row["actor_label"] or "",
                "action": row["action"],
                "target_user_id": row["target_user_id"],
                "target_label": row["target_label"] or "",
                "detail": detail,
            }
        )
    return entries
