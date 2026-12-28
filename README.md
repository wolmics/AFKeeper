# AFKeeper

> [!WARNING]
> **Early alpha.** AFKeeper is still being built. Expect bugs, missing features
> and changes that break your setup. Do not put it on the public internet yet.
> Docker, Linux and sign-in with a real Microsoft account are not fully tested.
> See [`progress/README.md`](progress/README.md) for the plan and its progress.

AFKeeper is a free, self-hosted website for running Minecraft: Java Edition
bots with your own accounts. You link an account, pick a server and start a
bot. The bot keeps the account online, shows you the chat and leaves the server
before it dies.

Built with [Botcraft](https://github.com/adepierre/Botcraft), the open-source
C++ Minecraft bot library by [adepierre](https://github.com/adepierre) and
contributors. Licensed under the [GNU GPL v3](LICENSE).

![Panel of one Minecraft account with its health, chat, low-health limit and server](docs/images/account.png)

[What the bots do](#what-the-bots-do) ·
[Sign-in and data](#sign-in-and-your-data) ·
[Try the demo](#try-the-demo) ·
[Self-host](#self-host-with-docker) ·
[Versions](#version-support) ·
[Contact](#contact) ·
[Credits](#license-and-credits)

## What the bots do

| | Connection bot | Smart bot |
|---|---|---|
| Stays online and reconnects | Yes | Yes |
| Shows the server chat | Yes | Yes |
| Leaves at a health limit you set | Yes | Yes |
| Follows a player | No | Yes |
| Walks to coordinates | No | Yes |
| Writes in chat and runs server commands | No | Yes |

Each Minecraft account has its own panel with its chat, its settings and, for a
Smart bot, an input for messages and server commands such as `/home`.

The person who runs the server decides who gets in. Accounts are invite-only by
default. Admins set limits per user for linked accounts, bots and Smart bots,
and every admin change goes to an audit log.

![Admin panel with users, presets and limits](docs/images/admin.png)

The screenshots show demo mode, so the accounts and bots in them are simulated.

### Rules for use

- Use only Minecraft accounts that you own. Linking checks that the account
  owns Minecraft: Java Edition, and each account runs one bot at a time.
- Ask the server owner first. Many servers do not allow bots or AFK clients.
- Follow the [Minecraft EULA](https://www.minecraft.net/eula) and the
  [Minecraft Usage Guidelines](https://www.minecraft.net/usage-guidelines).

## Sign-in and your data

1. You click **Add account**, and your browser opens Microsoft's
   own sign-in page. AFKeeper never sees your Microsoft password.
2. Microsoft sends you back with a one-time code. AFKeeper uses the OAuth 2.0
   authorization code flow with PKCE and asks for two permissions:
   `XboxLive.signin` and `offline_access`.
3. AFKeeper exchanges the result through Xbox Live for a Minecraft token and
   reads your player name and ID.
4. The website's database keeps your Microsoft refresh token and Minecraft
   token encrypted with AES-256-GCM. The bot process gets only the short-lived
   Minecraft token.

Each AFKeeper server is run by the person who hosts it, and the data stays in
that server's database. **Remove account** in the account's panel deletes its
stored tokens. You can also withdraw access in your
[Microsoft account](https://account.live.com/consent/Manage).

Every host needs their own Microsoft app ID that is approved for Minecraft. For
private use there is also a device-code sign-in with Botcraft's public app ID.
It is off by default. Details are in
[`WebBackend/README.md`](WebBackend/README.md#microsoft-sign-in-and-account-linking).

## Try the demo

Demo mode simulates Minecraft accounts and bots. You need Python 3.10 or newer,
but no Minecraft server and no Microsoft sign-in.

```sh
cd WebBackend
python -m pip install -r requirements.lock
python -m backend --env-file test.env
```

Open `http://127.0.0.1:8000/`. On Windows you can run `run-test.bat` instead.
[`WebBackend/TESTING.md`](WebBackend/TESTING.md) explains the first admin, the
demo sign-in and the tests.

## Self-host with Docker

Requirements: Docker with Compose v2, a domain name, a reverse proxy with HTTPS
and Git.

```sh
git clone https://github.com/wolmics/AFKeeper.git afkeeper
cd afkeeper
sh scripts/fetch-botcraft.sh        # clones Botcraft at the pinned commit
cd deploy
cp .env.example .env                # set PUBLIC_URL, secrets and admin email
docker compose up -d --build
```

Open the website, create the first admin with `ADMIN_SETUP_TOKEN`, then create
users in the **Admin** tab. Read [`deploy/README.md`](deploy/README.md) for the
environment values, TLS, backups, upgrades and a bare-metal setup.

On Windows, run `sh scripts/fetch-botcraft.sh` in Git Bash or WSL. The script
uses Git for Windows.

## How it works

```text
browser --HTTPS--> WebBackend --wss:// + token (+ mTLS)--> BotServer --> Minecraft
                       |
                       +-- SQLite: users, sessions, tokens, accounts, bots, audit
```

- **WebBackend** (`WebBackend/`, Python/FastAPI): serves the website and API,
  owns users, limits, sessions, Minecraft account links and the admin panel.
- **BotServer** (`BotServer/`, C++): runs the bots with Botcraft. It is not
  reachable from the internet.
- **Website** (`WebBackend/web/`, plain HTML/CSS/JS): sign-in, account panels
  and admin page. No build step.
- **Deploy** (`deploy/`): Docker Compose file, environment template, TLS
  certificate script and an example Caddy config.
- Botcraft is an upstream library. It is not stored in this repository.
  `scripts/fetch-botcraft.sh` clones the pinned commit and applies AFKeeper's
  small patch.

## Version support

Live-tested with a real vanilla server: **1.12.2, 1.16.5, 1.18.2, 1.19.4,
1.20.1, 1.20.4, 1.21.1, 1.21.4, 1.21.8, 26.2 and 26.3**.

Botcraft picks the Minecraft version at compile time. AFKeeper builds BotServer
for Minecraft **26.2** by default. Version workers can run other versions next to
it, each in its own process or container (see
[`deploy/README.md`](deploy/README.md)).

The website labels every version from evidence, never by hand:

- **Tested**: this server has a worker for it, and
  `BotServer/tools/live_test.py` passed against a vanilla server of that exact
  version. Results are in `WebBackend/backend/version_evidence.json`.
- **Built but untested**: there is a worker, but no passed live test.
- **Not supported**: this server has no worker for it.

The live tests use an offline-mode vanilla server. They do not cover Microsoft
sign-in, online-mode servers, proxies, or modded and plugin servers.

## Repository layout

| Path | Contents |
|---|---|
| `WebBackend/` | FastAPI backend, website, tests and local test config |
| `BotServer/` | C++ bot server built on Botcraft, its patch for Botcraft, and Python client tools |
| `deploy/` | Docker Compose stack, environment template, Caddy example, TLS script |
| `docs/images/` | Screenshots for this page |
| `FollowBot/` | Older standalone example bot. Not part of the server stack. |
| `scripts/` | Helper scripts, including `fetch-botcraft.sh` |
| `progress/` | Current stage, accepted designs, ten-step plan and progress log |
| `.github/workflows/` | CI: backend tests, BotServer build, image builds, SBOM |

After `sh scripts/fetch-botcraft.sh`, a `Botcraft/` folder holds the upstream
library at the commit pinned in [`botcraft.lock`](botcraft.lock)
(`3e54657a3ccd250657c887baa46a0e43cb0515bf`) plus AFKeeper's patch. It is
ignored by git.

## Contact

- Questions and bugs: [open an issue](../../issues).
- Security problems: report them privately as described in
  [`SECURITY.md`](SECURITY.md). Do not open a public issue.
- Changes: read [`CONTRIBUTING.md`](CONTRIBUTING.md) first.

## License and credits

AFKeeper is free software under the **GNU General Public License, version 3
only** (`GPL-3.0-only`). See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).

- [Botcraft](https://github.com/adepierre/Botcraft) does the hard part: the
  Minecraft protocol, physics and pathfinding. Thanks to adepierre and all
  Botcraft contributors.
- BotServer links Botcraft, which is GPLv3. The whole project is therefore
  released under GPLv3.
- If you share source code, binaries or Docker images built from this
  repository, you must also give recipients the complete corresponding source
  under GPLv3. That includes this repository, the Botcraft source at the pinned
  commit, and AFKeeper's patch in `BotServer/patches/`.
- Running a private copy without sharing it does not trigger the source
  requirement.
- AFKeeper is an independent project. It is not affiliated with, endorsed by or
  sponsored by Mojang Synergies AB, Microsoft Corporation or the Botcraft
  project. "Built with Botcraft" credits the upstream library; it does not use
  the Botcraft name as this project's name.

Third-party components and their licenses are listed in [`NOTICE`](NOTICE).
