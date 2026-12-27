# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import re
from pathlib import Path

import pytest

from backend import plans
from backend.botserver import PROTOCOL_VERSION, BotServerClient, BotServerError

ROOT = Path(__file__).resolve().parents[2]


def test_sync_message_stores_version_capabilities_and_snapshot(client):
    botserver = BotServerClient(client.app.state.config)
    message = {
        "type": "sync",
        "protocol_version": 4,
        "mc_version": "26.2",
        "features": ["low-health-disconnect", "cancel"],
        "capabilities": {
            "CONNECTION": ["chat-read"],
            "SMART": ["cancel", "commands"],
        },
        "bots": [
            {
                "bot_id": "bot_1",
                "kind": "SMART",
                "mc_version": "26.2",
                "capabilities": ["cancel", "commands"],
            },
            "not a bot",
        ],
    }
    botserver._validate_sync(message)
    botserver._apply_sync(message)
    assert botserver.mc_version == "26.2"
    assert botserver.features == {"low-health-disconnect", "cancel"}
    assert botserver.capabilities == {
        "CONNECTION": ["chat-read"],
        "SMART": ["cancel", "commands"],
    }
    assert set(botserver.snapshot) == {"bot_1"}
    assert botserver.snapshot["bot_1"]["mc_version"] == "26.2"
    assert botserver.snapshot["bot_1"]["capabilities"] == ["cancel", "commands"]


def test_validate_sync_rejects_other_protocol_versions(client):
    botserver = BotServerClient(client.app.state.config)
    assert PROTOCOL_VERSION == 4
    botserver._validate_sync({"type": "sync", "protocol_version": 4, "bots": []})
    with pytest.raises(BotServerError, match="protocol 3"):
        botserver._validate_sync({"type": "sync", "protocol_version": 3, "bots": []})
    with pytest.raises(BotServerError, match="protocol None"):
        botserver._validate_sync({"type": "sync", "bots": []})
    with pytest.raises(BotServerError, match="sync message"):
        botserver._validate_sync({"type": "hello"})


def test_botserver_capabilities_match_backend_fallback():
    source = (ROOT / "BotServer" / "src" / "BotInstance.cpp").read_text(encoding="utf-8")
    marker = "std::vector<std::string> CapabilitiesForKind(const std::string& kind)"
    body = source.split(marker, 1)[1].split("std::vector<std::string>", 1)[0]
    blocks = re.findall(r"return\s*\{([^}]*)\}", body)
    assert len(blocks) == 2
    smart = sorted(re.findall(r'"([^"]+)"', blocks[0]))
    connection = sorted(re.findall(r'"([^"]+)"', blocks[1]))
    assert smart == sorted(plans.capabilities_for("SMART"))
    assert connection == sorted(plans.capabilities_for("CONNECTION"))


def test_botserver_protocol_version_matches_backend():
    source = (ROOT / "BotServer" / "src" / "BotRegistry.cpp").read_text(encoding="utf-8")
    match = re.search(r'"protocol_version"\s*,\s*(\d+)', source)
    assert match is not None
    assert int(match.group(1)) == PROTOCOL_VERSION
