# AFKeeper

AFKeeper is a self-hosted platform for Minecraft: Java Edition bots.
Admins create users and set limits. Users link Minecraft accounts, start bots
and watch them from a web page.

AFKeeper is built on [Botcraft](https://github.com/adepierre/Botcraft) and is
licensed under the [GNU GPL v3](LICENSE).

> **Status: private beta.** Bots run on Minecraft 26.2 only. Do not expose the
> service to the public internet yet. See [`progress/README.md`](progress/README.md)
> for the current stage and the plan.

## What it does

- **Invite-only accounts.** The first admin is created once with
  `ADMIN_SETUP_TOKEN`. Admins create users, send one-time invite links, reset
  passwords, disable users and sign out sessions. No email server is needed.
- **Presets and limits.** Starter, Standard and Full presets, plus per-user
  limits for linked accounts, total bots and Smart bots. Limits are enforced on
  account linking, bot start, Smart commands and automatic restore.
- **Two bot kinds.** `CONNECTION` is a light client that only keeps the account
  online and reads chat (no world, physics or pathfinding). `SMART` is the full
  Botcraft client and accepts `follow`, `unfollow`, `goto`, `say` and `cancel`.
  The old names `AFK` and `ACTIVE` still work as aliases.
- **Reported version and capabilities.** BotServer reports its Minecraft
  version (`26.2` today) and the capabilities of each bot kind. Bots carry that
  version in the API and database.
- **Safety stops.** Each bot can disconnect for good when its health drops to a
  set value. Bots reconnect after a disconnect.
- **Safe Microsoft sign-in.** One auth service handles website Microsoft login
  and Minecraft account links. An approved app ID uses browser PKCE; refresh
  and Minecraft tokens are encrypted, pending secrets are single-use, and
  BotServer receives only short-lived Minecraft tokens. A private legacy
  device-code fallback for Botcraft's public app sits behind an explicit flag.
- **Live view.** Start and stop bots, read chat, send commands, link Minecraft
  accounts and manage users from the website.
- **Private network link.** WebBackend talks to BotServer over `wss://` with a
  private certificate authority and a shared token. Mutual TLS is optional.
- **Docker Compose stack.** BotServer, WebBackend and the website run on one
  host. See [`deploy/README.md`](deploy/README.md).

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
- **Website** (`WebBackend/web/`, plain HTML/CSS/JS): landing page, dashboard
  and admin panel. No build step.
- **Deploy** (`deploy/`): Docker Compose file, environment template, TLS
  certificate script and an example Caddy config.
- Botcraft is an upstream library. It is not stored in this repository.
  `scripts/fetch-botcraft.sh` clones the pinned commit and applies AFKeeper's
  small patch.

## Quick start with Docker

Requirements: Docker with Compose v2, a domain name, a reverse proxy with HTTPS
and Git.

```sh
git clone <repository-url> afkeeper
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

## Run locally in demo mode

Demo mode simulates Minecraft accounts and bots. It needs no Minecraft server
and no Microsoft sign-in.

```sh
cd WebBackend
python -m pip install -r requirements.lock
python -m backend --env-file test.env
```

Open `http://127.0.0.1:8000/`. On Windows you can run `run-test.bat` instead.
See [`WebBackend/TESTING.md`](WebBackend/TESTING.md) for the first-admin setup,
the demo sign-in, live mode and test commands.

## Repository layout

| Path | Contents |
|---|---|
| `WebBackend/` | FastAPI backend, website, tests and local test config |
| `BotServer/` | C++ bot server built on Botcraft, its patch for Botcraft, and Python client tools |
| `deploy/` | Docker Compose stack, environment template, Caddy example, TLS script |
| `FollowBot/` | Older standalone example bot. Not part of the server stack. |
| `scripts/` | Helper scripts, including `fetch-botcraft.sh` |
| `progress/` | Current stage, accepted designs, ten-step plan and progress log |
| `.github/workflows/` | CI: backend tests, BotServer build, image builds, SBOM |

After `sh scripts/fetch-botcraft.sh`, a `Botcraft/` folder holds the upstream
library at the commit pinned in [`botcraft.lock`](botcraft.lock)
(`3e54657a3ccd250657c887baa46a0e43cb0515bf`) plus AFKeeper's patch. It is
ignored by git.

## Version support

Botcraft picks the Minecraft version at compile time. AFKeeper builds BotServer
for Minecraft **26.2** only. Other versions are planned through version workers
(steps 6 and 7 in [`progress/README.md`](progress/README.md)). Do not claim
support for another version without a build and a live test.

## License and credits

AFKeeper is free software under the **GNU General Public License, version 3
only** (`GPL-3.0-only`). See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).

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

## Contributing and security

Read [`CONTRIBUTING.md`](CONTRIBUTING.md) before you send a change. Report
security problems privately as described in [`SECURITY.md`](SECURITY.md). Do
not open a public issue for a vulnerability.
