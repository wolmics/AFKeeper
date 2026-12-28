# Self-hosting

Two parts run on your own server:

- **BotServer** (C++): runs the Minecraft bots. Not reachable from the internet.
- **WebBackend** (Python): serves the website and API, owns users, quota limits
  and the admin panel. This is the only public part.

The backend talks to BotServer over `wss://` (TLS) with a private certificate
authority, even on the private Docker network. The Compose stack creates that
certificate on first start; you do not have to configure anything.

Accounts are **invite-only** by default. The first admin is created once with
`ADMIN_SETUP_TOKEN`. After that, admins create users in the Admin tab and copy
their one-time invite links (valid for `INVITE_TTL_HOURS`, default 24 hours).
Admins can also send password reset links, disable users (which stops their
bots and ends their sessions), and sign out sessions. No email server is
needed. Every admin change is recorded in the audit log without passwords or
tokens.

Users can change their own password in **Settings → Change password**. It needs
the current password and signs out the other sessions of that user.

Microsoft sign-in and Minecraft account linking run in WebBackend through one
auth service. For an approved app, set `MS_CLIENT_ID` and register
`https://<your host>/api/auth/microsoft/callback` as the redirect URI (or set
`MS_REDIRECT_URI` to match); sign-in then opens in the browser with
Authorization Code + PKCE. `MICROSOFT_SIGNIN=true` allows website login
with Microsoft, which creates users without an invite; account linking works
with the same app either way. Private
self-hosting can instead set `MS_ALLOW_BOTCRAFT_CLIENT_ID=true` to use
Botcraft's public app ID with the legacy device-code flow (open
`https://www.microsoft.com/link` and enter a code). That fallback is not
phishing-resistant and logs a warning at startup. See `.env.example`.

## Docker Compose (recommended)

