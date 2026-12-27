// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#include "BotRegistry.hpp"

#include <algorithm>
#include <cctype>
#include <utility>
#include <vector>

namespace botserver
{
    namespace
    {
        std::string ToUpper(std::string value)
        {
            std::transform(value.begin(), value.end(), value.begin(),
                [](const unsigned char c) { return static_cast<char>(std::toupper(c)); });
            return value;
        }

        /// Canonical kind for managers and the database. Legacy AFK/ACTIVE
        /// names from older managers are accepted as aliases.
        std::string NormalizeKind(const std::string& value)
        {
            std::string trimmed = value;
            trimmed.erase(trimmed.begin(), std::find_if(trimmed.begin(), trimmed.end(),
                [](const unsigned char c) { return !std::isspace(c); }));
            trimmed.erase(std::find_if(trimmed.rbegin(), trimmed.rend(),
                [](const unsigned char c) { return !std::isspace(c); }).base(), trimmed.end());
            const std::string upper = ToUpper(trimmed);
            if (upper == "AFK")
            {
                return "CONNECTION";
            }
            if (upper == "ACTIVE")
            {
                return "SMART";
            }
            return upper;
        }

        nlohmann::json BotInfo(const BotInstance& bot)
        {
            const BotConfig& config = bot.Config();
            const BotSnapshot snapshot = bot.Snapshot();

            nlohmann::json info = {
                { "bot_id", config.id },
                { "kind", config.kind },
                { "mc_version", McVersion() },
                { "capabilities", CapabilitiesForKind(config.kind) },
                { "host", config.host },
                { "port", config.port },
                { "state", snapshot.state },
                { "name", snapshot.name },
                { "following", snapshot.following },
                { "low_health_disconnect", config.low_health_disconnect }
            };
            info["health"] = snapshot.has_health
                ? nlohmann::json(snapshot.health)
                : nlohmann::json(nullptr);

            if (snapshot.has_position)
            {
                info["pos"] = { snapshot.x, snapshot.y, snapshot.z };
            }
            else
            {
                info["pos"] = nullptr;
            }

            if (!snapshot.error.empty())
            {
                info["error"] = snapshot.error;
            }

            return info;
        }
    } // namespace

    BotRegistry::BotRegistry(EventBus& bus, const int default_reconnect_delay_s,
        const bool botcraft_auth) :
        bus_(bus),
        default_reconnect_delay_s_(std::max(1, default_reconnect_delay_s)),
        auth_(bus, botcraft_auth)
    {
    }

    BotRegistry::~BotRegistry()
    {
        StopAll();
    }

    std::string BotRegistry::SyncMessage() const
    {
        nlohmann::json bots = nlohmann::json::array();
        {
            std::lock_guard<std::mutex> lock(mutex_);
            for (const auto& entry : bots_)
            {
                bots.push_back(BotInfo(*entry.second));
            }
        }

        nlohmann::json features = nlohmann::json::array();
        features.push_back("low-health-disconnect");
        if (auth_.Enabled())
        {
            features.push_back("botcraft-auth");
        }

        const nlohmann::json message = {
            { "type", "sync" },
            { "protocol_version", 3 },
            { "mc_version", McVersion() },
            { "features", std::move(features) },
            { "capabilities", {
                { "CONNECTION", CapabilitiesForKind("CONNECTION") },
                { "SMART", CapabilitiesForKind("SMART") }
            } },
            { "bots", std::move(bots) }
        };
        return message.dump();
    }

