// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

#include "Events.hpp"

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace botserver
{
    class ConnectionBotClient;
    class SmartBotClient;

    enum class AuthKind
    {
        Offline,
        MicrosoftProfile,
        MinecraftToken
    };

    struct BotConfig
    {
        std::string id;
        std::string kind;          // "CONNECTION" (light) or "SMART" (full)
        std::string host;
        unsigned short port = 25565;
        AuthKind auth_kind = AuthKind::Offline;
        std::string auth_value;    // username, cached profile key or token
        int reconnect_delay_s = 15;
        float low_health_disconnect = 0.0f; // 0 = off, otherwise health threshold
    };

    struct BotCommand
    {
        std::string action;        // cancel | follow | goto | say | unfollow
        std::string player;        // follow
        std::string message;       // say
        double x = 0.0;
        double y = 0.0;
        double z = 0.0;
        bool has_position = false;
    };

    struct BotSnapshot
    {
        std::string state = "stopped"; // connecting | connected | reconnecting | stopped
        std::string error;
        std::string name;
        float health = 0.0f;
        bool has_health = false;
        double x = 0.0;
        double y = 0.0;
        double z = 0.0;
        bool has_position = false;
        bool following = false;
    };

    /// Minecraft version this BotServer was compiled for.
    std::string McVersion();

    /// Capabilities a client kind reports to the manager.
    std::vector<std::string> CapabilitiesForKind(const std::string& kind);

    /// Common view on a Botcraft client. The bot thread is the only caller;
    /// packet hooks fill the state under the client's own mutex.
    class BotClientOps
    {
    public:
        virtual ~BotClientOps() = default;

        virtual void Connect(const std::string& address, AuthKind auth_kind, const std::string& auth_value) = 0;
        virtual void Disconnect() = 0;
        virtual bool IsInPlay() const = 0;
        virtual bool ShouldBeClosed() const = 0;
        virtual std::string KickReason() const = 0;
        virtual std::string Name() const = 0;
        virtual bool Health(float& health) const = 0;
        virtual bool Position(double& x, double& y, double& z) const = 0;
        virtual void SendChatMessage(const std::string& message) = 0;
    };

    /// Owns one Botcraft client, its reconnect loop and its command queue.
    /// The bot thread is the only thread that touches the client; everything
    /// else goes through the queue or the snapshot.
    class BotInstance
    {
    public:
        BotInstance(BotConfig config, EventBus& bus);
        ~BotInstance();

        BotInstance(const BotInstance&) = delete;
        BotInstance& operator=(const BotInstance&) = delete;

        void Start();
        /// Sets the stop flag and waits for the bot thread to finish.
        void Stop();
        void Enqueue(BotCommand command);

        BotSnapshot Snapshot() const;
        const BotConfig& Config() const { return config_; }
        bool IsActive() const { return active_; }

    private:
        void Run();
        void RunConnection(ConnectionBotClient& client);
        void RunSmart(SmartBotClient& client);

        void HandleSmartCommand(SmartBotClient& client, const BotCommand& command);
        void FollowStep(SmartBotClient& client);
        void UpdateSnapshot(BotClientOps& client);
        bool LowHealthReached(const BotClientOps& client);
        bool NextCommand(BotCommand& command, std::chrono::milliseconds timeout);

        void SetState(const std::string& state, const std::string& error);
        void EmitStatus();

        BotConfig config_;
        EventBus& bus_;
        const bool active_;

        mutable std::mutex snapshot_mutex_;
        BotSnapshot snapshot_;

        std::mutex commands_mutex_;
        std::condition_variable commands_condition_;
        std::deque<BotCommand> commands_;

        std::atomic<bool> stop_{ false };
        std::thread thread_;

        // Bot thread only.
        std::string follow_target_;
        std::atomic<bool> following_{ false };
        bool low_health_stop_ = false;
        std::string stop_reason_;

        // Shared with SmartBotClient::Yield on the behaviour thread.
        std::atomic<bool> cancel_requested_{ false };
    };
} // namespace botserver
