# WebBackend

The public website and API for AFKeeper. It owns website accounts,
Minecraft account links, quota limits and the admin view, and is the only client
that talks to BotServer.

```
browser ──HTTPS──> WebBackend ──wss:// + token (+ mTLS)──> BotServer ──> Minecraft
                        │
                        ├── SQLite: users, sessions, tokens, accounts, bots, audit
                        └── Botcraft device-code sign-in over BotServer
```

## What it does

- **Invite-only accounts** (default). The first admin is created once with
  `ADMIN_SETUP_TOKEN`. Admins create users, copy one-time invite links, set a
  preset or custom limits, disable/enable users, send password reset links and
  sign out sessions. Public registration is opt-in and never grants admin.
- **One-time links**. Invite and password-reset tokens are random, stored only
  as SHA-256 hashes, work once and expire after `INVITE_TTL_HOURS` (default 24).
  No email server is needed; the admin sends the link directly.
- **Last-admin protection and audit log**. Admins cannot disable, reset or
  demote themselves, at least one active admin always remains, and every admin
  change is written to an audit log without passwords or tokens.
- **Change password** in Settings: verifies the current password, stores a new
  scrypt hash, signs out all other sessions and keeps this browser signed in.
- **Presets and per-user limits** enforced on the server:
  - **Starter**: 3 accounts, 3 bots, 0 Smart bots (Connection only, read-only chat).
  - **Standard**: 10 accounts, 6 bots, 2 Smart bots.
  - **Full**: 20 accounts, 10 bots, 10 Smart bots.
  - Custom values are allowed (`max_smart_bots <= max_bots`). Bot kinds are
    `CONNECTION` (light client) and `SMART` (full client); the old names `AFK`
    and `ACTIVE` are accepted as input aliases and stored in canonical form.
- **Botcraft sign-in in BotServer**: linking a Minecraft account starts
  Botcraft's Microsoft device flow (`--botcraft-auth`). Botcraft stores the
  refresh token in its own cache and the website only keeps the profile key.
- **Admin panel**: create users with one-time link box and copy button, edit
  status/preset/limits/admin role, disable/enable, reset password, new invite,
  sign out sessions, running bots, stats and audit log.
- **Bot lifecycle**: start, stop, live status, low-health disconnect, chat
  events over SSE. Bots report their Minecraft version and capabilities.
- Microsoft sign-in for *website* accounts (separate from Minecraft links) with
  the public device-code flow: optional toggle, off by default, no Azure app.
