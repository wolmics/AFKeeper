// SPDX-FileCopyrightText: 2026 AFKeeper contributors
// SPDX-License-Identifier: GPL-3.0-only

// FollowBot - Botcraft bot (Minecraft 26.2)
//
//  * Connects to the server given with --address
//  * Reconnects every 60 s if the connection drops / fails
//  * Disconnects and NEVER reconnects when health <= --min-health
//  * When "Wolmics" says "follow" (public chat or /msg) the bot starts following
//    him with pathfinding; saying it again stops it
//  * Microsoft accounts: --login <name> (new account), --profile <name> (cached
//    account), or an interactive menu when neither is given

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <csignal>
#include <cmath>
#include <fstream>
#include <iostream>
#include <memory>
#include <optional>
#include <string>
#include <thread>
#include <vector>

#include <botcraft/AI/SimpleBehaviourClient.hpp>
#include <botcraft/AI/Tasks/PathfindingTask.hpp>
#include <botcraft/Game/Entities/EntityManager.hpp>
#include <botcraft/Game/Entities/LocalPlayer.hpp>
#include <botcraft/Game/Entities/EntityType.hpp>
#include <botcraft/Game/Entities/entities/PlayerEntity.hpp>
#include <botcraft/Game/Vector3.hpp>
#include <botcraft/Utilities/Logger.hpp>

#include <protocolCraft/Handler.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundPlayerChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundSystemChatPacket.hpp>
#include <protocolCraft/Packets/Game/Clientbound/ClientboundSetHealthPacket.hpp>

using namespace std::chrono_literals;

// ---------------------------------------------------------------- settings --
static const std::string CONTROLLER_NAME = "Wolmics";
static const std::string FOLLOW_KEYWORD = "follow";
static const std::string PROFILES_FILE = "followbot_profiles.txt"; // our own list of used profile names
static constexpr auto RECONNECT_DELAY = 60s;

static std::atomic<bool> g_stop{ false };
extern "C" void OnSignal(int) { g_stop = true; }

