# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Support labels must follow the evidence and nothing else."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from backend import versions

ROOT = Path(__file__).resolve().parents[2]
# Every check of BotServer/tools/live_test.py. "Tested" means all of them.
LIVE_CHECKS = {
    "connection-join", "smart-join", "read-server-chat", "player-chat", "server-command", "goto",
    "follow-and-cancel", "respawn", "kick-and-reconnect", "stop", "low-health-disconnect",
}


def status_of(version: str, available: list[str]) -> str:
    return next(e["status"] for e in versions.describe(available) if e["version"] == version)


def test_labels_need_a_worker_and_evidence(monkeypatch):
    monkeypatch.setattr(versions, "evidence", lambda: {"26.2": {"date": "2026-12-27"},
                                                       "1.21.4": {"date": "2026-12-27"}})
    available = ["26.2", "1.20.1"]
    assert status_of("26.2", available) == versions.TESTED
    assert status_of("1.20.1", available) == versions.UNTESTED
    # Evidence alone is not enough: this server cannot run it.
    assert status_of("1.21.4", available) == versions.UNSUPPORTED
    assert status_of("1.12.2", available) == versions.UNSUPPORTED


def test_versions_are_listed_newest_first():
    listed = [entry["version"] for entry in versions.describe([])]
    assert listed[0] == "26.3" and listed[-1] == "1.12.2"
    assert listed.index("1.21.10") < listed.index("1.21.9")
    assert len(listed) == len(set(listed)) == 52


def test_recorded_evidence_is_complete():
    source = (ROOT / "BotServer/tools/live_test.py").read_text(encoding="utf-8")
    assert set(re.findall(r'^    done\("([^"]+)"\)', source, re.M)) == LIVE_CHECKS
    botcraft = (ROOT / "botcraft.lock").read_text(encoding="utf-8").strip()
    for version, record in versions.evidence().items():
        assert version in versions.BOTCRAFT_VERSIONS
        assert set(record["checks"]) == LIVE_CHECKS, version
        # Evidence for another Botcraft commit says nothing about this one.
        assert record["botcraft"] == botcraft, version
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", record["date"])


def test_version_list_matches_botcraft():
    cmake = ROOT / "Botcraft" / "CMakeLists.txt"
    if not cmake.is_file():
        pytest.skip("Botcraft is not checked out")
    listed = re.search(r'GameVersionValues "([^"]+);latest"', cmake.read_text(encoding="utf-8"))
    assert tuple(listed.group(1).split(";")) == versions.BOTCRAFT_VERSIONS


def test_health_reports_support_for_the_picker(client):
    server = client.get("/api/health").json()["bot_server"]
    support = {entry["version"]: entry for entry in server["version_support"]}
    assert server["mc_versions"] == ["26.2"]
    assert support["26.2"]["status"] in {versions.TESTED, versions.UNTESTED}
    assert support["1.12.2"]["status"] == versions.UNSUPPORTED
