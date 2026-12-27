// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

#include <chrono>
#include <condition_variable>
#include <deque>
#include <mutex>
#include <optional>
#include <string>

namespace botserver
{
    /// Thread-safe queue used by bot threads to publish events to the
    /// WebSocket side. Events are already serialized JSON strings.
    class EventBus
    {
    public:
        void Push(std::string event)
        {
            {
                std::lock_guard<std::mutex> lock(mutex_);
                queue_.push_back(std::move(event));
            }
            condition_.notify_one();
        }

        /// @brief Wait up to timeout for one event.
        /// @return The event, or nullopt on timeout.
        std::optional<std::string> WaitPop(const std::chrono::milliseconds timeout)
        {
            std::unique_lock<std::mutex> lock(mutex_);
            if (!condition_.wait_for(lock, timeout, [this] { return !queue_.empty(); }))
            {
                return std::nullopt;
            }

            std::string event = std::move(queue_.front());
            queue_.pop_front();
            return event;
        }

    private:
        std::mutex mutex_;
        std::condition_variable condition_;
        std::deque<std::string> queue_;
    };
} // namespace botserver