// ----------------------------------------------------------------- helpers --
static std::string ToLower(std::string s)
{
    std::transform(s.begin(), s.end(), s.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return s;
}

static std::string Trim(const std::string& s)
{
    const auto b = s.find_first_not_of(" \t\r\n");
    if (b == std::string::npos) return "";
    const auto e = s.find_last_not_of(" \t\r\n");
    return s.substr(b, e - b + 1);
}

static bool IsNameChar(char c)
{
    return std::isalnum(static_cast<unsigned char>(c)) || c == '_';
}

// Plain message from a signed player chat packet: is it just "follow"?
static bool IsFollowCommand(const std::string& msg)
{
    return ToLower(Trim(msg)) == FOLLOW_KEYWORD;
}

// Server-formatted line (system chat), e.g.
//   "<Wolmics> follow", "Wolmics whispers to you: follow", "[Wolmics -> me] follow"
// The line must START with the controller name and END with the keyword, so
// another player can't trigger it by typing "Wolmics follow" in chat.
static bool IsFollowCommandFromSystemLine(const std::string& line_raw)
{
    const std::string line = ToLower(Trim(line_raw));
    const std::string name = ToLower(CONTROLLER_NAME);

    size_t start = 0;
    while (start < line.size() && !std::isalnum(static_cast<unsigned char>(line[start])) && line[start] != '_')
        ++start;
    if (line.compare(start, name.size(), name) != 0) return false;
    const size_t after = start + name.size();
    if (after < line.size() && IsNameChar(line[after])) return false; // longer name, e.g. "WolmicsFan"

    if (line.size() < FOLLOW_KEYWORD.size() + after + 1) return false;
    if (line.compare(line.size() - FOLLOW_KEYWORD.size(), FOLLOW_KEYWORD.size(), FOLLOW_KEYWORD) != 0) return false;
    const char before = line[line.size() - FOLLOW_KEYWORD.size() - 1];
    return !IsNameChar(before);
}

// --------------------------------------------------------------------- bot --
class FollowBot : public Botcraft::SimpleBehaviourClient
{
public:
    explicit FollowBot(const float min_health_) :
        Botcraft::SimpleBehaviourClient(false),
        min_health(min_health_)
    {
        worker = std::thread(&FollowBot::FollowLoop, this);
    }

    ~FollowBot() override
    {
        worker_quit = true;
        following = false;
        if (worker.joinable()) worker.join();
    }

    bool LowHealthTriggered() const { return low_health_triggered; }

protected:
    // --- low health: only raise a flag here, main thread does the disconnect
    //     (disconnecting from inside a packet handler could deadlock)
    void Handle(ProtocolCraft::ClientboundSetHealthPacket& packet) override
    {
        Botcraft::SimpleBehaviourClient::Handle(packet);
        if (packet.GetHealth() <= min_health)
        {
            LOG_WARNING("Health is " << packet.GetHealth() << " (limit " << min_health << "), quitting");
            low_health_triggered = true;
        }
    }

    // --- chat with sender info (public chat and /msg on vanilla-style servers)
    void Handle(ProtocolCraft::ClientboundPlayerChatPacket& packet) override
    {
        Botcraft::SimpleBehaviourClient::Handle(packet);

        if (!IsFollowCommand(packet.GetBody().GetContent())) return;

        const std::optional<std::string> sender = FindPlayerNameByUUID(packet.GetSender());
        if (sender && ToLower(*sender) == ToLower(CONTROLLER_NAME))
        {
            ToggleFollow();
        }
    }

    // --- server-formatted chat (plugins / some whisper formats)
    void Handle(ProtocolCraft::ClientboundSystemChatPacket& packet) override
    {
        Botcraft::SimpleBehaviourClient::Handle(packet);

        if (IsFollowCommandFromSystemLine(packet.GetContent().GetText()))
        {
            ToggleFollow();
        }
    }

private:
    void ToggleFollow()
    {
        const bool now = !following.load();
        following = now;
        LOG_INFO((now ? "Now following " : "Stopped following ") << CONTROLLER_NAME);
    }

    std::optional<std::string> FindPlayerNameByUUID(const ProtocolCraft::UUID& uuid)
    {
        auto em = GetEntityManager();
        if (!em) return std::nullopt;
        for (const auto& [id, entity] : em->GetEntities())
        {
            if (entity && entity->GetType() == Botcraft::EntityType::Player
                && entity->GetUUID() == uuid)
            {
                return std::static_pointer_cast<Botcraft::PlayerEntity>(entity)->GetName();
            }
        }
        return std::nullopt;
    }

    std::optional<Botcraft::Vector3<double>> FindControllerPosition()
    {
        auto em = GetEntityManager();
        if (!em) return std::nullopt;
        const std::string wanted = ToLower(CONTROLLER_NAME);
        for (const auto& [id, entity] : em->GetEntities())
        {
            if (entity && entity->GetType() == Botcraft::EntityType::Player)
            {
                auto player = std::static_pointer_cast<Botcraft::PlayerEntity>(entity);
                if (ToLower(player->GetName()) == wanted)
                {
                    return player->GetPosition();
                }
            }
        }
        return std::nullopt;
    }

    // Worker thread, idles until following is enabled
    void FollowLoop()
    {
        Botcraft::Logger::GetInstance().RegisterThread("follow");
        bool warned_missing = false;

        while (!worker_quit)
        {
            if (!following || GetShouldBeClosed())
            {
                warned_missing = false;
                std::this_thread::sleep_for(200ms);
                continue;
            }

            const auto target = FindControllerPosition();
            const auto local = GetLocalPlayer();
            if (!target || !local)
            {
                if (!warned_missing)
                {
                    LOG_WARNING(CONTROLLER_NAME << " is not visible (out of render distance?), waiting...");
                    warned_missing = true;
                }
                std::this_thread::sleep_for(500ms);
                continue;
            }
            warned_missing = false;

            const auto me = local->GetPosition();
            const double dx = target->x - me.x;
            const double dz = target->z - me.z;
            const double dist_xz = std::sqrt(dx * dx + dz * dz);

            if (dist_xz > 3.0 || std::abs(target->y - me.y) > 3.0)
            {
                const Botcraft::Position goal(
                    static_cast<int>(std::floor(target->x)),
                    static_cast<int>(std::floor(target->y)),
                    static_cast<int>(std::floor(target->z)));
                // End up 1-2 blocks from him. Blocks until the path is done/failed.
                Botcraft::GoTo(*this, goal, 2, 1);
            }
            std::this_thread::sleep_for(400ms);
        }
    }

    const float min_health;
    std::atomic<bool> low_health_triggered{ false };
    std::atomic<bool> following{ false };
    std::atomic<bool> worker_quit{ false };
    std::thread worker;
};

// --------------------------------------------------------------- profiles ---
static std::vector<std::string> LoadProfiles()
{
    std::vector<std::string> profiles;
    std::ifstream in(PROFILES_FILE);
    std::string line;
    while (std::getline(in, line))
    {
        line = Trim(line);
        if (!line.empty()) profiles.push_back(line);
    }
    return profiles;
}

static void SaveProfile(const std::string& name)
{
    const auto profiles = LoadProfiles();
    if (std::find(profiles.begin(), profiles.end(), name) != profiles.end()) return;
    std::ofstream out(PROFILES_FILE, std::ios::app);
    out << name << "\n";
}

// Interactive menu: pick an existing account or create a new one
static std::string ChooseProfileInteractively(bool& is_new)
{
    const auto profiles = LoadProfiles();
    std::cout << "\nMicrosoft accounts:\n";
    for (size_t i = 0; i < profiles.size(); ++i)
        std::cout << "  [" << i + 1 << "] " << profiles[i] << "\n";
    std::cout << "  [n] Sign in with a NEW account\n> " << std::flush;

    std::string input;
    std::getline(std::cin, input);
    input = Trim(input);

    if (!profiles.empty() && !input.empty() && std::all_of(input.begin(), input.end(), ::isdigit))
    {
        const size_t idx = std::stoul(input);
        if (idx >= 1 && idx <= profiles.size())
        {
            is_new = false;
            return profiles[idx - 1];
        }
    }

    // new account
    std::string name;
    while (name.empty())
    {
        std::cout << "Name for this new profile (any label, e.g. 'alt1'): " << std::flush;
        std::getline(std::cin, name);
        name = Trim(name);
        if (std::cin.eof()) throw std::runtime_error("No profile chosen");
        if (std::find(profiles.begin(), profiles.end(), name) != profiles.end())
        {
            std::cout << "That profile already exists.\n";
            name.clear();
        }
    }
    is_new = true;
    return name;
}

// -------------------------------------------------------------------- args --
struct Args
{
    bool help = false;
    std::string address;
    std::string profile;     // cached account to use
    std::string new_login;   // new account to sign in with
    float min_health = 6.0f; // 3 hearts
    int return_code = 0;
};

static void ShowHelp(const char* argv0)
{
    std::cout << "Usage: " << argv0 << " --address <host[:port]> [options]\n"
        << "Options:\n"
        << "\t-h, --help\t\tShow this help\n"
        << "\t--address <addr>\tServer to connect to (required)\n"
        << "\t--profile <name>\tStart with an already signed-in Microsoft account\n"
        << "\t--login <name>\t\tSign in with a NEW Microsoft account, stored under <name>\n"
        << "\t--min-health <hp>\tDisconnect for good when health <= hp (default 6 = 3 hearts)\n"
        << "\nWithout --profile / --login an interactive account menu is shown.\n"
        << std::endl;
}

static Args ParseCommandLine(int argc, char* argv[])
{
    Args args;
    auto need_value = [&](int& i, const std::string& opt) -> const char* {
        if (i + 1 >= argc)
        {
            std::cerr << opt << " requires an argument\n";
            args.return_code = 1;
            return nullptr;
        }
        return argv[++i];
    };

    for (int i = 1; i < argc && args.return_code == 0; ++i)
    {
        const std::string arg = argv[i];
        if (arg == "-h" || arg == "--help") { args.help = true; return args; }
        else if (arg == "--address")    { if (auto v = need_value(i, arg)) args.address = v; }
        else if (arg == "--profile")    { if (auto v = need_value(i, arg)) args.profile = v; }
        else if (arg == "--login")      { if (auto v = need_value(i, arg)) args.new_login = v; }
        else if (arg == "--min-health") { if (auto v = need_value(i, arg)) args.min_health = std::stof(v); }
        else
        {
            std::cerr << "Unknown argument: " << arg << "\n";
            args.return_code = 1;
        }
    }
    return args;
}

// -------------------------------------------------------------------- main --
int main(int argc, char* argv[])
{
    try
    {
        Botcraft::Logger::GetInstance().SetLogLevel(Botcraft::LogLevel::Info);
        Botcraft::Logger::GetInstance().SetFilename("");
        Botcraft::Logger::GetInstance().RegisterThread("main");

        const Args args = ParseCommandLine(argc, argv);
        if (args.help) { ShowHelp(argv[0]); return 0; }
        if (args.return_code != 0) { ShowHelp(argv[0]); return args.return_code; }
        if (args.address.empty())
        {
            std::cerr << "--address is required\n";
            ShowHelp(argv[0]);
            return 1;
        }

        // ---- which Microsoft account?
        std::string profile;
        bool is_new = false;
        if (!args.new_login.empty())
        {
            const auto existing = LoadProfiles();
            if (std::find(existing.begin(), existing.end(), args.new_login) != existing.end())
            {
                std::cerr << "Profile '" << args.new_login << "' already exists. "
                    "Use --profile " << args.new_login << " or pick another name.\n";
                return 1;
            }
            profile = args.new_login;
            is_new = true;
        }
        else if (!args.profile.empty())
        {
            profile = args.profile;
        }
        else
        {
            profile = ChooseProfileInteractively(is_new);
        }

        std::signal(SIGINT, OnSignal);
        std::signal(SIGTERM, OnSignal);

        // ---- connect / reconnect loop
        while (!g_stop)
        {
            bool connected_once = false;
            {
                FollowBot client(args.min_health);
                client.SetAutoRespawn(true);

                try
                {
                    LOG_INFO("Connecting to " << args.address << " with profile '" << profile << "'");
                    // First run with an unknown profile name -> Botcraft prints a
                    // microsoft.com/link URL + code. Token is cached under 'profile'.
                    client.ConnectMicrosoft(args.address, profile);
                    connected_once = true;
                    if (is_new)
                    {
                        SaveProfile(profile);
                        is_new = false;
                    }
                }
                catch (const std::exception& e)
                {
                    LOG_ERROR("Connection failed: " << e.what());
                }

                if (connected_once)
                {
                    while (!g_stop && !client.GetShouldBeClosed() && !client.LowHealthTriggered())
                    {
                        std::this_thread::sleep_for(100ms);
                    }

                    if (client.LowHealthTriggered())
                    {
                        LOG_WARNING("Low health -> disconnecting, NOT reconnecting");
                        client.Disconnect();
                        return 3;
                    }
                    if (g_stop)
                    {
                        client.Disconnect();
                        return 0;
                    }
                    LOG_WARNING("Disconnected from server");
                }
            } // client destroyed here

            // wait 60 s (interruptible) before the next attempt
            LOG_INFO("Retrying in " << RECONNECT_DELAY.count() << " s");
            for (int i = 0; i < RECONNECT_DELAY.count() * 10 && !g_stop; ++i)
            {
                std::this_thread::sleep_for(100ms);
            }
        }
        return 0;
    }
    catch (const std::exception& e)
    {
        LOG_FATAL("Exception: " << e.what());
        return 1;
    }
    catch (...)
    {
        LOG_FATAL("Unknown exception");
        return 2;
    }
}
