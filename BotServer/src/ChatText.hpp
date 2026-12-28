// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

// Turns Minecraft text components into plain text. Botcraft's Chat::GetText()
// only reads "text" fields, so everything the server sends as a translation
// key (/say, joins, deaths, most kick reasons) would be empty.

#include <protocolCraft/Types/Chat/Chat.hpp>

#include <nlohmann/json.hpp>

#include <map>
#include <string>
#include <vector>

namespace botserver
{
    namespace adapter
    {
        using Component = nlohmann::json;

        /// Undo the {"type", "content", "name"} wrapper around serialized NBT.
        inline Component Unwrap(const Component& value)
        {
            if (value.is_array())
            {
                Component output = Component::array();
                for (const auto& item : value)
                {
                    output.push_back(Unwrap(item));
                }
                return output;
            }
            if (!value.is_object())
            {
                return value;
            }
            if (value.size() == 3 && value.contains("content") && value.contains("name")
                && value.contains("type") && value["type"].is_string())
            {
                return Unwrap(value["content"]);
            }
            Component output = Component::object();
            for (const auto& [key, item] : value.items())
            {
                output[key] = Unwrap(item);
            }
            return output;
        }

        /// Parse a JSON text component; anything else is taken as plain text.
        inline Component ParseComponent(const std::string& text)
        {
            Component parsed = Component::parse(text, nullptr, false);
            return parsed.is_discarded() ? Component(text) : parsed;
        }

        /// Text components are JSON before 1.20.3 and NBT from there on.
        inline Component ToComponent(const ProtocolCraft::Chat& chat)
        {
#if PROTOCOL_VERSION < 765 /* < 1.20.3 */
            return ParseComponent(chat.GetRawText());
#else
            return Unwrap(ParseComponent(chat.Serialize().Dump()));
#endif
        }

        /// English text of the messages bots commonly see. Other keys are shown
        /// with their arguments instead of being dropped.
        inline const std::map<std::string, std::string>& Translations()
        {
            static const std::map<std::string, std::string> translations = {
                { "chat.type.text", "<%s> %s" },
                { "chat.type.announcement", "[%s] %s" },
                { "chat.type.emote", "* %s %s" },
                { "chat.type.admin", "[%s: %s]" },
                { "chat.type.advancement.task", "%s has made the advancement %s" },
                { "chat.type.advancement.goal", "%s has reached the goal %s" },
                { "chat.type.advancement.challenge", "%s has completed the challenge %s" },
                { "commands.message.display.incoming", "%s whispers to you: %s" },
                { "commands.message.display.outgoing", "You whisper to %s: %s" },
                { "multiplayer.player.joined", "%s joined the game" },
                { "multiplayer.player.joined.renamed", "%s (formerly known as %s) joined the game" },
                { "multiplayer.player.left", "%s left the game" },
                { "multiplayer.disconnect.kicked", "Kicked by an operator" },
                { "multiplayer.disconnect.banned", "You are banned from this server" },
                { "multiplayer.disconnect.banned.reason", "You are banned from this server. Reason: %s" },
                { "multiplayer.disconnect.not_whitelisted", "You are not white-listed on this server!" },
                { "multiplayer.disconnect.server_full", "The server is full!" },
                { "multiplayer.disconnect.server_shutdown", "Server closed" },
                { "multiplayer.disconnect.duplicate_login", "You logged in from another location" },
                { "multiplayer.disconnect.idling", "You have been idle for too long!" },
                { "multiplayer.disconnect.flying", "Flying is not enabled on this server" },
                { "multiplayer.disconnect.incompatible", "Incompatible client! Please use %s" },
                { "multiplayer.disconnect.outdated_client", "Incompatible client! Please use %s" },
                { "multiplayer.disconnect.outdated_server", "Incompatible client! Please use %s" },
                { "multiplayer.disconnect.unverified_username", "Failed to verify username!" },
                { "disconnect.timeout", "Timed out" },
                { "death.attack.generic", "%s died" },
                { "death.attack.genericKill", "%s was killed" },
                { "death.attack.outOfWorld", "%s fell out of the world" },
                { "death.attack.fall", "%s hit the ground too hard" },
                { "death.fell.accident.generic", "%s fell from a high place" },
                { "death.attack.drown", "%s drowned" },
                { "death.attack.starve", "%s starved to death" },
                { "death.attack.lava", "%s tried to swim in lava" },
                { "death.attack.onFire", "%s burned to death" },
                { "death.attack.inFire", "%s went up in flames" },
                { "death.attack.mob", "%s was slain by %s" },
                { "death.attack.player", "%s was slain by %s" },
                { "death.attack.arrow", "%s was shot by %s" },
                { "death.attack.explosion", "%s blew up" },
                { "death.attack.explosion.player", "%s was blown up by %s" },
            };
            return translations;
        }

        inline std::string Render(const Component& component, int depth = 0)
        {
            // Components come from the game server; do not follow them forever.
            if (depth > 32)
            {
                return "";
            }
            if (component.is_string())
            {
                return component.get<std::string>();
            }
            if (component.is_number() || component.is_boolean())
            {
                return component.dump();
            }

            std::string output;
            if (component.is_array())
            {
                for (const auto& item : component)
                {
                    output += Render(item, depth + 1);
                }
                return output;
            }
            if (!component.is_object())
            {
                return output;
            }

            if (component.contains("text"))
            {
                output += Render(component["text"], depth + 1);
            }
            else if (component.contains("translate") && component["translate"].is_string())
            {
                const std::string key = component["translate"].get<std::string>();
                std::vector<std::string> arguments;
                if (component.contains("with") && component["with"].is_array())
                {
                    for (const auto& item : component["with"])
                    {
                        arguments.push_back(Render(item, depth + 1));
                    }
                }

                const auto known = Translations().find(key);
                if (known != Translations().end())
                {
                    const std::string& format = known->second;
                    size_t next = 0;
                    for (size_t i = 0; i < format.size(); ++i)
                    {
                        if (format.compare(i, 2, "%s") == 0)
                        {
                            output += next < arguments.size() ? arguments[next] : "";
                            ++next;
                            ++i;
                        }
                        else
                        {
                            output += format[i];
                        }
                    }
                }
                else if (component.contains("fallback") && component["fallback"].is_string())
                {
                    output += component["fallback"].get<std::string>();
                }
                else
                {
                    output += key;
                    for (size_t i = 0; i < arguments.size(); ++i)
                    {
                        output += (i == 0 ? ": " : ", ") + arguments[i];
                    }
                }
            }
            else if (component.contains(""))
            {
                // NBT lists wrap plain strings between compounds like this.
                output += Render(component[""], depth + 1);
            }

            if (component.contains("extra"))
            {
                output += Render(component["extra"], depth + 1);
            }
            return output;
        }

        inline std::string ChatText(const ProtocolCraft::Chat& chat)
        {
            return Render(ToComponent(chat));
        }
    } // namespace adapter
} // namespace botserver
