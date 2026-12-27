// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#include "BotInstance.hpp"

#include <nlohmann/json.hpp>

#include <botcraft/AI/SimpleBehaviourClient.hpp>
#include <botcraft/AI/Tasks/PathfindingTask.hpp>
#include <botcraft/Game/Entities/EntityManager.hpp>
#include <botcraft/Game/Entities/LocalPlayer.hpp>
#include <botcraft/Game/Entities/entities/Entity.hpp>
#include <botcraft/Game/Entities/entities/player/PlayerEntity.hpp>
#include <botcraft/Game/Vector3.hpp>
#include <botcraft/Network/NetworkManager.hpp>
#include <botcraft/Utilities/Logger.hpp>

#include <protocolCraft/Packets/Game/Clientbound/ClientboundDisconnectPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundSystemChatPacket.hpp>
#include <protocolCraft/Packets/Login/Clientbound/ClientboundLoginDisconnectPacket.hpp>
#if PROTOCOL_VERSION > 763 /* > 1.20.1 */
#include <protocolCraft/Packets/Configuration/Clientbound/ClientboundDisconnectPacket.hpp>
#endif

#include <algorithm>
#include <cctype>
#include <cmath>
#include <optional>
#include <sstream>
#include <utility>

namespace botserver
{
    namespace
    {
        bool IEquals(std::string left, std::string right)
        {
            const auto lower = [](std::string& value) {
                std::transform(value.begin(), value.end(), value.begin(),
                    [](const unsigned char c) { return static_cast<char>(std::tolower(c)); });
            };
            lower(left);
            lower(right);
            return left == right;
        }

        std::string ChatText(const ProtocolCraft::Chat& chat)
        {
            const std::string text = chat.GetText();
            return text.empty() ? chat.Serialize().Dump() : text;
        }
    } // namespace

    /// Botcraft client with the packet hooks we care about. Everything it
    /// knows is pushed to the EventBus; the network thread never touches the
    /// bot's queue or snapshot.
    class BotClient : public Botcraft::SimpleBehaviourClient
    {
    public:
        BotClient(std::string bot_id, EventBus& bus) :
            Botcraft::SimpleBehaviourClient(),
            bot_id_(std::move(bot_id)),
            bus_(bus)
        {
        }

        bool IsInPlay() const
        {
            const auto network_manager = GetNetworkManager();
            return network_manager &&
                network_manager->GetConnectionState() == ProtocolCraft::ConnectionState::Play;
        }

        std::string GetKickReason() const
        {
            std::lock_guard<std::mutex> lock(reason_mutex_);
            return kick_reason_;
        }

    protected:
        using Botcraft::SimpleBehaviourClient::Handle;

        void Handle(ProtocolCraft::ClientboundPlayerChatPacket& packet) override
        {
            Botcraft::SimpleBehaviourClient::Handle(packet);

            std::string sender = GetPlayerName(packet.GetSender());
            if (sender.empty())
            {
                sender = "?";
            }

            Emit("event.chat", {
                { "sender", sender },
                { "message", packet.GetBody().GetContent() }
            });
        }

        void Handle(ProtocolCraft::ClientboundSystemChatPacket& packet) override
        {
            Botcraft::SimpleBehaviourClient::Handle(packet);

            const std::string message = packet.GetContent().GetText();
            if (message.empty())
            {
                return;
            }

            Emit("event.chat", {
                { "sender", "" },
                { "message", message },
                { "system", true }
            });
        }

        void Handle(ProtocolCraft::ClientboundDisconnectPacket& packet) override
        {
            SetKickReason(ChatText(packet.GetReason()));
            Botcraft::SimpleBehaviourClient::Handle(packet);
        }

