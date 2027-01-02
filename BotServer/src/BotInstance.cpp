// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#include "BotInstance.hpp"
#include "VersionAdapter.hpp"

#include <nlohmann/json.hpp>

#include <botcraft/AI/SimpleBehaviourClient.hpp>
#include <botcraft/AI/Tasks/PathfindingTask.hpp>
#include <botcraft/Game/ConnectionClient.hpp>
#include <botcraft/Game/ManagersClient.hpp>
#include <botcraft/Game/Entities/EntityManager.hpp>
#include <botcraft/Game/Entities/LocalPlayer.hpp>
#include <botcraft/Game/Entities/entities/Entity.hpp>
#include <botcraft/Game/Entities/entities/player/PlayerEntity.hpp>
#include <botcraft/Game/Vector3.hpp>
#include <botcraft/Network/NetworkManager.hpp>
#include <botcraft/Utilities/Logger.hpp>

#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerInfoPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerInfoRemovePacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerInfoUpdatePacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundSetHealthPacket.hpp>
#include <protocolCraft/Packets/Game/Serverbound/ServerboundAcceptTeleportationPacket.hpp>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <map>
#include <memory>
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

        /// Packet hooks shared by the light connection client and the full
        /// Smart client. TClient is Botcraft::ConnectionClient (no world, no
        /// physics, no behaviour tree) or Botcraft::SimpleBehaviourClient.
        /// (Named TClient, not Base: Botcraft's GenericHandler has a private
        /// Base typedef that MSVC then picks up in qualified lookups.)
        template <typename TClient>
        class BotClientBase : public TClient, public BotClientOps
        {
        public:
            BotClientBase(std::string bot_id, EventBus& bus) :
                TClient(),
                bot_id_(std::move(bot_id)),
                bus_(bus)
            {
            }

            ~BotClientBase() override = default;

            void Connect(const std::string& address, const AuthKind auth_kind,
                const std::string& auth_value) override
            {
                switch (auth_kind)
                {
                case AuthKind::Offline:
                    TClient::Connect(address, auth_value);
                    break;
                case AuthKind::MinecraftToken:
                    TClient::ConnectMinecraftToken(address, auth_value);
                    break;
                }
            }

            void Disconnect() override
            {
                TClient::Disconnect();
            }

            bool IsInPlay() const override
            {
                const auto network_manager = TClient::GetNetworkManager();
                return network_manager &&
                    network_manager->GetConnectionState() == ProtocolCraft::ConnectionState::Play;
            }

            bool ShouldBeClosed() const override
            {
                if (TClient::GetShouldBeClosed())
                {
                    return true;
                }
                // A server that crashes or a lost line sends no disconnect packet.
                const auto network_manager = TClient::GetNetworkManager();
                return network_manager && network_manager->IsConnectionClosed();
            }

            std::string KickReason() const override
            {
                std::lock_guard<std::mutex> lock(reason_mutex_);
                return kick_reason_;
            }

            std::string Name() const override
            {
                const auto network_manager = TClient::GetNetworkManager();
                return network_manager ? network_manager->GetMyName() : std::string();
            }

            bool Health(float& health) const override
            {
                std::lock_guard<std::mutex> lock(health_mutex_);
                if (!has_health_)
                {
                    return false;
                }
                health = health_;
                return true;
            }

            bool Position(double& x, double& y, double& z) const override
            {
                std::lock_guard<std::mutex> lock(position_mutex_);
                if (!has_position_)
                {
                    return false;
                }
                x = x_;
                y = y_;
                z = z_;
                return true;
            }

            void SendChatMessage(const std::string& message) override
            {
#if PROTOCOL_VERSION > 758 /* > 1.18.2 */
                // Commands have their own packet since 1.19; a chat message
                // starting with '/' would be shown as plain text.
                if (message.size() > 1 && message[0] == '/')
                {
                    TClient::SendChatCommand(message.substr(1));
                    return;
                }
#endif
                TClient::SendChatMessage(message);
            }

        protected:
            // No `using TClient::Handle;` here: MSVC rejects it for handlers
            // that inherit their overload set through ProtocolCraft's
            // GenericHandler. Virtual dispatch through ProtocolCraft::Handler
            // still reaches the base overrides; the Smart client delegates
            // the player-info hooks to ManagersClient itself.
            virtual std::string ResolvePlayerName(const ProtocolCraft::UUID& uuid) const
            {
                std::lock_guard<std::mutex> lock(names_mutex_);
                const auto it = player_names_.find(uuid);
                return it == player_names_.end() ? std::string() : it->second;
            }

#if PROTOCOL_VERSION < 759 /* < 1.19 */
            void Handle(ProtocolCraft::ClientboundChatPacket& packet) override
            {
                EmitChat(adapter::ReadChat(packet));
            }
#else
            void Handle(ProtocolCraft::ClientboundPlayerChatPacket& packet) override
            {
                EmitChat(adapter::ReadChat(packet));
            }

            void Handle(ProtocolCraft::ClientboundSystemChatPacket& packet) override
            {
                EmitChat(adapter::ReadChat(packet));
            }

#if PROTOCOL_VERSION > 760 /* > 1.19.2 */
            void Handle(ProtocolCraft::ClientboundDisguisedChatPacket& packet) override
            {
                EmitChat(adapter::ReadChat(packet));
            }
#endif
#endif

#if PROTOCOL_VERSION < 761 /* < 1.19.3 */
            void Handle(ProtocolCraft::ClientboundPlayerInfoPacket& packet) override
            {
                std::lock_guard<std::mutex> lock(names_mutex_);
                if (packet.GetAction() == ProtocolCraft::PlayerInfoAction::RemovePlayer)
                {
                    for (const auto& [uuid, info] : packet.GetEntries())
                    {
                        player_names_.erase(uuid);
                    }
                }
                else if (packet.GetAction() == ProtocolCraft::PlayerInfoAction::AddPlayer)
                {
                    for (const auto& [uuid, info] : packet.GetEntries())
                    {
                        player_names_[uuid] = info.GetName();
                        if (info.GetDisplayName().has_value())
                        {
                            SetDisplayName(uuid, info.GetDisplayName().value());
                        }
                    }
                }
                else if (packet.GetAction() == ProtocolCraft::PlayerInfoAction::UpdateDisplayName)
                {
                    for (const auto& [uuid, info] : packet.GetEntries())
                    {
                        if (info.GetDisplayName().has_value())
                        {
                            SetDisplayName(uuid, info.GetDisplayName().value());
                        }
                    }
                }
            }
#else
            void Handle(ProtocolCraft::ClientboundPlayerInfoRemovePacket& packet) override
            {
                std::lock_guard<std::mutex> lock(names_mutex_);
                for (const auto& uuid : packet.GetProfileIds())
                {
                    player_names_.erase(uuid);
                }
            }

            void Handle(ProtocolCraft::ClientboundPlayerInfoUpdatePacket& packet) override
            {
                std::lock_guard<std::mutex> lock(names_mutex_);
                for (const auto& action : packet.GetActions())
                {
                    if (action == ProtocolCraft::PlayerInfoUpdateAction::AddPlayer)
                    {
                        for (const auto& [uuid, info] : packet.GetEntries())
                        {
                            player_names_[uuid] = info.game_profile.GetName();
                        }
                    }
                    else if (action == ProtocolCraft::PlayerInfoUpdateAction::UpdateDisplayName)
                    {
                        for (const auto& [uuid, info] : packet.GetEntries())
                        {
                            if (info.display_name.has_value())
                            {
                                SetDisplayName(uuid, info.display_name.value());
                            }
                        }
                    }
                }
            }
#endif

            void Handle(ProtocolCraft::ClientboundSetHealthPacket& packet) override
            {
                bool should_respawn = false;
                {
                    std::lock_guard<std::mutex> lock(health_mutex_);
                    health_ = packet.GetHealth();
                    has_health_ = true;
                    if (health_ <= 0.0f)
                    {
                        const auto now = std::chrono::steady_clock::now();
                        if (!respawn_asked_ || now - last_respawn_ > std::chrono::seconds(1))
                        {
                            last_respawn_ = now;
                            respawn_asked_ = true;
                            should_respawn = true;
                        }
                    }
                    else
                    {
                        respawn_asked_ = false;
                    }
                }

                // Both client kinds respawn on death. Botcraft's own
                // auto-respawn stays off so this happens exactly once.
                if (should_respawn)
                {
                    this->Respawn();
                }
            }

            void Handle(ProtocolCraft::ClientboundPlayerPositionPacket& packet) override
            {
                ConfirmTeleport(packet);

                const adapter::PositionUpdate update = adapter::ReadPosition(packet);
                std::lock_guard<std::mutex> lock(position_mutex_);
                x_ = (update.relative_x && has_position_) ? x_ + update.x : update.x;
                y_ = (update.relative_y && has_position_) ? y_ + update.y : update.y;
                z_ = (update.relative_z && has_position_) ? z_ + update.z : update.z;
                has_position_ = true;
            }

            /// ManagersClient leaves the teleport confirmation to its
            /// PhysicsManager; the light client confirms it itself.
            virtual void ConfirmTeleport(ProtocolCraft::ClientboundPlayerPositionPacket& packet)
            {
            }

            void Handle(ProtocolCraft::ClientboundDisconnectPacket& packet) override
            {
                SetKickReason(adapter::DisconnectReason(packet));
                // Same effect as ConnectionClient's handler; calling it through
                // the template base hits an MSVC lookup bug in GenericHandler.
                this->SetShouldBeClosed(true);
            }

            void Handle(ProtocolCraft::ClientboundLoginDisconnectPacket& packet) override
            {
                SetKickReason(adapter::DisconnectReason(packet));
                this->SetShouldBeClosed(true);
            }

#if PROTOCOL_VERSION > 763 /* > 1.20.1 */
            void Handle(ProtocolCraft::ClientboundDisconnectConfigurationPacket& packet) override
            {
                SetKickReason(adapter::DisconnectReason(packet));
                this->SetShouldBeClosed(true);
            }
#endif

        private:
            void EmitChat(const adapter::ChatLine& line)
            {
                if (line.system)
                {
                    if (!line.message.empty())
                    {
                        Emit("event.chat", {
                            { "sender", "" },
                            { "message", line.message },
                            { "system", true }
                        });
                    }
                    return;
                }

                std::string sender = line.sender_uuid ? ResolvePlayerName(*line.sender_uuid) : std::string();
                if (sender.empty())
                {
                    sender = line.sender_name.empty() ? "?" : line.sender_name;
                }
                Emit("event.chat", {
                    { "sender", sender },
                    { "message", line.message }
                });
            }

            /// Call with names_mutex_ held. Keeps the profile name when the
            /// display name has no text.
            void SetDisplayName(const ProtocolCraft::UUID& uuid, const ProtocolCraft::Chat& name)
            {
                const std::string text = adapter::ChatText(name);
                if (!text.empty())
                {
                    player_names_[uuid] = text;
                }
            }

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

            mutable std::mutex health_mutex_;
            float health_ = 0.0f;
            bool has_health_ = false;
            bool respawn_asked_ = false;
            std::chrono::steady_clock::time_point last_respawn_{};

            mutable std::mutex position_mutex_;
            double x_ = 0.0;
            double y_ = 0.0;
            double z_ = 0.0;
            bool has_position_ = false;

            mutable std::mutex names_mutex_;
            std::map<ProtocolCraft::UUID, std::string> player_names_;
        };
    } // namespace

    std::string McVersion()
    {
#ifdef BOTCRAFT_MC_VERSION
        return BOTCRAFT_MC_VERSION;
#else
        return "unknown";
#endif
    }

    std::vector<std::string> CapabilitiesForKind(const std::string& kind)
    {
        if (kind == "SMART")
        {
            return {
                "auto-respawn", "cancel", "chat-read", "chat-send", "commands",
                "follow", "goto", "low-health-disconnect", "reconnect", "say", "unfollow"
            };
        }
        return { "auto-respawn", "chat-read", "low-health-disconnect", "reconnect" };
    }

    /// Light client: keeps the connection alive and reads chat. It has no
    /// world, entity, inventory or physics managers and no behaviour tree.
    class ConnectionBotClient : public BotClientBase<Botcraft::ConnectionClient>
    {
    public:
        ConnectionBotClient(std::string bot_id, EventBus& bus) :
            BotClientBase<Botcraft::ConnectionClient>(std::move(bot_id), bus)
        {
        }

    protected:
        void ConfirmTeleport(ProtocolCraft::ClientboundPlayerPositionPacket& packet) override
        {
            if (const auto network_manager = GetNetworkManager())
            {
                auto confirm = std::make_shared<ProtocolCraft::ServerboundAcceptTeleportationPacket>();
                confirm->SetId_(packet.GetId_());
                network_manager->Send(confirm);
            }
        }
    };

    /// Full client: Botcraft's behaviour client with pathfinding and the
    /// command queue.
    class SmartBotClient : public BotClientBase<Botcraft::SimpleBehaviourClient>
    {
    public:
        SmartBotClient(std::string bot_id, EventBus& bus,
            std::atomic<bool>* cancel_flag) :
            BotClientBase<Botcraft::SimpleBehaviourClient>(std::move(bot_id), bus),
            cancel_flag_(cancel_flag)
        {
        }

        bool Position(double& x, double& y, double& z) const override
        {
            if (const auto local_player = GetLocalPlayer())
            {
                const auto position = local_player->GetPosition();
                x = position.x;
                y = position.y;
                z = position.z;
                return true;
            }
            return BotClientBase<Botcraft::SimpleBehaviourClient>::Position(x, y, z);
        }

        /// Called by Botcraft's movement loops while a SyncAction runs. A
        /// pending cancel swaps the behaviour tree to null; the running task
        /// then throws SwapTree and SyncAction returns within one tick.
        void Yield() override
        {
            if (cancel_flag_ != nullptr && cancel_flag_->exchange(false))
            {
                SetBehaviourTree(nullptr);
            }
            Botcraft::SimpleBehaviourClient::Yield();
        }

    protected:
        std::string ResolvePlayerName(const ProtocolCraft::UUID& uuid) const override
        {
            return Botcraft::ManagersClient::GetPlayerName(uuid);
        }

        // Keep Botcraft's own tab list in sync for Smart bots. Our chat hook
        // reads it through ResolvePlayerName; the light client uses its map.
#if PROTOCOL_VERSION < 761 /* < 1.19.3 */
        void Handle(ProtocolCraft::ClientboundPlayerInfoPacket& packet) override
        {
            Botcraft::ManagersClient::Handle(packet);
        }
#else
        void Handle(ProtocolCraft::ClientboundPlayerInfoRemovePacket& packet) override
        {
            Botcraft::ManagersClient::Handle(packet);
        }

        void Handle(ProtocolCraft::ClientboundPlayerInfoUpdatePacket& packet) override
        {
            Botcraft::ManagersClient::Handle(packet);
        }
#endif

    private:
        std::atomic<bool>* cancel_flag_;
    };

    BotInstance::BotInstance(BotConfig config, EventBus& bus) :
        config_(std::move(config)),
        bus_(bus)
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
        cancel_requested_ = true;
        commands_condition_.notify_all();

        if (thread_.joinable() && thread_.get_id() != std::this_thread::get_id())
        {
            thread_.join();
        }
    }

    void BotInstance::Enqueue(BotCommand command)
    {
        if (command.action == "cancel")
        {
            {
                std::lock_guard<std::mutex> lock(commands_mutex_);
                // Drop commands that were waiting; commands sent after the
                // cancel arrive after it in the queue and still run.
                commands_.clear();
                cancel_requested_ = true;
                commands_.push_back(std::move(command));
            }
            commands_condition_.notify_one();
            return;
        }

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

    namespace
    {
        /// The connection can close just before its last packet, which holds the
        /// kick reason, has been processed.
        std::string FinalReason(const BotClientOps& client)
        {
            for (int i = 0; i < 10 && client.KickReason().empty(); ++i)
            {
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
            return client.KickReason();
        }
    }

    void BotInstance::Run()
    {
        Botcraft::Logger::GetInstance().RegisterThread("bot " + config_.id);
        const std::string address = config_.host + ":" + std::to_string(config_.port);

        while (!stop_)
        {
            low_health_stop_ = false;
            stop_reason_.clear();
            following_ = false;
            follow_target_.clear();
            cancel_requested_ = false;
            SetState("connecting", "");
            EmitStatus();

            std::string failure;

            try
            {
                std::unique_ptr<BotClientOps> client;
                if (config_.kind == "SMART")
                {
                    client = std::make_unique<SmartBotClient>(config_.id, bus_, &cancel_requested_);
                }
                else
                {
                    client = std::make_unique<ConnectionBotClient>(config_.id, bus_);
                }

                LOG_INFO("[" << config_.id << "] connecting to " << address
                    << " as " << config_.kind << " (MC " << McVersion() << ")");
                client->Connect(address, config_.auth_kind, config_.auth_value);

                const auto connect_start = std::chrono::steady_clock::now();
                bool timed_out = false;
                while (!stop_ && !client->ShouldBeClosed() && !client->IsInPlay())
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
                    client->Disconnect();
                    break;
                }

                if (timed_out)
                {
                    failure = "connection timeout";
                }
                else if (client->ShouldBeClosed())
                {
                    failure = FinalReason(*client);
                    if (failure.empty())
                    {
                        failure = "disconnected during login";
                    }
                }
                else
                {
                    UpdateSnapshot(*client);
                    SetState("connected", "");
                    EmitStatus();
                    LOG_INFO("[" << config_.id << "] connected as " << client->Name());

                    if (config_.kind == "SMART")
                    {
                        RunSmart(static_cast<SmartBotClient&>(*client));
                    }
                    else
                    {
                        RunConnection(static_cast<ConnectionBotClient&>(*client));
                    }

                    if (!stop_ && !low_health_stop_)
                    {
                        failure = FinalReason(*client);
                    }
                }

                client->Disconnect();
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
        cancel_requested_ = false;
        SetState("stopped", stop_reason_);
        EmitStatus();
    }

    void BotInstance::RunConnection(ConnectionBotClient& client)
    {
        auto last_status = std::chrono::steady_clock::now();
        while (!stop_ && !client.ShouldBeClosed() && client.IsInPlay())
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

    void BotInstance::RunSmart(SmartBotClient& client)
    {
        auto last_status = std::chrono::steady_clock::now();
        while (!stop_ && !client.ShouldBeClosed())
        {
            BotCommand command;
            if (NextCommand(command, std::chrono::milliseconds(150)))
            {
                HandleSmartCommand(client, command);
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

    void BotInstance::HandleSmartCommand(SmartBotClient& client, const BotCommand& command)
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
            follow_target_.clear();
            const Botcraft::Position goal(
                static_cast<int>(std::floor(command.x)),
                static_cast<int>(std::floor(command.y)),
                static_cast<int>(std::floor(command.z)));

            LOG_INFO("[" << config_.id << "] going to " << goal);
            // A cancel sets cancel_requested_; SmartBotClient::Yield stops
            // this SyncAction within one tick so the cancel command can run.
            const Botcraft::Status status = client.SyncAction(10000,
                [](Botcraft::BehaviourClient& c, const Botcraft::Position& g) {
                    return Botcraft::GoTo(c, g, 0);
                }, goal);
            if (status == Botcraft::Status::Success)
            {
                LOG_INFO("[" << config_.id << "] reached " << goal);
            }
            else
            {
                LOG_WARNING("[" << config_.id << "] goto " << goal << " stopped");
            }
        }
        else if (command.action == "say")
        {
            client.SendChatMessage(command.message);
        }
        else if (command.action == "cancel")
        {
            cancel_requested_ = false;
            following_ = false;
            follow_target_.clear();
            LOG_INFO("[" << config_.id << "] cancelled current action");
            UpdateSnapshot(client);
            EmitStatus();
        }
        else
        {
            LOG_WARNING("[" << config_.id << "] unknown command '" << command.action << "'");
        }
    }

    void BotInstance::FollowStep(SmartBotClient& client)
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

                // PlayerEntity::GetName() is the entity type name; the tab
                // list knows who it is.
                if (IEquals(client.GetPlayerName(entity->GetUUID()), follow_target_))
                {
                    target_position = entity->GetPosition();
                    break;
                }
            }
        }

        if (!target_position)
        {
            // Short chunks so a cancel or stop is handled quickly.
            for (int i = 0; i < 10 && !stop_ && !cancel_requested_ &&
                !client.ShouldBeClosed(); ++i)
            {
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            }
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

    void BotInstance::UpdateSnapshot(BotClientOps& client)
    {
        BotSnapshot snapshot;
        {
            std::lock_guard<std::mutex> lock(snapshot_mutex_);
            snapshot = snapshot_;
        }

        snapshot.name = client.Name();

        float health = 0.0f;
        snapshot.has_health = client.Health(health);
        snapshot.health = snapshot.has_health ? health : 0.0f;

        double x = 0.0;
        double y = 0.0;
        double z = 0.0;
        snapshot.has_position = client.Position(x, y, z);
        if (snapshot.has_position)
        {
            snapshot.x = x;
            snapshot.y = y;
            snapshot.z = z;
        }

        snapshot.following = following_;

        {
            std::lock_guard<std::mutex> lock(snapshot_mutex_);
            snapshot_ = snapshot;
        }
    }

    bool BotInstance::LowHealthReached(const BotClientOps& client)
    {
        if (config_.low_health_disconnect <= 0.0f)
        {
            return false;
        }

        float health = 0.0f;
        if (!client.Health(health))
        {
            return false;
        }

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
            { "following", snapshot.following }
        };
        data["health"] = snapshot.has_health
            ? nlohmann::json(snapshot.health)
            : nlohmann::json(nullptr);
        if (!snapshot.error.empty())
        {
            data["error"] = snapshot.error;
        }
        if (snapshot.has_position)
        {
            data["pos"] = nlohmann::json::array({ snapshot.x, snapshot.y, snapshot.z });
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
