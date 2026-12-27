// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

#include "WebSocketServer.hpp"

#include <asio/ssl.hpp>

#include <algorithm>
#include <stdexcept>
#include <array>
#include <cctype>
#include <cstdint>
#include <deque>
#include <map>
#include <sstream>
#include <utility>
#include <vector>

namespace botserver
{
    namespace
    {
        constexpr std::uint64_t MaxMessageSize = 4 * 1024 * 1024;

        std::string ToLower(std::string value)
        {
            std::transform(value.begin(), value.end(), value.begin(),
                [](const unsigned char c) { return static_cast<char>(std::tolower(c)); });
            return value;
        }

        std::string Trim(const std::string& value)
        {
            const auto begin = value.find_first_not_of(" \t\r\n");
            if (begin == std::string::npos)
            {
                return "";
            }
            const auto end = value.find_last_not_of(" \t\r\n");
            return value.substr(begin, end - begin + 1);
        }

        std::string Base64Encode(const unsigned char* data, const std::size_t length)
        {
            static constexpr char alphabet[] =
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

            std::string result;
            result.reserve((length + 2) / 3 * 4);

            std::size_t i = 0;
            for (; i + 2 < length; i += 3)
            {
                const std::uint32_t value =
                    (static_cast<std::uint32_t>(data[i]) << 16) |
                    (static_cast<std::uint32_t>(data[i + 1]) << 8) |
                    static_cast<std::uint32_t>(data[i + 2]);

                result += alphabet[(value >> 18) & 0x3F];
                result += alphabet[(value >> 12) & 0x3F];
                result += alphabet[(value >> 6) & 0x3F];
                result += alphabet[value & 0x3F];
            }

            if (i < length)
            {
                std::uint32_t value = static_cast<std::uint32_t>(data[i]) << 16;
                if (i + 1 < length)
                {
                    value |= static_cast<std::uint32_t>(data[i + 1]) << 8;
                }

                result += alphabet[(value >> 18) & 0x3F];
                result += alphabet[(value >> 12) & 0x3F];
                result += (i + 1 < length) ? alphabet[(value >> 6) & 0x3F] : '=';
                result += '=';
            }

            return result;
        }

        /// SHA-1 is only used for the WebSocket handshake nonce, as required
        /// by RFC 6455. It is not used for anything security sensitive.
        std::array<unsigned char, 20> Sha1(const std::string& data)
        {
            std::uint32_t h0 = 0x67452301;
            std::uint32_t h1 = 0xEFCDAB89;
            std::uint32_t h2 = 0x98BADCFE;
            std::uint32_t h3 = 0x10325476;
            std::uint32_t h4 = 0xC3D2E1F0;

            std::vector<unsigned char> message(data.begin(), data.end());
            const std::uint64_t bit_length = static_cast<std::uint64_t>(message.size()) * 8;

            message.push_back(0x80);
            while (message.size() % 64 != 56)
            {
                message.push_back(0x00);
            }
            for (int i = 7; i >= 0; --i)
            {
                message.push_back(static_cast<unsigned char>((bit_length >> (i * 8)) & 0xFF));
            }

            const auto rotate_left = [](const std::uint32_t value, const int bits) {
                return (value << bits) | (value >> (32 - bits));
            };

            for (std::size_t chunk = 0; chunk < message.size(); chunk += 64)
            {
                std::uint32_t words[80];
                for (int i = 0; i < 16; ++i)
                {
                    const std::size_t offset = chunk + static_cast<std::size_t>(i) * 4;
                    words[i] =
                        (static_cast<std::uint32_t>(message[offset]) << 24) |
                        (static_cast<std::uint32_t>(message[offset + 1]) << 16) |
                        (static_cast<std::uint32_t>(message[offset + 2]) << 8) |
                        static_cast<std::uint32_t>(message[offset + 3]);
                }
                for (int i = 16; i < 80; ++i)
                {
                    words[i] = rotate_left(
                        words[i - 3] ^ words[i - 8] ^ words[i - 14] ^ words[i - 16], 1);
                }

                std::uint32_t a = h0;
                std::uint32_t b = h1;
                std::uint32_t c = h2;
                std::uint32_t d = h3;
                std::uint32_t e = h4;

                for (int i = 0; i < 80; ++i)
                {
                    std::uint32_t f = 0;
                    std::uint32_t k = 0;
                    if (i < 20)
                    {
                        f = (b & c) | ((~b) & d);
                        k = 0x5A827999;
                    }
                    else if (i < 40)
                    {
                        f = b ^ c ^ d;
                        k = 0x6ED9EBA1;
                    }
                    else if (i < 60)
                    {
                        f = (b & c) | (b & d) | (c & d);
                        k = 0x8F1BBCDC;
                    }
                    else
                    {
                        f = b ^ c ^ d;
                        k = 0xCA62C1D6;
                    }

                    const std::uint32_t temp = rotate_left(a, 5) + f + e + k + words[i];
                    e = d;
                    d = c;
                    c = rotate_left(b, 30);
                    b = a;
                    a = temp;
                }

                h0 += a;
                h1 += b;
                h2 += c;
                h3 += d;
                h4 += e;
            }

            const std::uint32_t hashes[5] = { h0, h1, h2, h3, h4 };
            std::array<unsigned char, 20> digest{};
            for (int i = 0; i < 5; ++i)
            {
                digest[i * 4] = static_cast<unsigned char>(hashes[i] >> 24);
                digest[i * 4 + 1] = static_cast<unsigned char>(hashes[i] >> 16);
                digest[i * 4 + 2] = static_cast<unsigned char>(hashes[i] >> 8);
                digest[i * 4 + 3] = static_cast<unsigned char>(hashes[i]);
            }
            return digest;
        }

