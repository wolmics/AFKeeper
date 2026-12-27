// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

#include "BotAuth.hpp"
#include "BotInstance.hpp"

#include <nlohmann/json.hpp>

#include <map>
#include <memory>
#include <mutex>
#include <string>

namespace botserver
{
    /// Owns all running bots and translates manager messages into bot
    /// lifecycle operations / queued commands.
    class BotRegistry
    {
    public:
        BotRegistry(EventBus& bus, int default_reconnect_delay_s, bool botcraft_auth);
        ~BotRegistry();

        BotRegistry(const BotRegistry&) = delete;
        BotRegistry& operator=(const BotRegistry&) = delete;

        /// Message sent right after the WebSocket handshake.
        std::string SyncMessage() const;

        /// Handle one manager message and return the JSON reply.
        std::string HandleMessage(const nlohmann::json& message);

        void StopAll();

    private:
        std::shared_ptr<BotInstance> Find(const std::string& bot_id) const;

        EventBus& bus_;
        const int default_reconnect_delay_s_;
        BotAuth auth_;

        mutable std::mutex mutex_;
        std::map<std::string, std::shared_ptr<BotInstance>> bots_;
    };
} // namespace botserver
