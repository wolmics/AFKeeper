// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#pragma once

#include <asio.hpp>

#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <string>

namespace asio
{
    namespace ssl
    {
        class context;
    }
}

namespace botserver
{
    class WebSocketServer;

    /// Common interface so the session map can hold plain and TLS sessions.
    class SessionBase
    {
    public:
        virtual ~SessionBase() = default;

        virtual void Start() = 0;
        virtual void SendText(const std::string& message) = 0;
        virtual void CloseFromServer() = 0;
    };

    /// Minimal RFC 6455 WebSocket server: text frames, ping/pong and close.
    /// Enough for a manager connection; no extensions, no fragmented messages.
    /// TLS is optional and wraps exactly the same protocol.
    class WebSocketServer
    {
    public:
        /// Called after the handshake; returns the initial message to send.
        using ConnectHandler = std::function<std::string(std::uint64_t session_id)>;
        using MessageHandler = std::function<void(std::uint64_t session_id, const std::string& message)>;

        WebSocketServer(asio::io_context& io, const std::string& bind_address, unsigned short port, std::string token);
        ~WebSocketServer();

        WebSocketServer(const WebSocketServer&) = delete;
        WebSocketServer& operator=(const WebSocketServer&) = delete;

        /// Enable TLS before Start(). The key must be an unencrypted PEM file.
        /// A client CA file turns on mutual TLS: clients then need a certificate
        /// issued by that CA, otherwise the handshake is refused.
        void EnableTls(const std::string& cert_file, const std::string& key_file,
            const std::string& client_ca_file = "");

        bool TlsEnabled() const
        {
            return ssl_context_ != nullptr;
        }

        void SetHandlers(ConnectHandler on_connect, MessageHandler on_message);

        void Start();
        void Stop();

        void Send(std::uint64_t session_id, const std::string& message);
        void Broadcast(const std::string& message);

    private:
        template <typename Stream>
        friend class WsSession;

        void DoAccept();
        std::uint64_t NextSessionId();
        void RegisterSession(std::uint64_t session_id, std::shared_ptr<SessionBase> session);
        void OnSessionOpen(std::uint64_t session_id);
        void OnSessionMessage(std::uint64_t session_id, const std::string& message);
        void OnSessionClose(std::uint64_t session_id);

        asio::io_context& io_;
        asio::ip::tcp::acceptor acceptor_;
        const std::string token_;

        std::unique_ptr<asio::ssl::context> ssl_context_;

        std::mutex sessions_mutex_;
        std::map<std::uint64_t, std::shared_ptr<SessionBase>> sessions_;
        std::uint64_t next_session_id_ = 1;

        ConnectHandler on_connect_;
        MessageHandler on_message_;
    };
} // namespace botserver
