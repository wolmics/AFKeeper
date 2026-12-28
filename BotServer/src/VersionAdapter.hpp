// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

// Version adapters: the packets BotServer reads changed shape between
// Minecraft versions. Everything that depends on PROTOCOL_VERSION for chat,
// disconnect reasons and positions lives here, so the bot code sees one shape
// for every version. Reconnecting and health need no adapter: the health
// packet has the same fields in all versions Botcraft supports.

#include <protocolCraft/Packets/Configuration/Clientbound/ClientboundDisconnectPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundDisconnectPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundDisguisedChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerPositionPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundSystemChatPacket.hpp>
#include <protocolCraft/Packets/Login/Clientbound/ClientboundLoginDisconnectPacket.hpp>

#include "ChatText.hpp"

#include <optional>
#include <string>

namespace botserver
{
    namespace adapter
    {
        /// One chat line, independent of the Minecraft version.
        struct ChatLine
        {
            bool system = false;
            /// Look the name up in the tab list when set.
            std::optional<ProtocolCraft::UUID> sender_uuid;
            /// Name sent in the packet itself (1.19 and older), used as a fallback.
            std::string sender_name;
            std::string message;
        };

        struct PositionUpdate
        {
            double x = 0.0;
            double y = 0.0;
            double z = 0.0;
            // The value is an offset from the current position when set.
            bool relative_x = false;
            bool relative_y = false;
            bool relative_z = false;
        };

#if PROTOCOL_VERSION < 759 /* < 1.19 */
        /// One packet carries player chat (0), system messages (1) and the
        /// action bar (2).
        inline ChatLine ReadChat(const ProtocolCraft::ClientboundChatPacket& packet)
        {
            ChatLine line;
            const Component component = ToComponent(packet.GetMessage());
            // Player chat names the sender and the message separately. Anything
            // else (server messages, chat plugins) is shown as it was sent.
            const bool player_chat = packet.GetType() == 0 && component.is_object()
                && component.value("translate", Component()) == "chat.type.text"
                && component.contains("with") && component["with"].is_array()
                && component["with"].size() > 1;
            line.system = !player_chat;
            if (player_chat)
            {
                line.sender_name = Render(component["with"][0]);
                line.message = Render(component["with"][1]);
            }
            else
            {
                line.message = Render(component);
            }
#if PROTOCOL_VERSION > 717 /* > 1.15.2 */
            if (!line.system)
            {
                line.sender_uuid = packet.GetSender();
            }
#endif
            return line;
        }
#else
        inline ChatLine ReadChat(const ProtocolCraft::ClientboundPlayerChatPacket& packet)
        {
            ChatLine line;
#if PROTOCOL_VERSION < 760 /* < 1.19.1 */
            line.sender_uuid = packet.GetSender().GetUuid();
            line.sender_name = ChatText(packet.GetSender().GetName());
            line.message = ChatText(packet.GetSignedContent());
#elif PROTOCOL_VERSION < 761 /* < 1.19.3 */
            line.sender_uuid = packet.GetMessage().GetSignedHeader().GetSender();
            line.message = packet.GetMessage().GetSignedBody().GetContent().GetPlain();
#else
            line.sender_uuid = packet.GetSender();
            line.message = packet.GetBody().GetContent();
#endif
            return line;
        }

        inline ChatLine ReadChat(const ProtocolCraft::ClientboundSystemChatPacket& packet)
        {
            ChatLine line;
            line.system = true;
            line.message = ChatText(packet.GetContent());
            return line;
        }

#if PROTOCOL_VERSION > 760 /* > 1.19.2 */
        /// Chat without a signature, such as /say from the server console.
        inline ChatLine ReadChat(const ProtocolCraft::ClientboundDisguisedChatPacket& packet)
        {
            ChatLine line;
            line.system = true;
            line.message = "[" + ChatText(packet.GetChatType().GetName()) + "] "
                + ChatText(packet.GetMessage());
            return line;
        }
#endif
#endif

        inline PositionUpdate ReadPosition(const ProtocolCraft::ClientboundPlayerPositionPacket& packet)
        {
            PositionUpdate update;
#if PROTOCOL_VERSION > 767 /* > 1.21.1 */
            const auto& position = packet.GetChange().GetPosition();
            update.x = position[0];
            update.y = position[1];
            update.z = position[2];
            const int relatives = packet.GetRelatives();
#else
            update.x = packet.GetX();
            update.y = packet.GetY();
            update.z = packet.GetZ();
            const int relatives = packet.GetRelativeArguments();
#endif
            update.relative_x = (relatives & 1) != 0;
            update.relative_y = (relatives & 2) != 0;
            update.relative_z = (relatives & 4) != 0;
            return update;
        }

        inline std::string DisconnectReason(const ProtocolCraft::ClientboundDisconnectPacket& packet)
        {
            return ChatText(packet.GetReason());
        }

        inline std::string DisconnectReason(const ProtocolCraft::ClientboundLoginDisconnectPacket& packet)
        {
#if PROTOCOL_VERSION < 765 /* < 1.20.3 */
            return ChatText(packet.GetReason());
#else
            return Render(ParseComponent(packet.GetReason()));
#endif
        }

#if PROTOCOL_VERSION > 763 /* > 1.20.1 */
        inline std::string DisconnectReason(const ProtocolCraft::ClientboundDisconnectConfigurationPacket& packet)
        {
            return ChatText(packet.GetReason());
        }
#endif
    } // namespace adapter
} // namespace botserver
