// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

// BotServer - local Botcraft bot server.
//
// The manager connects over WebSocket, sends JSON commands and receives bot
// events. See tools/bot_client.py for a minimal manager example.

#include "BotRegistry.hpp"
#include "Events.hpp"
#include "WebSocketServer.hpp"

#include <nlohmann/json.hpp>

#include <asio.hpp>
#include <botcraft/Utilities/Logger.hpp>

#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstdlib>
#include <exception>
#include <iostream>
#include <string>
#include <thread>

namespace
{
    std::atomic<bool> g_stop{ false };

    extern "C" void OnSignal(int)
    {
        g_stop = true;
    }

    struct Options
    {
        std::string bind_address = "127.0.0.1";
        unsigned short port = 8765;
        std::string token;
        std::string tls_cert;
        std::string tls_key;
        std::string tls_client_ca;
        int reconnect_delay_s = 15;
        bool exit_with_stdin = false;
        bool help = false;
    };

    void ShowHelp(const char* program)
    {
        std::cout
            << "Usage: " << program << " [options]\n"
            << "Options:\n"
            << "\t--bind <address>\tAddress to listen on (default 127.0.0.1)\n"
            << "\t--port <port>\t\tWebSocket port (default 8765)\n"
            << "\t--token <token>\t\tShared token required on connect\n"
            << "\t\t\t\t(default: BOTSERVER_TOKEN from the environment)\n"
            << "\t--tls-cert <pem>\t\tServe wss:// with this certificate chain\n"
            << "\t--tls-key <pem>\t\tPrivate key for --tls-cert\n"
            << "\t--tls-client-ca <pem>\tRequire client certificates from this CA (mutual TLS)\n"
            << "\t--reconnect-delay <s>\tDefault reconnect delay for bots (default 15)\n"
            << "\t--exit-with-stdin\tStop all bots and exit when stdin closes, so a worker\n"
            << "\t\t\t\tnever outlives the manager that started it\n"
            << "\t-h, --help\t\tShow this help\n";
    }

    bool ParseOptions(const int argc, char* argv[], Options& options)
    {
        for (int i = 1; i < argc; ++i)
        {
            const std::string arg = argv[i];
            const auto value = [&](const std::string& name) -> std::string {
                if (i + 1 >= argc)
                {
                    std::cerr << name << " requires an argument\n";
                    return "";
                }
                return argv[++i];
            };

            if (arg == "-h" || arg == "--help")
            {
                options.help = true;
                return true;
            }
            else if (arg == "--bind")
            {
                options.bind_address = value(arg);
            }
            else if (arg == "--port")
            {
                options.port = static_cast<unsigned short>(std::strtoul(value(arg).c_str(), nullptr, 10));
            }
            else if (arg == "--token")
            {
                options.token = value(arg);
            }
            else if (arg == "--tls-cert")
            {
                options.tls_cert = value(arg);
            }
            else if (arg == "--tls-key")
            {
                options.tls_key = value(arg);
            }
            else if (arg == "--tls-client-ca")
            {
                options.tls_client_ca = value(arg);
            }
            else if (arg == "--reconnect-delay")
            {
                options.reconnect_delay_s = std::atoi(value(arg).c_str());
            }
            else if (arg == "--exit-with-stdin")
            {
                options.exit_with_stdin = true;
            }
            else
            {
                std::cerr << "Unknown argument: " << arg << "\n";
                return false;
            }
        }

        return true;
    }
} // namespace

int main(int argc, char* argv[])
{
    Options options;
    // The environment keeps the token out of the process list.
    if (const char* token = std::getenv("BOTSERVER_TOKEN"))
    {
        options.token = token;
    }
    if (!ParseOptions(argc, argv, options))
    {
        ShowHelp(argv[0]);
        return 1;
    }
    if (options.help)
    {
        ShowHelp(argv[0]);
        return 0;
    }

    Botcraft::Logger::GetInstance().SetLogLevel(Botcraft::LogLevel::Info);
    Botcraft::Logger::GetInstance().SetFilename("");
    Botcraft::Logger::GetInstance().RegisterThread("main");

    std::signal(SIGINT, OnSignal);
    std::signal(SIGTERM, OnSignal);

    try
    {
        asio::io_context io;
        botserver::EventBus events;
        botserver::BotRegistry registry(events, options.reconnect_delay_s);
        botserver::WebSocketServer server(io, options.bind_address, options.port, options.token);

        server.SetHandlers(
            [&registry](const std::uint64_t) {
                return registry.SyncMessage();
            },
            [&registry, &server](const std::uint64_t session_id, const std::string& text) {
                try
                {
                    const auto message = nlohmann::json::parse(text);
                    server.Send(session_id, registry.HandleMessage(message));
                }
                catch (const std::exception& exception)
                {
                    const nlohmann::json reply = {
                        { "ok", false },
                        { "error", std::string("invalid message: ") + exception.what() }
                    };
                    server.Send(session_id, reply.dump());
                }
            });

        if (!options.tls_cert.empty() || !options.tls_key.empty() || !options.tls_client_ca.empty())
        {
            server.EnableTls(options.tls_cert, options.tls_key, options.tls_client_ca);
        }

        server.Start();

        std::thread io_thread([&io]() { io.run(); });

        std::cout << "BotServer listening on " << (server.TlsEnabled() ? "wss://" : "ws://")
            << options.bind_address << ":" << options.port << " (protocol 4, MC " << botserver::McVersion()
            << ")\n";
        if (options.token.empty())
        {
            std::cout << "No token set: only start this on a trusted interface.\n";
        }
        std::cout << std::flush;

        if (options.exit_with_stdin)
        {
            // Detached: the read cannot be interrupted when the process
            // stops for another reason.
            std::thread([]() {
                while (std::cin.get() != std::char_traits<char>::eof())
                {
                }
                g_stop = true;
            }).detach();
        }

        while (!g_stop)
        {
            const auto event = events.WaitPop(std::chrono::milliseconds(200));
            if (event)
            {
                server.Broadcast(*event);
            }
        }

        std::cout << "Shutting down...\n";
        registry.StopAll();

        // Flush the "stopped" status events before closing the socket.
        while (const auto event = events.WaitPop(std::chrono::milliseconds(0)))
        {
            server.Broadcast(*event);
        }

        server.Stop();
        io_thread.join();
        return 0;
    }
    catch (const std::exception& exception)
    {
        std::cerr << "Fatal: " << exception.what() << "\n";
        return 1;
    }
}
