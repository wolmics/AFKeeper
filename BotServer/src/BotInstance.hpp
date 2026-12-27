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

namespace botserver
{
    class BotClient;

    enum class AuthKind
    {
        Offline,
        MicrosoftProfile,
        MinecraftToken
    };

    struct BotConfig
    {
        std::string id;
        std::string kind;          // "AFK" or "ACTIVE"
        std::string host;
        unsigned short port = 25565;
        AuthKind auth_kind = AuthKind::Offline;
        std::string auth_value;    // username, cached profile key or token
        int reconnect_delay_s = 15;
        float low_health_disconnect = 0.0f; // 0 = off, otherwise health threshold
    };

    struct BotCommand
    {
        std::string action;        // follow | unfollow | goto | say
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
        double x = 0.0;
        double y = 0.0;
        double z = 0.0;
        bool has_position = false;
        bool following = false;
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
        void RunAfk(BotClient& client);
        void RunActive(BotClient& client);

        void HandleCommand(BotClient& client, const BotCommand& command);
        void FollowStep(BotClient& client);
        void UpdateSnapshot(BotClient& client);
        bool LowHealthReached(BotClient& client);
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
    };
} // namespace botserver