Requirements: Docker with Compose v2, a domain name, and a reverse proxy with
HTTPS (the example uses [Caddy](https://caddyserver.com)).

First, from the repository root, fetch the pinned Botcraft source once. The
build needs the resulting `Botcraft/` folder:

```sh
sh scripts/fetch-botcraft.sh
```

1. Copy and edit the environment file:

   ```bash
   cd deploy
   cp .env.example .env
   ```

   Set these values in `.env`:

   - `PUBLIC_URL` and `FRONTEND_URL`: your public address, e.g.
     `https://bots.example.com`.
   - `TOKEN_ENCRYPTION_KEY`: `python3 -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"`
   - `BOTSERVER_TOKEN`: `openssl rand -hex 32`
   - `ADMIN_SETUP_TOKEN` (`openssl rand -hex 16`): required in production. It
     is the secret for the first-admin setup form.
   - `ADMIN_EMAILS` (optional): comma-separated allowlist for the first admin
     email. It does not promote anyone automatically.
   - `MS_CLIENT_ID` and `MS_REDIRECT_URI` (or `MS_TENANT`/`MS_CLIENT_SECRET`):
     approved Microsoft app for browser PKCE sign-in and account linking. For
     private self-hosting only, `MS_ALLOW_BOTCRAFT_CLIENT_ID=true` enables the
     legacy device-code fallback instead (leave `MS_CLIENT_ID` empty).

2. Start the stack:

   ```bash
   docker compose up -d --build
   ```

   The first build compiles Botcraft and downloads the Minecraft assets for the
   chosen version, so it takes several minutes. Later builds reuse the cache.

3. Point your reverse proxy at the backend. The backend is published on
   `127.0.0.1:8000` only. With Caddy, edit `Caddyfile` (replace the host name)
   and run `caddy run --config Caddyfile`. The website is then at
   `https://your-domain/`, the API docs at `/api/docs`.

4. Check that it works: `curl https://your-domain/api/health` must show
   `"bot_server": {"connected": true, ...}`. Also check
   `docker compose logs backend` for `connected to bot server wss://botserver:8765`.

5. Open the website. Because no admin exists yet, it shows the **first-time
   setup** card. Enter your `ADMIN_EMAILS` address, a password and
   `ADMIN_SETUP_TOKEN`. That creates the first admin with the Full preset.
6. Open **Admin → Create user**, enter the user's email, pick a preset
   (Starter, Standard or Full) and optionally override limits. Copy the one-time
   invite link and send it to the user. They open it, set a password and are
   signed in. Then they can link a Minecraft account and start a bot.

`docker compose logs -f backend` and `docker compose logs -f botserver` show
the logs. `docker compose down` stops the stack.

### Several Minecraft versions (version workers)

The stack above runs one BotServer for one Minecraft version. To offer several,
use `docker-compose.workers.yml` **instead**. It starts a container per version
when a bot needs it and stops it when idle.

```bash
# in deploy/.env: WORKER_VERSIONS=1.21.4,26.2 and DEFAULT_MC_VERSION=26.2
sh build-workers.sh
docker compose -f docker-compose.workers.yml up -d --build
```

- The website lists all versions as Tested, Built but untested, or Not
  supported. Only versions with an image here can be picked.
- Each version is its own image (`afkeeper-worker:<version>`), and each build
  compiles Botcraft, so expect several minutes per version.
- Only the small `worker-agent` service can reach Docker. It has no network and
  accepts requests over a private socket from the backend, for allowed versions
  only. Workers publish no ports, drop all capabilities and have a memory limit.
- A crashed worker is restarted with its bots. After three crashes within ten
  minutes its bots stay stopped, and the reason is shown on the bot.
- `WORKER_ISOLATE_SMART=true` gives every Smart bot a container of its own.
- Workers keep running while the backend restarts. `docker compose down` does
  not stop them; remove them first with
  `docker rm -f $(docker ps -aq --filter label=afkeeper.worker)`.
- Both Compose files use the same `backend-data` volume when run from this
  folder, so you can switch and keep users and accounts. Stop one stack before
  you start the other.
- After rebuilding a worker image, remove the running worker of that version so
  the next bot starts the new image.

### TLS to BotServer

The `botserver` container starts with `--tls-cert /certs/server.crt --tls-key
/certs/server.key` through `BotServer/docker-entrypoint.sh`. If `/certs` has no
certificate yet, it runs `deploy/gen-botserver-certs.sh` to create:

- `ca.crt`: a small private certificate authority.
- `server.crt` / `server.key`: a server certificate for the names `botserver`,
  `localhost` and `127.0.0.1`.

The `botserver-certs` volume is mounted read-only in the backend, which uses
`BOTSERVER_URL=wss://botserver:8765` and `BOTSERVER_CA_FILE=/certs/ca.crt`. The
backend retries until the file exists, so the start order does not matter. It
never falls back to plaintext `ws://`.

To use your own certificate, mount a folder with `server.crt` (full chain),
`server.key` and `ca.crt` into `/certs` of both services in place of the
`botserver-certs` volume. If `ca.crt` is missing, `server.crt` is trusted as a
self-signed certificate. Optional mutual TLS: add `--tls-client-ca <pem>` to the
`botserver` command and set `BOTSERVER_CLIENT_CERT_FILE` and
`BOTSERVER_CLIENT_KEY_FILE` in `.env`.

### Data and backups

Two named volumes hold all state:

- `backend-data`: the SQLite database (`/data/backend.db`). Contains users,
  sessions, invite/reset token hashes, encrypted Microsoft and Minecraft
  tokens, accounts, bots and audit log. This is the only place refresh tokens
  are stored; back it up together with `TOKEN_ENCRYPTION_KEY`.
- `botserver-certs`: the generated TLS CA and server certificate. Keep it with
  the database if you want the backend to keep trusting the old certificate;
  deleting it only makes BotServer generate a new one on the next start.

BotServer keeps no login cache: the backend sends a short-lived Minecraft
access token for each bot start or restart. Microsoft sign-in and account
linking run in the backend (one auth service, browser PKCE for an approved app
ID; see the Microsoft variables in `.env.example`).

Keep `TOKEN_ENCRYPTION_KEY` safe: the database cannot decrypt stored Minecraft
tokens without it. To upgrade, pull the new code and run
`docker compose up -d --build` again; the volumes stay. To start from scratch,
run `docker compose down -v` (this deletes users, accounts and bot logins).

## Without Docker (Linux, bare metal)

1. Build BotServer (needs CMake, a C++17 compiler, OpenSSL and zlib headers):

   ```bash
   cmake -S BotServer -B BotServer/build \
     -DCMAKE_BUILD_TYPE=Release \
     -DBOTCRAFT_GAME_VERSION=26.2 \
     -DBOTCRAFT_OUTPUT_DIR="$PWD/Botcraft"
   cmake --build BotServer/build --parallel --target BotServer
   ```

2. Run BotServer from a folder that contains the assets (Botcraft's `bin`):

   ```bash
   # from the repo root: create certs/ca.crt, certs/server.crt, certs/server.key
   sh deploy/gen-botserver-certs.sh certs

   cd Botcraft/bin
   ../../BotServer/build/bin/BotServer --bind 127.0.0.1 --port 8765 \
     --token "$BOTSERVER_TOKEN" \
     --tls-cert ../../certs/server.crt --tls-key ../../certs/server.key
   ```

   The banner prints `wss://127.0.0.1:8765`. BotServer does not read or write
   `botcraft_cached_credentials.json`; WebBackend owns Microsoft sign-in and
   sends short-lived Minecraft tokens. The generated certificate covers
   `botserver`, `localhost` and `127.0.0.1`; for another host name pass
   `EXTRA_SAN=DNS:my-host` when running the script.

3. Run the backend with the environment from `.env`. Set
   `BOTSERVER_URL=wss://localhost:8765` and
   `BOTSERVER_CA_FILE=/absolute/path/to/certs/ca.crt`:

   ```bash
   cd WebBackend
   python3 -m pip install -r requirements.lock
   python3 -m backend --env-file .env
   ```

   Use the `deploy/.env.example` values, but keep `HOST=127.0.0.1`
   and leave out the Docker-only overrides (`DB_PATH=/data/...`,
   `FORWARDED_ALLOW_IPS=*`). Default `DB_PATH` is `data/backend.db`.

4. Put a reverse proxy with TLS in front of `127.0.0.1:8000`, or let uvicorn do
   TLS itself with `TLS_CERTFILE` and `TLS_KEYFILE`.

A small systemd unit for the backend:

```ini
[Unit]
Description=AFKeeper web backend
After=network.target

[Service]
WorkingDirectory=/opt/afkeeper/WebBackend
EnvironmentFile=/opt/afkeeper/WebBackend/.env
ExecStart=/usr/bin/python3 -m backend
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Production checklist

- `APP_ENV=production`, `PUBLIC_URL` is your HTTPS address, `COOKIE_SECURE=true`.
- `ADMIN_SETUP_TOKEN` is set and not shared publicly. Remove or rotate it after
  the first admin exists if you do not need the recovery path. Keep at least
  one active admin.
- BotServer listens on wss:// with a private CA; port 8765 is not published to
  the internet. `BOTSERVER_CA_FILE` points at the CA certificate.
- Back up `backend-data` and `botserver-certs` (or their folders), and keep
  `TOKEN_ENCRYPTION_KEY` somewhere safe.
- Users can change their own password in Settings; check that the change
  signs out other sessions.
- Check the audit log in the Admin tab after admin changes.
- Keep `REGISTRATION_ENABLED=false` unless you want public sign-up. Keep
  `MICROSOFT_SIGNIN=false` unless you want website Microsoft sign-in. Both are
  off by default.
- Optional: add mutual TLS (see the TLS section above).

## Caveats

- One backend process only. Rate limits and login flows are held in memory and
  in SQLite; do not run two backend replicas against the same database.
- There is no email server integration. Invite and reset links are shown once
  to the admin, who sends them directly. A user who forgot their password needs
  an admin to create a reset link. Two-factor login is not implemented.
- Disabling a user stops their bots and revokes access. Lowering a user's
  limits does not stop running bots; it blocks new bots, Smart commands without
  a Smart slot, and auto-restore beyond the limits.
- The `botserver` image is built for one Minecraft version (`26.2` by default).
  Change `BOTCRAFT_GAME_VERSION` in `.env` if your server runs another version,
  or use version workers to run several.