- TLS (wss://) and optional mutual TLS towards BotServer. The Docker Compose
  stack in [`../deploy`](../deploy/README.md) turns it on automatically.

## Run locally

```bash
cd WebBackend
python -m pip install -r requirements.lock
```

The ready-made Windows test configuration is [`test.env`](test.env). From
`WebBackend`:

```bat
run-test.bat
```

This starts the backend in demo mode (simulated Minecraft accounts/bots, no
Minecraft server or Azure). Open the exact origin `http://127.0.0.1:8000/`.

To run the real stack, build BotServer first (see `../BotServer/README.md`)
then:

```bat
run-test.bat live
```

Live mode starts BotServer with `--botcraft-auth`, waits for its port, and runs
the backend with `DEMO_MODE=false`. In live mode:

1. Open `http://127.0.0.1:8000/`.
2. On the first-time setup card, create the admin with
   `admin@example.com` and the `ADMIN_SETUP_TOKEN` from `test.env`
   (`test-setup-token` locally).
3. Open **Admin → Create user**, copy the invite link and send it to the user.
4. The user opens the link, sets a password and is signed in.
5. Click **Link a Minecraft account**, open the displayed
   `https://www.microsoft.com/link`, and enter the code.
6. Start a Connection or Smart client on your server.

In demo mode you can also use the demo sign-in at the bottom of the login card,
pick a preset and tick **Demo admin** to open the admin panel without setup.
Delete `data/test.db` to start over.

## Account setup (invite-only)

- **First admin**: while no active admin exists, `GET /api/health` reports
  `setup_required: true` and the website shows the setup card.
  `POST /api/auth/setup` needs `ADMIN_SETUP_TOKEN` and creates the first admin
  with the Full preset. If `ADMIN_EMAILS` is set, the email must be on that
  list; it is an allowlist for setup only and never promotes anyone on
  registration or login. The setup works once. `APP_ENV=production` refuses to
  start without `ADMIN_SETUP_TOKEN`.
- **Create a user**: `POST /api/admin/users` creates a user with status
  `invited` and returns a link `FRONTEND_URL/?invite=<token>` (shown once in
  the Admin tab with a copy button). Creating a new invite replaces the old
  link; old links become invalid.
- **Accept an invite**: `GET /api/auth/invites/{token}` shows the purpose and
  the account email. `POST /api/auth/invites/{token}` with `{password}` sets
  the password, marks the user `active`, deletes every token and session of the
  user and signs them in.
- **Disable / enable**: disabling revokes sessions and links, stops the user's
  running bots, and blocks login and Microsoft sign-in. Enabling returns the
  user to `active`; a user without a password needs a new invite link to sign
  in.
- **Password reset**: admins create a one-time link `FRONTEND_URL/?reset=<token>`
  for an active user. Accepting it sets the new password and signs out every
  existing session. Password reset never shows or creates a password for the
  admin.
- **Sessions**: admins can sign out all sessions of a user. Admins cannot
  disable, reset or demote themselves, and the server always keeps at least
  one active admin.
- **Audit log**: `user.create`, `user.update`, `user.disable`, `user.enable`,
  `user.invite`, `user.reset_password`, `user.revoke_sessions`, `admin.setup`,
  `auth.invite_accepted` and `auth.password_reset`, with actor, target, time
  and non-secret details.

## Presets and limits

| Preset | Linked accounts | Bots at once | Smart bots | Commands |
|---|---|---|---|---|
| Starter | 3 | 3 | 0 | none (chat read-only) |
| Standard | 10 | 6 | 2 | follow, unfollow, goto, say, cancel |
| Full | 20 | 10 | 10 | follow, unfollow, goto, say, cancel |

Presets live in `backend/plans.py`; `DEFAULT_PRESET` picks the preset for new
users created by optional public registration or Microsoft sign-in. Each user
row stores the effective `max_accounts`, `max_bots` and `max_smart_bots`, so an
admin can override any value with `PATCH /api/admin/users/{id}`. Changing a
preset resets limits to the preset values unless limits are sent too; sending
only limits keeps the preset name and makes them custom. `max_smart_bots` can
never be higher than `max_bots`.

Limits are checked in one place, `BotService`, for account linking, starting a
bot, Smart commands and automatic restore. Lowering a limit never stops running
bots; it blocks new starts, new commands when no Smart slot remains, and
auto-restore beyond the current limits. `can_send_commands` is true only when
`max_smart_bots > 0`. Smart bots use the `SMART` kind; quota queries count
rows with `kind = 'SMART'`.

Public registration (`REGISTRATION_ENABLED=true`, off by default) creates a
user with `DEFAULT_PRESET` and never grants admin.

## Minecraft account linking (Botcraft)

`POST /api/accounts/botcraft/start` asks BotServer for `auth.start` with a new
profile key. BotServer runs Botcraft's device flow and sends `event.auth`
messages back:

1. `code` — the website shows `verification_uri` + `user_code`.
2. `success` — the backend stores an account row with
   `token_source="botcraft"` and `auth_profile="<cache key>"`.
3. `error` / `cancelled` / expiry — shown in the dialog.

Starting a bot with such an account sends `{"auth":{"profile":"..."}}`; Botcraft
refreshes its cache when it connects. The backend never stores that refresh
token. Removing an account from the website leaves Botcraft's cache file alone.
Linking is refused when the user is disabled or already at `max_accounts`.

BotServer must advertise `botcraft-auth` in its `sync` message. If it does not,
the website disables the button and says to restart BotServer with
`--botcraft-auth`.

### Microsoft website sign-in (device code, no Azure app)

The optional "Sign in with Microsoft" button for **website accounts** uses the
same public device code flow as Botcraft. It needs no Azure app registration,
no client id, no secret and no redirect URI. It is off by default;
`MICROSOFT_SIGNIN=true` shows the button.

1. `POST /api/auth/microsoft/start` with `{"mode":"login"}` or
   `{"mode":"link"}` asks Microsoft for a device code and returns `flow_id`,
   `verification_uri` and `user_code`. The device code itself stays on the
   server.
2. The website shows the link and code. The user opens
   `https://www.microsoft.com/link` and enters the code.
3. The website polls `GET /api/auth/microsoft/{flow_id}`. The backend polls
   Microsoft at most once per code interval. Status is `pending`, then
   `complete` or `error`. On completion in `login` mode the response sets the
   session cookie; in `link` mode the Minecraft account is added to the signed-in
   user under the same account limit as any other link.
4. `DELETE /api/auth/microsoft/{flow_id}` cancels a pending sign-in.

New website users created this way have no email, get `DEFAULT_PRESET` and are
blocked if an admin disabled that Minecraft account's user. Login by email +
password is unchanged.

## API

All routes are under `/api`. Authentication is the `bs_session` cookie; there is
no bearer token for browsers. `POST`/`PATCH`/`DELETE` with an `Origin` header
must come from an allowed origin. API responses send `Cache-Control: no-store`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | status, BotServer, demo/registration/Microsoft/setup flags, presets |
| POST | `/auth/setup` | first admin only: `{email,password,display_name?,setup_token}` → session |
| POST | `/auth/register` | only when registration is enabled: `{email,password,display_name?}` → session |
| POST | `/auth/login` | `{email,password}` → session |
| POST | `/auth/logout` | revoke session |
| POST | `/auth/password` | `{current_password,new_password}` → rotate password + session |
| GET | `/auth/invites/{token}` | inspect an invite or reset link (`purpose`, email, expiry) |
| POST | `/auth/invites/{token}` | `{password}` → accept link, set password, session |
| POST | `/auth/microsoft/start` | `{mode:"login"\|"link"}` → `{flow_id, verification_uri, user_code}` |
| GET | `/auth/microsoft/{flow_id}` | poll a device sign-in (`pending`\|`complete`\|`error`) |
| DELETE | `/auth/microsoft/{flow_id}` | cancel a pending device sign-in |
| POST | `/auth/demo` | demo only: `{username,preset?,is_admin?}` local sign-in |
| GET | `/me` | user, plan/limits, usage (accounts, bots, smart_bots), accounts |
| GET | `/accounts` | linked accounts |
| POST | `/accounts/botcraft/start` | begin Botcraft device sign-in |
| GET | `/accounts/botcraft/{login_id}` | poll code/status/account |
| DELETE | `/accounts/botcraft/{login_id}` | cancel a pending sign-in |
| POST | `/accounts/demo` | demo only: simulated account |
| DELETE | `/accounts/{id}` | unlink (refused while a bot uses it) |
| GET | `/bots` | running bots with live state |
| POST | `/bots` | `{account_id,host,port,kind?,low_health_disconnect?}`; kind `CONNECTION` (default), `SMART` or legacy `AFK`/`ACTIVE` alias (quota checked) |
| GET | `/bots/{id}` | one bot (includes `mc_version` and `capabilities`) |
| DELETE | `/bots/{id}` | stop a bot |
| POST | `/bots/{id}/commands` | follow/unfollow/goto/say/cancel (needs a Smart slot and a SMART bot) |
| GET | `/events` | SSE: `snapshot`, then bot/chat/account events |
| GET | `/admin/overview` | admin: stats, users, bots, presets, recent audit |
| POST | `/admin/users` | admin: create invited user → `{url,expires_at,purpose,user}` |
| PATCH | `/admin/users/{id}` | admin: `{quota_preset?,max_accounts?,max_bots?,max_smart_bots?,is_admin?}` |
| POST | `/admin/users/{id}/disable` | admin: disable, revoke access, stop bots |
| POST | `/admin/users/{id}/enable` | admin: re-enable user |
| POST | `/admin/users/{id}/reset-password` | admin: one-time reset link |
| POST | `/admin/users/{id}/invite` | admin: new one-time invite link |
| POST | `/admin/users/{id}/revoke-sessions` | admin: sign out all sessions |

Example (local test config, fresh database):

```bash
curl -c cookies.txt -H "Content-Type: application/json" -H "Origin: http://127.0.0.1:8000" \
  -d '{"email":"admin@example.com","password":"correct horse battery staple","setup_token":"test-setup-token"}' \
  http://127.0.0.1:8000/api/auth/setup
curl -b cookies.txt -H "Content-Type: application/json" -H "Origin: http://127.0.0.1:8000" \
  -d '{"email":"player@example.com","quota_preset":"standard"}' \
  http://127.0.0.1:8000/api/admin/users
```

## Security model

- **Passwords**: scrypt (N=2^14, r=8, p=1) with a per-user salt, stored as a
  self-describing `scrypt$...` hash. Login verification is constant-time and
  malformed hashes fail closed. Unknown emails still run a dummy hash to reduce
  timing enumeration.
- **Sessions**: 256-bit random token in an HttpOnly `SameSite=Lax` cookie; only
  its SHA-256 is stored, so a database dump cannot be replayed. Sessions of
  disabled users, password changes, password resets and "sign out sessions"
  are revoked in the database.
- **Invite and reset links**: 256-bit random tokens stored only as SHA-256
  hashes in `user_tokens`; one use, expiry from `INVITE_TTL_HOURS`, replaced
  when a new link is created, deleted on use/disable. Rate limited.
- **Password change**: needs an active session, the correct current password
  (constant-time scrypt check) and an allowed Origin. The new password must be
  different and meet `PASSWORD_MIN_LENGTH`. The old hash is replaced with a new
  random salt in one transaction; every session of the user is deleted in the
  same transaction and the response sets a fresh cookie. Attempts are rate
  limited per user and per IP (`PASSWORD_CHANGE_RATE_LIMIT`, default 10 per
  10 minutes).
- **Admin bootstrap**: `ADMIN_SETUP_TOKEN` (required in production) creates the
  first admin once; optional `ADMIN_EMAILS` is only an allowlist for that
  step. No automatic promotion on login or registration.
- **Transport**: `ws://` is only accepted on loopback; anything else requires
  `wss://` with a verified certificate (optionally mutual TLS). The manager
  token travels in `X-Auth-Token`, not the URL.
- **CSRF**: writes are checked against an Origin allowlist; device sign-in
  flows live server-side and their ids are unguessable.
- **Tokens at rest**: AES-256-GCM with `TOKEN_ENCRYPTION_KEY`, bound to the
  account id. Botcraft-managed accounts store no refresh token here at all.
- **No secrets in responses or audit**: the API never returns refresh or
  Minecraft tokens, and the audit log stores no passwords or link tokens.
- **Rate limits** on registration, login, setup, invite acceptance, password
  changes, Microsoft starts and Botcraft starts.
- HTTP security headers, HSTS when `PUBLIC_URL` is HTTPS, CORS restricted to
  `FRONTEND_URL` / `ALLOWED_ORIGINS`, `Cache-Control: no-store` on `/api/*`.

## TLS / mutual TLS to BotServer

Generate a private CA, server certificate and client certificate with any PKI:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout ca.key -out ca.pem \
  -subj "/CN=BotServer CA"
# server cert with SAN=IP:127.0.0.1,DNS:localhost, signed by ca.pem
# client cert signed by the same CA
```

Run BotServer:

```bash
BotServer.exe --port 8765 --token <token> --botcraft-auth \
  --tls-cert certs/server.pem --tls-key certs/server.key \
  --tls-client-ca certs/ca.pem          # omit for server-auth-only TLS
```

Point the backend at it:

```dotenv
BOTSERVER_URL=wss://127.0.0.1:8765
BOTSERVER_CA_FILE=certs/ca.pem
BOTSERVER_CLIENT_CERT_FILE=certs/client.pem
BOTSERVER_CLIENT_KEY_FILE=certs/client.key
```

Without `--tls-client-ca`, leave the client cert variables empty. The backend
refuses `ws://` to non-loopback hosts unless
`BOTSERVER_ALLOW_INSECURE_REMOTE=true` is set.

## Public HTTPS

Either terminate TLS in uvicorn:

```bash
python -m backend --tls-cert certs/fullchain.pem --tls-key certs/privkey.pem
```

or run behind a reverse proxy and keep `HOST=127.0.0.1`. In both cases set
`PUBLIC_URL=https://...` and `COOKIE_SECURE=true`.

## Self-hosting

For a production install on your own server (Docker Compose with BotServer and
the website, HTTPS reverse proxy example, volumes, backups and a bare-metal
fallback), see [`../deploy/README.md`](../deploy/README.md) and
[`../deploy/.env.example`](../deploy/.env.example). In production
(`APP_ENV=production`) the config requires a public `PUBLIC_URL` and
`ADMIN_SETUP_TOKEN`. `FORWARDED_ALLOW_IPS` tells uvicorn which proxy addresses
may send `X-Forwarded-*` headers.

## Tests

```bash
cd WebBackend
python -m pytest tests -q
```

For the Windows walkthrough (pytest, demo, smoke test, standalone BotServer,
live mode) see [`TESTING.md`](TESTING.md) and [`test.env`](test.env).

Tests use temporary SQLite files, a fake Microsoft client, a fake BotServer and
the demo BotServer, so they run offline. They cover first-admin setup, invites,
resets, disabling, session revocation, the last-admin guard, audit log
redaction, preset and custom quota enforcement, restore limits, bot kinds and
legacy aliases, capability/version reporting, cancel and schema migration.

## Schema upgrade

The database is at schema version 5. Opening an older file upgrades it in
place. Version 4 files get `bots.mc_version` and have `AFK`/`ACTIVE` bot kinds
rewritten to `CONNECTION`/`SMART`. Version 1–3 files also get the earlier
account and quota schema: `users.status`, `users.quota_preset`,
`users.max_accounts`, `users.max_bots`, `users.max_smart_bots`, the
`user_tokens` table and the `audit_log` table. Old fixed tiers map to presets:
tier 2 users and admins become Full (20/10/10), other users become Starter
(3/3/0). The legacy `tier` column stays in upgraded files but is no longer
read. Existing sessions stay valid for active users. Version 1 files still get
the older email/password columns, `accounts.auth_profile`,
`bots.low_health_disconnect` and `auth_flows`. Version 2 files drop the old
Azure OAuth state table (`oauth_states`) and add the `ms_flows` device-code
table.

## Limits / next steps

- One backend process only: rate limiting and per-account locks are in memory.
  A second instance needs a shared store and a single BotServer client.
- SQLite is deliberate for the first version; the queries are plain SQL and move
  to Postgres by replacing `backend/db.py`.
- BotServer treats every manager as equal; the backend is the only intended
  client, so keep its port private.
- Commands are fire-and-forget (BotServer returns "queued", not "arrived").
  `cancel` stops the current `goto`/`follow` within about one game tick and
  drops waiting commands.
- There is no email server: admins deliver invite and reset links themselves.
  Two-factor login is not implemented.

## License

AFKeeper is licensed under the GNU GPL, version 3 only (`GPL-3.0-only`). See
[`../LICENSE`](../LICENSE) and [`../NOTICE`](../NOTICE) for the full text and
third-party notices. Botcraft is an upstream library fetched by
`../scripts/fetch-botcraft.sh`.