        std::string WebSocketAccept(const std::string& client_key)
        {
            const std::string input =
                client_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
            const auto digest = Sha1(input);
            return Base64Encode(digest.data(), digest.size());
        }

        std::string QueryValue(const std::string& target, const std::string& key)
        {
            const auto query_begin = target.find('?');
            if (query_begin == std::string::npos)
            {
                return "";
            }

            const std::string query = target.substr(query_begin + 1);
            std::size_t offset = 0;
            while (offset < query.size())
            {
                const auto amp = query.find('&', offset);
                const std::string pair = query.substr(offset, amp == std::string::npos ? std::string::npos : amp - offset);
                const auto equal = pair.find('=');
                if (equal != std::string::npos && pair.substr(0, equal) == key)
                {
                    return pair.substr(equal + 1);
                }
                if (amp == std::string::npos)
                {
                    break;
                }
                offset = amp + 1;
            }
            return "";
        }
    } // namespace

    /// One accepted TCP connection while it is being upgraded and afterwards.
    template <typename Stream>
    class WsSession : public SessionBase, public std::enable_shared_from_this<WsSession<Stream>>
    {
    public:
        WsSession(Stream stream, WebSocketServer& server, const std::uint64_t id, std::string token) :
            socket_(std::move(stream)),
            strand_(asio::make_strand(socket_.get_executor())),
            server_(server),
            id_(id),
            token_(std::move(token))
        {
        }

        void Start() override
        {
            ReadHttpByte();
        }

        void SendText(const std::string& message) override
        {
            auto self = this->shared_from_this();
            asio::post(strand_, [self, message]() {
                if (self->closed_)
                {
                    return;
                }
                self->EnqueueFrame(0x1,
                    reinterpret_cast<const unsigned char*>(message.data()), message.size());
            });
        }

        void CloseFromServer() override
        {
            auto self = this->shared_from_this();
            asio::post(strand_, [self]() { self->Close(); });
        }

    private:
        void ReadHttpByte()
        {
            auto self = this->shared_from_this();
            asio::async_read(socket_, asio::buffer(&http_byte_, 1),
                asio::bind_executor(strand_, [self](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }

                    self->http_request_ += static_cast<char>(self->http_byte_);
                    if (self->http_request_.size() > 16384)
                    {
                        self->Reject(400);
                        return;
                    }

                    if (self->http_request_.size() >= 4 &&
                        self->http_request_.compare(self->http_request_.size() - 4, 4, "\r\n\r\n") == 0)
                    {
                        self->HandleHttpRequest();
                    }
                    else
                    {
                        self->ReadHttpByte();
                    }
                }));
        }