        void Handle(ProtocolCraft::ClientboundLoginDisconnectPacket& packet) override
        {
#if PROTOCOL_VERSION < 765 /* < 1.20.3 */
            SetKickReason(ChatText(packet.GetReason()));
#else
            SetKickReason(packet.GetReason());
#endif
            Botcraft::SimpleBehaviourClient::Handle(packet);
        }

#if PROTOCOL_VERSION > 763 /* > 1.20.1 */
        void Handle(ProtocolCraft::ClientboundDisconnectConfigurationPacket& packet) override
        {
            SetKickReason(ChatText(packet.GetReason()));
            Botcraft::SimpleBehaviourClient::Handle(packet);
        }
#endif

    private:
        void SetKickReason(const std::string& reason)
        {
            {
                std::lock_guard<std::mutex> lock(reason_mutex_);
                kick_reason_ = reason;
            }

            Emit("event.kicked", { { "reason", reason } });
        }

        void Emit(const std::string& type, nlohmann::json data)
        {
            const nlohmann::json event = {
                { "type", type },
                { "bot_id", bot_id_ },
                { "data", std::move(data) }
            };
            bus_.Push(event.dump());
        }

        const std::string bot_id_;
        EventBus& bus_;

        mutable std::mutex reason_mutex_;
        std::string kick_reason_;
    };

    BotInstance::BotInstance(BotConfig config, EventBus& bus) :
        config_(std::move(config)),
        bus_(bus),
        active_(config_.kind == "ACTIVE")
    {
    }

    BotInstance::~BotInstance()
    {
        Stop();
    }

    void BotInstance::Start()
    {
        thread_ = std::thread(&BotInstance::Run, this);
    }

    void BotInstance::Stop()
    {
        stop_ = true;
        commands_condition_.notify_all();

        if (thread_.joinable() && thread_.get_id() != std::this_thread::get_id())
        {
            thread_.join();
        }
    }

    void BotInstance::Enqueue(BotCommand command)
    {
        {
            std::lock_guard<std::mutex> lock(commands_mutex_);
            commands_.push_back(std::move(command));
        }
        commands_condition_.notify_one();
    }

    BotSnapshot BotInstance::Snapshot() const
    {
        std::lock_guard<std::mutex> lock(snapshot_mutex_);
        return snapshot_;
    }

    void BotInstance::Run()
    {
        Botcraft::Logger::GetInstance().RegisterThread("bot " + config_.id);
        const std::string address = config_.host + ":" + std::to_string(config_.port);

        while (!stop_)
        {
            low_health_stop_ = false;
            stop_reason_.clear();
            SetState("connecting", "");
            EmitStatus();

            std::string failure;

            try
            {
                BotClient client(config_.id, bus_);
                client.SetAutoRespawn(true);

                LOG_INFO("[" << config_.id << "] connecting to " << address);
                switch (config_.auth_kind)
                {
                case AuthKind::Offline:
                    client.Connect(address, config_.auth_value);
                    break;
                case AuthKind::MicrosoftProfile:
                    client.ConnectMicrosoft(address, config_.auth_value);
                    break;
                case AuthKind::MinecraftToken:
                    client.ConnectMinecraftToken(address, config_.auth_value);
                    break;
                }

                const auto connect_start = std::chrono::steady_clock::now();
                bool timed_out = false;
                while (!stop_ && !client.GetShouldBeClosed() && !client.IsInPlay())
                {
                    if (std::chrono::steady_clock::now() - connect_start > std::chrono::seconds(45))
                    {
                        timed_out = true;
                        break;
                    }
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
                }

                if (stop_)
                {
                    client.Disconnect();
                    break;
                }

                if (timed_out)
                {
                    failure = "connection timeout";
                }
                else if (client.GetShouldBeClosed())
                {
                    failure = client.GetKickReason();
                    if (failure.empty())
                    {
                        failure = "disconnected during login";
                    }
                }
                else
                {
                    UpdateSnapshot(client);
                    SetState("connected", "");
                    EmitStatus();
                    LOG_INFO("[" << config_.id << "] connected as " << client.GetNetworkManager()->GetMyName());

                    if (active_)
                    {
                        RunActive(client);
                    }
                    else
                    {
                        RunAfk(client);
                    }

                    failure = client.GetKickReason();
                }

                client.Disconnect();
            }
            catch (const std::exception& exception)
            {
                failure = exception.what();
                LOG_ERROR("[" << config_.id << "] " << failure);
            }
            catch (...)
            {
                failure = "unknown error";
                LOG_ERROR("[" << config_.id << "] unknown error");
            }

            if (stop_ || low_health_stop_)
            {
                break;
            }

            SetState("reconnecting", failure.empty() ? "connection lost" : failure);
            EmitStatus();
            LOG_WARNING("[" << config_.id << "] reconnecting in " << config_.reconnect_delay_s << "s");

            for (int i = 0; i < config_.reconnect_delay_s * 10 && !stop_; ++i)
            {
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
            }
        }

        following_ = false;
        follow_target_.clear();
        SetState("stopped", stop_reason_);
        EmitStatus();
    }

