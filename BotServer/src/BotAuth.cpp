// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#include "BotAuth.hpp"

#include <botcraft/Network/Authentifier.hpp>
#include <botcraft/Utilities/Logger.hpp>

#include <array>
#include <cctype>
#include <exception>
#include <iomanip>
#include <sstream>
#include <utility>
#include <vector>

namespace botserver
{
    namespace
    {
        struct AuthContext
        {
            BotAuth* auth = nullptr;
            const std::shared_ptr<BotAuth::Job>* job = nullptr;
        };

        // The two callbacks below are C functions on purpose: Botcraft is a
        // separate DLL with its own static CRT, so we do not pass std::function
        // objects across the boundary.

        void OnDeviceCode(const char* message, const char* verification_uri,
            const char* user_code, const int expires_in, void* user_data)
        {
            auto* context = static_cast<AuthContext*>(user_data);
            if (context == nullptr || context->auth == nullptr || context->job == nullptr)
            {
                return;
            }

            const auto& job = *context->job;
            if (!job || job->cancelled)
            {
                return;
            }

            context->auth->Emit(job->login_id, {
                { "status", "code" },
                { "message", message == nullptr ? "" : message },
                { "verification_uri", verification_uri == nullptr ? "" : verification_uri },
                { "user_code", user_code == nullptr ? "" : user_code },
                { "expires_in", expires_in }
            });
        }

        bool IsCancelled(void* user_data)
        {
            auto* context = static_cast<AuthContext*>(user_data);
            if (context == nullptr || context->job == nullptr || !*context->job)
            {
                return true;
            }
            return (*context->job)->cancelled;
        }

        std::string UuidString(const std::array<unsigned char, 16>& bytes)
        {
            std::ostringstream stream;
            stream << std::hex << std::setfill('0');
            for (const unsigned char byte : bytes)
            {
                stream << std::setw(2) << static_cast<int>(byte);
            }
            return stream.str();
        }

        bool ValidProfileKey(const std::string& value)
        {
            if (value.empty() || value.size() > 128)
            {
                return false;
            }
            for (const unsigned char c : value)
            {
                if (!std::isalnum(c) && c != '-' && c != '_')
                {
                    return false;
                }
            }
            return true;
        }
    } // namespace

    BotAuth::BotAuth(EventBus& bus, const bool enabled) :
        bus_(bus),
        enabled_(enabled)
    {
    }

    BotAuth::~BotAuth()
    {
        StopAll();
    }

    std::string BotAuth::HandleStart(const nlohmann::json& message)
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

        if (!enabled_)
        {
            return fail("Botcraft sign-in is disabled; start BotServer with --botcraft-auth");
        }

        const std::string login_id = message.value("login_id", "");
        if (login_id.empty() || login_id.size() > 64)
        {
            return fail("login_id is required");
        }

        if (!message.contains("data") || !message["data"].is_object())
        {
            return fail("data object is required");
        }

        const std::string profile = message["data"].value("profile", "");
        if (!ValidProfileKey(profile))
        {
            return fail("data.profile must be 1-128 letters, digits, '-' or '_'");
        }

        std::shared_ptr<Job> job;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (jobs_.find(login_id) != jobs_.end())
            {
                return fail("login_id '" + login_id + "' already exists");
            }

            // Reap completed jobs so repeated links do not accumulate threads.
            for (auto it = jobs_.begin(); it != jobs_.end();)
            {
                if (it->second->finished)
                {
                    if (it->second->thread.joinable())
                    {
                        it->second->thread.join();
                    }
                    it = jobs_.erase(it);
                }
                else
                {
                    ++it;
                }
            }

            job = std::make_shared<Job>();
            job->login_id = login_id;
            job->profile = profile;
            job->thread = std::thread(&BotAuth::Run, this, job);
            jobs_[login_id] = job;
        }

        reply["ok"] = true;
        return reply.dump();
    }

    std::string BotAuth::HandleCancel(const nlohmann::json& message)
    {
        nlohmann::json reply;
        if (message.contains("id"))
        {
            reply["reply_to"] = message["id"];
        }

        const std::string login_id = message.value("login_id", "");
        {
            std::lock_guard<std::mutex> lock(mutex_);
            const auto it = jobs_.find(login_id);
            if (it == jobs_.end())
            {
                reply["ok"] = false;
                reply["error"] = "unknown login_id '" + login_id + "'";
                return reply.dump();
            }
            it->second->cancelled = true;
        }

        reply["ok"] = true;
        return reply.dump();
    }

    void BotAuth::StopAll()
    {
        std::vector<std::shared_ptr<Job>> jobs;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            jobs.reserve(jobs_.size());
            for (auto& entry : jobs_)
            {
                entry.second->cancelled = true;
                jobs.push_back(std::move(entry.second));
            }
            jobs_.clear();
        }

        for (const auto& job : jobs)
        {
            if (job->thread.joinable())
            {
                job->thread.join();
            }
        }
    }

    void BotAuth::Run(const std::shared_ptr<Job>& job)
    {
        Botcraft::Logger::GetInstance().RegisterThread("auth " + job->login_id);

        AuthContext context{ this, &job };
        Botcraft::Authentifier::SetDeviceCodeCallback(&OnDeviceCode, &context);
        Botcraft::Authentifier::SetAuthCancelCallback(&IsCancelled, &context);

        bool ok = false;
        std::string error;
        std::string mc_name;
        std::string mc_uuid;

        try
        {
            Botcraft::Authentifier authentifier;
            ok = authentifier.AuthMicrosoft(job->profile);
            if (ok && !job->cancelled)
            {
                mc_name = authentifier.GetPlayerDisplayName();
                mc_uuid = UuidString(authentifier.GetPlayerUUID());
                if (mc_name.empty())
                {
                    ok = false;
                    error = "Botcraft signed in but did not return a player name";
                }
            }
        }
        catch (const std::exception& exception)
        {
            ok = false;
            error = exception.what();
            LOG_ERROR("[auth " << job->login_id << "] " << error);
        }
        catch (...)
        {
            ok = false;
            error = "unknown error during Botcraft sign-in";
            LOG_ERROR("[auth " << job->login_id << "] " << error);
        }

        Botcraft::Authentifier::SetDeviceCodeCallback(nullptr, nullptr);
        Botcraft::Authentifier::SetAuthCancelCallback(nullptr, nullptr);

        if (job->cancelled)
        {
            Emit(job->login_id, { { "status", "cancelled" } });
        }
        else if (ok)
        {
            Emit(job->login_id, {
                { "status", "success" },
                { "profile", job->profile },
                { "mc_name", mc_name },
                { "mc_uuid", mc_uuid }
            });
        }
        else
        {
            if (error.empty())
            {
                error = "Microsoft sign-in failed; see the BotServer console";
            }
            Emit(job->login_id, { { "status", "error" }, { "error", error } });
        }

        job->finished = true;
    }

    void BotAuth::Emit(const std::string& login_id, nlohmann::json data)
    {
        const nlohmann::json event = {
            { "type", "event.auth" },
            { "login_id", login_id },
            { "data", std::move(data) }
        };
        bus_.Push(event.dump());
    }
} // namespace botserver
