# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

from backend.botserver import BotServerClient


def test_sync_message_stores_version_capabilities_and_snapshot(client):
    botserver = BotServerClient(client.app.state.config)
    botserver._apply_sync(
        {
            "type": "sync",
            "protocol_version": 3,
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
    )
    assert botserver.mc_version == "26.2"
    assert botserver.features == {"low-health-disconnect", "cancel"}
    assert botserver.capabilities == {
        "CONNECTION": ["chat-read"],
        "SMART": ["cancel", "commands"],
    }
    assert set(botserver.snapshot) == {"bot_1"}
    assert botserver.snapshot["bot_1"]["mc_version"] == "26.2"
    assert botserver.snapshot["bot_1"]["capabilities"] == ["cancel", "commands"]


def test_legacy_sync_without_new_fields_uses_empty_defaults(client):
    botserver = BotServerClient(client.app.state.config)
    botserver._apply_sync(
        {
            "type": "sync",
            "protocol_version": 2,
            "features": ["low-health-disconnect"],
            "bots": [{"bot_id": "bot_old", "kind": "CONNECTION"}],
        }
    )
    assert botserver.mc_version == ""
    assert botserver.capabilities == {}
    assert set(botserver.snapshot) == {"bot_old"}