        void HandleHttpRequest()
        {
            std::istringstream stream(http_request_);
            std::string request_line;
            std::getline(stream, request_line);

            if (request_line.rfind("GET ", 0) != 0)
            {
                Reject(400);
                return;
            }

            const auto target_begin = request_line.find(' ') + 1;
            const auto target_end = request_line.find(' ', target_begin);
            const std::string target = request_line.substr(
                target_begin,
                target_end == std::string::npos ? std::string::npos : target_end - target_begin);

            std::map<std::string, std::string> headers;
            std::string line;
            while (std::getline(stream, line))
            {
                if (!line.empty() && line.back() == '\r')
                {
                    line.pop_back();
                }
                if (line.empty())
                {
                    break;
                }
                const auto colon = line.find(':');
                if (colon == std::string::npos)
                {
                    continue;
                }
                headers[ToLower(Trim(line.substr(0, colon)))] = Trim(line.substr(colon + 1));
            }

            const auto key_it = headers.find("sec-websocket-key");
            if (key_it == headers.end())
            {
                Reject(400);
                return;
            }

            bool authorized = token_.empty();
            if (!authorized)
            {
                const auto header_token = headers.find("x-auth-token");
                authorized =
                    (header_token != headers.end() && header_token->second == token_) ||
                    QueryValue(target, "token") == token_;
            }
            if (!authorized)
            {
                Reject(401);
                return;
            }

            const std::string response =
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Accept: " + WebSocketAccept(key_it->second) + "\r\n\r\n";

            auto self = this->shared_from_this();
            auto buffer = std::make_shared<std::string>(response);
            asio::async_write(socket_, asio::buffer(*buffer),
                asio::bind_executor(strand_, [self, buffer](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }

                    self->server_.OnSessionOpen(self->id_);
                    self->ReadFrame();
                }));
        }

        void Reject(const int status)
        {
            const std::string body = status == 401 ? "unauthorized" : "bad request";
            auto self = this->shared_from_this();
            auto response = std::make_shared<std::string>(
                "HTTP/1.1 " + std::to_string(status) + " Error\r\n"
                "Content-Type: text/plain\r\n"
                "Content-Length: " + std::to_string(body.size()) + "\r\n"
                "Connection: close\r\n\r\n" + body);

            asio::async_write(socket_, asio::buffer(*response),
                asio::bind_executor(strand_, [self, response](const asio::error_code&, std::size_t) {
                    self->Close();
                }));
        }

        void ReadFrame()
        {
            if (closed_)
            {
                return;
            }

            auto self = this->shared_from_this();
            asio::async_read(socket_, asio::buffer(header_, 2),
                asio::bind_executor(strand_, [self](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }

                    const bool fin = (self->header_[0] & 0x80) != 0;
                    const unsigned char opcode = self->header_[0] & 0x0F;
                    const bool masked = (self->header_[1] & 0x80) != 0;
                    const std::uint64_t length = self->header_[1] & 0x7F;

                    self->ReadLength(fin, opcode, masked, length);
                }));
        }

        void ReadLength(const bool fin, const unsigned char opcode, const bool masked, const std::uint64_t length)
        {
            auto self = this->shared_from_this();

            if (length == 126)
            {
                asio::async_read(socket_, asio::buffer(extended_, 2),
                    asio::bind_executor(strand_, [self, fin, opcode, masked](const asio::error_code& error, std::size_t) {
                        if (error)
                        {
                            self->Close();
                            return;
                        }
                        const std::uint64_t value =
                            (static_cast<std::uint64_t>(self->extended_[0]) << 8) |
                            static_cast<std::uint64_t>(self->extended_[1]);
                        self->ReadLength(fin, opcode, masked, value);
                    }));
                return;
            }

            if (length == 127)
            {
                asio::async_read(socket_, asio::buffer(extended_, 8),
                    asio::bind_executor(strand_, [self, fin, opcode, masked](const asio::error_code& error, std::size_t) {
                        if (error)
                        {
                            self->Close();
                            return;
                        }
                        std::uint64_t value = 0;
                        for (int i = 0; i < 8; ++i)
                        {
                            value = (value << 8) | self->extended_[i];
                        }
                        self->ReadLength(fin, opcode, masked, value);
                    }));
                return;
            }

            // Clients MUST mask; fragmented messages are not supported.
            if (!masked || !fin)
            {
                Close();
                return;
            }

            asio::async_read(socket_, asio::buffer(mask_, 4),
                asio::bind_executor(strand_, [self, opcode, length](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }
                    self->ReadPayload(opcode, length);
                }));
        }

        void ReadPayload(const unsigned char opcode, const std::uint64_t length)
        {
            if (length > MaxMessageSize)
            {
                Close();
                return;
            }

            payload_.assign(static_cast<std::size_t>(length), 0);
            auto self = this->shared_from_this();

            if (length == 0)
            {
                UnmaskAndHandle(opcode);
                return;
            }

            asio::async_read(socket_, asio::buffer(payload_),
                asio::bind_executor(strand_, [self, opcode](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }
                    self->UnmaskAndHandle(opcode);
                }));
        }

        void UnmaskAndHandle(const unsigned char opcode)
        {
            for (std::size_t i = 0; i < payload_.size(); ++i)
            {
                payload_[i] ^= mask_[i % 4];
            }

            switch (opcode)
            {
            case 0x1: // text
            {
                const std::string message(payload_.begin(), payload_.end());
                server_.OnSessionMessage(id_, message);
                ReadFrame();
                break;
            }
            case 0x8: // close
                Close();
                break;
            case 0x9: // ping
                EnqueueFrame(0xA, payload_.data(), payload_.size());
                ReadFrame();
                break;
            case 0xA: // pong
                ReadFrame();
                break;
            default:
                Close();
                break;
            }
        }

        void EnqueueFrame(const unsigned char opcode, const unsigned char* data, const std::size_t length)
        {
            std::vector<unsigned char> frame;
            frame.reserve(length + 10);
            frame.push_back(static_cast<unsigned char>(0x80 | opcode));

            if (length <= 125)
            {
                frame.push_back(static_cast<unsigned char>(length));
            }
            else if (length <= 0xFFFF)
            {
                frame.push_back(126);
                frame.push_back(static_cast<unsigned char>((length >> 8) & 0xFF));
                frame.push_back(static_cast<unsigned char>(length & 0xFF));
            }
            else
            {
                frame.push_back(127);
                for (int i = 7; i >= 0; --i)
                {
                    frame.push_back(static_cast<unsigned char>((length >> (i * 8)) & 0xFF));
                }
            }

            frame.insert(frame.end(), data, data + length);

            const bool idle = write_queue_.empty();
            write_queue_.push_back(std::move(frame));
            if (idle)
            {
                WriteNext();
            }
        }

        void WriteNext()
        {
            auto self = this->shared_from_this();
            asio::async_write(socket_, asio::buffer(write_queue_.front()),
                asio::bind_executor(strand_, [self](const asio::error_code& error, std::size_t) {
                    if (error)
                    {
                        self->Close();
                        return;
                    }

                    self->write_queue_.pop_front();
                    if (!self->write_queue_.empty())
                    {
                        self->WriteNext();
                    }
                }));
        }

        void Close()
        {
            if (closed_)
            {
                return;
            }
            closed_ = true;

            asio::error_code ignored;
            socket_.lowest_layer().shutdown(asio::ip::tcp::socket::shutdown_both, ignored);
            socket_.lowest_layer().close(ignored);
            write_queue_.clear();

            server_.OnSessionClose(id_);
        }

        Stream socket_;
        asio::any_io_executor strand_;
        WebSocketServer& server_;
        const std::uint64_t id_;
        const std::string token_;

        bool closed_ = false;
        unsigned char http_byte_ = 0;
        std::string http_request_;

        unsigned char header_[2] = {};
        unsigned char extended_[8] = {};
        unsigned char mask_[4] = {};
        std::vector<unsigned char> payload_;
        std::deque<std::vector<unsigned char>> write_queue_;
    };

    WebSocketServer::WebSocketServer(asio::io_context& io, const std::string& bind_address,
        const unsigned short port, std::string token) :
        io_(io),
        acceptor_(io),
        token_(std::move(token))
    {
        const asio::ip::tcp::endpoint endpoint(asio::ip::make_address(bind_address), port);
        acceptor_.open(endpoint.protocol());
        acceptor_.set_option(asio::socket_base::reuse_address(true));
        acceptor_.bind(endpoint);
        acceptor_.listen();
    }

    WebSocketServer::~WebSocketServer() = default;

    void WebSocketServer::SetHandlers(ConnectHandler on_connect, MessageHandler on_message)
    {
        on_connect_ = std::move(on_connect);
        on_message_ = std::move(on_message);
    }

    void WebSocketServer::Start()
    {
        DoAccept();
    }

    void WebSocketServer::Stop()
    {
        asio::post(io_, [this]() {
            asio::error_code ignored;
            acceptor_.close(ignored);

            std::vector<std::shared_ptr<SessionBase>> sessions;
            {
                std::lock_guard<std::mutex> lock(sessions_mutex_);
                sessions.reserve(sessions_.size());
                for (const auto& entry : sessions_)
                {
                    sessions.push_back(entry.second);
                }
            }

            for (const auto& session : sessions)
            {
                session->CloseFromServer();
            }
        });
    }

    void WebSocketServer::Send(const std::uint64_t session_id, const std::string& message)
    {
        std::shared_ptr<SessionBase> session;
        {
            std::lock_guard<std::mutex> lock(sessions_mutex_);
            const auto it = sessions_.find(session_id);
            if (it != sessions_.end())
            {
                session = it->second;
            }
        }

        if (session)
        {
            session->SendText(message);
        }
    }

    void WebSocketServer::Broadcast(const std::string& message)
    {
        std::vector<std::shared_ptr<SessionBase>> sessions;
        {
            std::lock_guard<std::mutex> lock(sessions_mutex_);
            sessions.reserve(sessions_.size());
            for (const auto& entry : sessions_)
            {
                sessions.push_back(entry.second);
            }
        }

        for (const auto& session : sessions)
        {
            session->SendText(message);
        }
    }

    void WebSocketServer::EnableTls(const std::string& cert_file, const std::string& key_file,
        const std::string& client_ca_file)
    {
        if (cert_file.empty() || key_file.empty())
        {
            throw std::invalid_argument("--tls-cert and --tls-key are both required");
        }

        ssl_context_ = std::make_unique<asio::ssl::context>(asio::ssl::context::tls_server);
        ssl_context_->set_options(
            asio::ssl::context::default_workarounds |
            asio::ssl::context::no_sslv2 |
            asio::ssl::context::no_sslv3 |
            asio::ssl::context::no_tlsv1 |
            asio::ssl::context::no_tlsv1_1 |
            asio::ssl::context::single_dh_use);
        ssl_context_->use_certificate_chain_file(cert_file);
        ssl_context_->use_private_key_file(key_file, asio::ssl::context::pem);

        if (!client_ca_file.empty())
        {
            ssl_context_->load_verify_file(client_ca_file);
            ssl_context_->set_verify_mode(
                asio::ssl::verify_peer | asio::ssl::verify_fail_if_no_peer_cert);
        }
    }

    std::uint64_t WebSocketServer::NextSessionId()
    {
        std::lock_guard<std::mutex> lock(sessions_mutex_);
        return next_session_id_++;
    }

    void WebSocketServer::RegisterSession(const std::uint64_t session_id,
        std::shared_ptr<SessionBase> session)
    {
        {
            std::lock_guard<std::mutex> lock(sessions_mutex_);
            sessions_[session_id] = std::move(session);
        }
    }

    void WebSocketServer::DoAccept()
    {
        auto socket = std::make_shared<asio::ip::tcp::socket>(io_);
        acceptor_.async_accept(*socket, [this, socket](const asio::error_code& error) {
            if (!error)
            {
                if (ssl_context_)
                {
                    using TlsStream = asio::ssl::stream<asio::ip::tcp::socket>;
                    auto stream = std::make_shared<TlsStream>(std::move(*socket), *ssl_context_);
                    stream->async_handshake(asio::ssl::stream_base::server,
                        [this, stream](const asio::error_code& handshake_error) {
                            if (handshake_error)
                            {
                                return;
                            }

                            const auto id = NextSessionId();
                            auto session = std::make_shared<WsSession<TlsStream>>(
                                std::move(*stream), *this, id, token_);
                            RegisterSession(id, session);
                            session->Start();
                        });
                }
                else
                {
                    const auto id = NextSessionId();
                    auto session = std::make_shared<WsSession<asio::ip::tcp::socket>>(
                        std::move(*socket), *this, id, token_);
                    RegisterSession(id, session);
                    session->Start();
                }
            }

            if (acceptor_.is_open())
            {
                DoAccept();
            }
        });
    }

    void WebSocketServer::OnSessionOpen(const std::uint64_t session_id)
    {
        if (on_connect_)
        {
            Send(session_id, on_connect_(session_id));
        }
    }

    void WebSocketServer::OnSessionMessage(const std::uint64_t session_id, const std::string& message)
    {
        if (on_message_)
        {
            on_message_(session_id, message);
        }
    }

    void WebSocketServer::OnSessionClose(const std::uint64_t session_id)
    {
        std::lock_guard<std::mutex> lock(sessions_mutex_);
        sessions_.erase(session_id);
    }
} // namespace botserver