    void BotInstance::RunAfk(BotClient& client)
    {
        auto last_status = std::chrono::steady_clock::now();
        while (!stop_ && !client.GetShouldBeClosed())
        {
            UpdateSnapshot(client);
            if (LowHealthReached(client))
            {
                break;
            }

            const auto now = std::chrono::steady_clock::now();
            if (now - last_status >= std::chrono::seconds(1))
            {
                EmitStatus();
                last_status = now;
            }

            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
    }

    void BotInstance::RunActive(BotClient& client)
    {
        auto last_status = std::chrono::steady_clock::now();
        while (!stop_ && !client.GetShouldBeClosed())
        {
            BotCommand command;
            if (NextCommand(command, std::chrono::milliseconds(150)))
            {
                HandleCommand(client, command);
            }

            if (!client.IsInPlay())
            {
                break;
            }

            if (following_)
            {
                FollowStep(client);
            }

            UpdateSnapshot(client);
            if (LowHealthReached(client))
            {
                break;
            }

            const auto now = std::chrono::steady_clock::now();
            if (now - last_status >= std::chrono::seconds(1))
            {
                EmitStatus();
                last_status = now;
            }
        }
    }

    void BotInstance::HandleCommand(BotClient& client, const BotCommand& command)
    {
        if (command.action == "follow")
        {
            if (command.player.empty())
            {
                LOG_WARNING("[" << config_.id << "] follow without a player name");
                return;
            }

            follow_target_ = command.player;
            following_ = true;
            LOG_INFO("[" << config_.id << "] following " << follow_target_);
        }
        else if (command.action == "unfollow")
        {
            following_ = false;
            follow_target_.clear();
            LOG_INFO("[" << config_.id << "] stopped following");
        }
        else if (command.action == "goto")
        {
            if (!command.has_position)
            {
                LOG_WARNING("[" << config_.id << "] goto without x/y/z");
                return;
            }

            following_ = false;
            const Botcraft::Position goal(
                static_cast<int>(std::floor(command.x)),
                static_cast<int>(std::floor(command.y)),
                static_cast<int>(std::floor(command.z)));

            LOG_INFO("[" << config_.id << "] going to " << goal);
            client.SyncAction(10000,
                [](Botcraft::BehaviourClient& c, const Botcraft::Position& g) {
                    return Botcraft::GoTo(c, g, 0);
                }, goal);
        }
        else if (command.action == "say")
        {
            client.SendChatMessage(command.message);
        }
        else
        {
            LOG_WARNING("[" << config_.id << "] unknown command '" << command.action << "'");
        }
    }

    void BotInstance::FollowStep(BotClient& client)
    {
        auto entity_manager = client.GetEntityManager();
        auto local_player = client.GetLocalPlayer();
        if (!entity_manager || !local_player)
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            return;
        }

        std::optional<Botcraft::Vector3<double>> target_position;
        {
            const auto entities = entity_manager->GetEntities();
            for (const auto& [id, entity] : *entities)
            {
                if (!entity || entity->GetType() != Botcraft::EntityType::Player)
                {
                    continue;
                }

                const auto player = std::static_pointer_cast<Botcraft::PlayerEntity>(entity);
                if (IEquals(player->GetName(), follow_target_))
                {
                    target_position = player->GetPosition();
                    break;
                }
            }
        }

        if (!target_position)
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(500));
            return;
        }

        const auto me = local_player->GetPosition();
        const double dx = target_position->x - me.x;
        const double dz = target_position->z - me.z;

        if (std::sqrt(dx * dx + dz * dz) > 3.0 || std::abs(target_position->y - me.y) > 3.0)
        {
            const Botcraft::Position goal(
                static_cast<int>(std::floor(target_position->x)),
                static_cast<int>(std::floor(target_position->y)),
                static_cast<int>(std::floor(target_position->z)));

            // Bounded SyncAction: it drives Botcraft's behaviour thread and
            // returns periodically so the command queue stays responsive.
            client.SyncAction(2000,
                [](Botcraft::BehaviourClient& c, const Botcraft::Position& g) {
                    return Botcraft::GoTo(c, g, 2, 1);
                }, goal);
        }
        else
        {
            std::this_thread::sleep_for(std::chrono::milliseconds(300));
        }
    }

    void BotInstance::UpdateSnapshot(BotClient& client)
    {
        BotSnapshot snapshot;
        {
            std::lock_guard<std::mutex> lock(snapshot_mutex_);
            snapshot = snapshot_;
        }

        if (const auto network_manager = client.GetNetworkManager())
        {
            snapshot.name = network_manager->GetMyName();
        }

        if (const auto local_player = client.GetLocalPlayer())
        {
            snapshot.health = local_player->GetHealth();
            const auto position = local_player->GetPosition();
            snapshot.x = position.x;
            snapshot.y = position.y;
            snapshot.z = position.z;
            snapshot.has_position = true;
        }

        snapshot.following = following_;

        {
            std::lock_guard<std::mutex> lock(snapshot_mutex_);
            snapshot_ = snapshot;
        }
    }

    bool BotInstance::LowHealthReached(BotClient& client)
    {
        if (config_.low_health_disconnect <= 0.0f)
        {
            return false;
        }

        const auto local_player = client.GetLocalPlayer();
        if (!local_player)
        {
            return false;
        }

        const float health = local_player->GetHealth();
        if (health <= 0.0f || health > config_.low_health_disconnect)
        {
            return false;
        }

        low_health_stop_ = true;
        std::ostringstream reason;
        reason << "disconnected at " << health << " health (threshold "
            << config_.low_health_disconnect << ")";
        stop_reason_ = reason.str();
        LOG_WARNING("[" << config_.id << "] " << stop_reason_);
        return true;
    }

    bool BotInstance::NextCommand(BotCommand& command, const std::chrono::milliseconds timeout)
    {
        std::unique_lock<std::mutex> lock(commands_mutex_);
        commands_condition_.wait_for(lock, timeout, [this]() {
            return stop_ || !commands_.empty();
        });

        if (commands_.empty())
        {
            return false;
        }

        command = std::move(commands_.front());
        commands_.pop_front();
        return true;
    }

    void BotInstance::SetState(const std::string& state, const std::string& error)
    {
        std::lock_guard<std::mutex> lock(snapshot_mutex_);
        snapshot_.state = state;
        snapshot_.error = error;
    }

    void BotInstance::EmitStatus()
    {
        BotSnapshot snapshot;
        {
            std::lock_guard<std::mutex> lock(snapshot_mutex_);
            snapshot = snapshot_;
        }

        nlohmann::json data = {
            { "state", snapshot.state },
            { "name", snapshot.name },
            { "health", snapshot.health },
            { "following", snapshot.following }
        };
        if (!snapshot.error.empty())
        {
            data["error"] = snapshot.error;
        }
        if (snapshot.has_position)
        {
            data["pos"] = { snapshot.x, snapshot.y, snapshot.z };
        }
        else
        {
            data["pos"] = nullptr;
        }

        const nlohmann::json event = {
            { "type", "event.status" },
            { "bot_id", config_.id },
            { "data", std::move(data) }
        };
        bus_.Push(event.dump());
    }
} // namespace botserver