    std::string BotRegistry::HandleMessage(const nlohmann::json& message)
    {
        nlohmann::json reply;
        if (message.contains("id"))
        {
            reply["reply_to"] = message["id"];
        }

        const auto fail = [&reply](const std::string& error) {
            reply["ok"] = false;
            reply["error"] = error;
            return reply.dump();
        };

        if (!message.is_object())
        {
            return fail("message must be a JSON object");
        }

        const std::string type = message.value("type", "");

        if (type == "auth.start")
        {
            return auth_.HandleStart(message);
        }
        if (type == "auth.cancel")
        {
            return auth_.HandleCancel(message);
        }

        const std::string bot_id = message.value("bot_id", "");
        if (bot_id.empty())
        {
            return fail("bot_id is required");
        }

        if (type == "bot.start")
        {
            if (!message.contains("data") || !message["data"].is_object())
            {
                return fail("data object is required");
            }
            const auto& data = message["data"];

            {
                std::lock_guard<std::mutex> lock(mutex_);
                if (bots_.find(bot_id) != bots_.end())
                {
                    return fail("bot_id '" + bot_id + "' already exists");
                }
            }

            BotConfig config;
            config.id = bot_id;
            config.kind = NormalizeKind(data.value("kind", "CONNECTION"));
            if (config.kind != "CONNECTION" && config.kind != "SMART")
            {
                return fail("kind must be CONNECTION or SMART (legacy aliases AFK and ACTIVE are accepted)");
            }

            config.host = data.value("host", "");
            if (config.host.empty())
            {
                return fail("data.host is required");
            }

            const int port = data.value("port", 25565);
            if (port <= 0 || port > 65535)
            {
                return fail("data.port must be between 1 and 65535");
            }
            config.port = static_cast<unsigned short>(port);

            if (!data.contains("auth") || !data["auth"].is_object())
            {
                return fail("data.auth object is required");
            }
            const auto& auth = data["auth"];
            const bool has_offline = auth.contains("offline");
            const bool has_profile = auth.contains("profile");
            const bool has_token = auth.contains("token");

            if (static_cast<int>(has_offline) + static_cast<int>(has_profile) + static_cast<int>(has_token) != 1)
            {
                return fail("data.auth needs exactly one of offline, profile or token");
            }

            if (has_offline)
            {
                config.auth_kind = AuthKind::Offline;
                config.auth_value = auth.value("offline", "");
                if (config.auth_value.empty())
                {
                    return fail("offline needs a username");
                }
            }
            else if (has_profile)
            {
                // An empty profile name is valid: it is Botcraft's default
                // cache key ("botcraft_cached_credentials.json" -> "").
                config.auth_kind = AuthKind::MicrosoftProfile;
                config.auth_value = auth.value("profile", "");
            }
            else
            {
                config.auth_kind = AuthKind::MinecraftToken;
                config.auth_value = auth.value("token", "");
                if (config.auth_value.empty())
                {
                    return fail("token is empty");
                }
            }

            config.reconnect_delay_s = std::max(1, data.value("reconnect_delay", default_reconnect_delay_s_));

            const double low_health = data.value("low_health_disconnect", 0.0);
            if (low_health < 0.0 || low_health > 20.0)
            {
                return fail("low_health_disconnect must be between 0 (off) and 20");
            }
            config.low_health_disconnect = static_cast<float>(low_health);

            auto bot = std::make_shared<BotInstance>(std::move(config), bus_);
            bot->Start();

            {
                std::lock_guard<std::mutex> lock(mutex_);
                bots_[bot_id] = std::move(bot);
            }

            reply["ok"] = true;
            return reply.dump();
        }

        if (type == "bot.command")
        {
            auto bot = Find(bot_id);
            if (!bot)
            {
                return fail("unknown bot_id '" + bot_id + "'");
            }
            if (bot->Config().kind != "SMART")
            {
                return fail("CONNECTION bots do not run commands; use a SMART bot");
            }

            if (!message.contains("data") || !message["data"].is_object())
            {
                return fail("data object is required");
            }
            const auto& data = message["data"];

            BotCommand command;
            command.action = data.value("action", "");

            if (command.action.empty())
            {
                return fail("data.action is required");
            }
            else if (command.action == "follow")
            {
                command.player = data.value("player", "");
                if (command.player.empty())
                {
                    return fail("follow needs a player name");
                }
            }
            else if (command.action == "goto")
            {
                if (!data.contains("x") || !data.contains("y") || !data.contains("z"))
                {
                    return fail("goto needs x, y and z");
                }
                command.x = data["x"].get<double>();
                command.y = data["y"].get<double>();
                command.z = data["z"].get<double>();
                command.has_position = true;
            }
            else if (command.action == "say")
            {
                command.message = data.value("message", "");
                if (command.message.empty())
                {
                    return fail("say needs a message");
                }
            }
            else if (command.action == "cancel")
            {
                // Clears queued commands and stops the current long action in
                // BotInstance::Enqueue.
            }
            else if (command.action != "unfollow")
            {
                return fail("unknown action '" + command.action + "'");
            }

            bot->Enqueue(std::move(command));
            reply["ok"] = true;
            return reply.dump();
        }

        if (type == "bot.stop")
        {
            std::shared_ptr<BotInstance> bot;
            {
                std::lock_guard<std::mutex> lock(mutex_);
                const auto it = bots_.find(bot_id);
                if (it == bots_.end())
                {
                    return fail("unknown bot_id '" + bot_id + "'");
                }
                bot = it->second;
                bots_.erase(it);
            }

            bot->Stop();
            reply["ok"] = true;
            return reply.dump();
        }

        return fail("unknown type '" + type + "'");
    }

    void BotRegistry::StopAll()
    {
        auth_.StopAll();

        std::vector<std::shared_ptr<BotInstance>> bots;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            bots.reserve(bots_.size());
            for (auto& entry : bots_)
            {
                bots.push_back(std::move(entry.second));
            }
            bots_.clear();
        }

        for (const auto& bot : bots)
        {
            bot->Stop();
        }
    }

    std::shared_ptr<BotInstance> BotRegistry::Find(const std::string& bot_id) const
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto it = bots_.find(bot_id);
        return it == bots_.end() ? nullptr : it->second;
    }
} // namespace botserver
