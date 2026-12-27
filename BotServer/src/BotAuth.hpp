// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

#include "Events.hpp"

#include <nlohmann/json.hpp>

#include <atomic>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>

namespace botserver
{
    /// Runs Microsoft device-code sign-ins on behalf of the manager.
    ///
    /// Botcraft owns the OAuth flow and the token cache. This class only starts
    /// a worker per login, forwards the code to the manager as an
    /// `event.auth` message and reports the resulting Minecraft profile.
    /// Enabled with `--botcraft-auth`.
    class BotAuth
    {
    public:
        BotAuth(EventBus& bus, bool enabled);
        ~BotAuth();

        BotAuth(const BotAuth&) = delete;
        BotAuth& operator=(const BotAuth&) = delete;

        bool Enabled() const { return enabled_; }

        /// Handle an `auth.start` message and return the JSON reply.
        std::string HandleStart(const nlohmann::json& message);
        /// Handle an `auth.cancel` message and return the JSON reply.
        std::string HandleCancel(const nlohmann::json& message);

        /// Cancel and join every pending sign-in. Safe to call more than once.
        void StopAll();

        // Public so the C callback shims in BotAuth.cpp can name it, but not
        // part of the manager protocol.
        struct Job
        {
            std::string login_id;
            std::string profile;
            std::atomic<bool> cancelled{ false };
            std::atomic<bool> finished{ false };
            std::thread thread;
        };

        /// Publish one `event.auth` message for a login.
        void Emit(const std::string& login_id, nlohmann::json data);

    private:
        void Run(const std::shared_ptr<Job>& job);

        EventBus& bus_;
        const bool enabled_;

        mutable std::mutex mutex_;
        std::map<std::string, std::shared_ptr<Job>> jobs_;
    };
} // namespace botserver
