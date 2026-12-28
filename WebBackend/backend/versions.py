# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Which Minecraft versions exist, and what may be claimed about them.

A version is

* `tested` when this server has a worker for it and a live test against a
  vanilla server passed (`version_evidence.json`),
* `untested` when there is a worker but no such evidence,
* `unsupported` when this server has no worker for it.

Never edit the evidence by hand: `BotServer/tools/live_test.py --record` writes
it after a passed run and removes it after a failed one.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

TESTED = "tested"
UNTESTED = "untested"
UNSUPPORTED = "unsupported"

EVIDENCE_FILE = Path(__file__).with_name("version_evidence.json")

# Every version the pinned Botcraft can be compiled for, oldest first. A test
# compares this with Botcraft's CMakeLists.txt when the checkout is present.
BOTCRAFT_VERSIONS = (
    "1.12.2",
    "1.13", "1.13.1", "1.13.2",
    "1.14", "1.14.1", "1.14.2", "1.14.3", "1.14.4",
    "1.15", "1.15.1", "1.15.2",
    "1.16", "1.16.1", "1.16.2", "1.16.3", "1.16.4", "1.16.5",
    "1.17", "1.17.1",
    "1.18", "1.18.1", "1.18.2",
    "1.19", "1.19.1", "1.19.2", "1.19.3", "1.19.4",
    "1.20", "1.20.1", "1.20.2", "1.20.3", "1.20.4", "1.20.5", "1.20.6",
    "1.21", "1.21.1", "1.21.2", "1.21.3", "1.21.4", "1.21.5", "1.21.6",
    "1.21.7", "1.21.8", "1.21.9", "1.21.10", "1.21.11",
    "26.1", "26.1.1", "26.1.2", "26.2", "26.3",
)


def sort_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


@lru_cache(maxsize=1)
def evidence() -> dict[str, dict[str, Any]]:
    return json.loads(EVIDENCE_FILE.read_text(encoding="utf-8"))


def describe(available: Iterable[str]) -> list[dict[str, Any]]:
    """Support status of every known version, newest first."""
    installed = set(available)
    result = []
    for version in sorted(installed | set(BOTCRAFT_VERSIONS), key=sort_key, reverse=True):
        record = evidence().get(version) if version in installed else None
        result.append({
            "version": version,
            "status": UNSUPPORTED if version not in installed
            else TESTED if record else UNTESTED,
            "tested_on": record["date"] if record else None,
        })
    return result
