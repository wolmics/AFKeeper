# WebBackend

The public website and API for AFKeeper. It owns website accounts,
Minecraft account links, quota limits and the admin view, and is the only client
that talks to BotServer.

```
browser ──HTTPS──> WebBackend ──wss:// + token (+ mTLS)──> BotServer ──> Minecraft
                        │
                        ├── SQLite: users, sessions, encrypted tokens, accounts, bots, audit
                        └── Microsoft sign-in: one auth service (browser PKCE)
```

## What it does

- **Invite-only accounts** (default). The first admin is created once with
  `ADMIN_SETUP_TOKEN`. Admins create users, copy one-time invite links, set
  their limits, disable/enable users, send password reset links and
  sign out sessions. An admin can also open public registration and set the
  limits new users get; it never grants admin.
- **One-time links**. Invite and password-reset tokens are random, stored only
  as SHA-256 hashes, work once and expire after `INVITE_TTL_HOURS` (default 24).
  No email server is needed; the admin sends the link directly.
- **Last-admin protection and audit log**. Admins cannot disable, reset or
  demote themselves, at least one active admin always remains, and every admin
  change is written to an audit log without passwords or tokens.
- **Change password** in Settings: verifies the current password, stores a new
  scrypt hash, signs out all other sessions and keeps this browser signed in.
- **User names, no emails**: a website login is a user name and a password. A
  name can be used once; upper and lower case count as the same.
- **Per-user limits** enforced on the server: linked accounts, running instances
  and Smart instances (`max_smart_bots <= max_bots`). The admin enters all three
  when creating a user. Bot kinds are `CONNECTION` (light client) and `SMART`
  (full client); the old names `AFK` and `ACTIVE` are accepted as input aliases
  and stored in canonical form.
- **Private Minecraft accounts**: only the user who linked an account can see or
  use it, its instances and its chat. Admins get counts.
- **Several instances per account**: an account can be on several servers at
  once, up to the user's limit, but only once per server.
- **Account linking with Microsoft**: Microsoft sign-in links a Minecraft account
  to the signed-in user. It is not a website login. An approved app ID uses
  browser Authorization Code + PKCE (S256). Refresh and Minecraft tokens are
  encrypted in SQLite; BotServer receives only short-lived Minecraft tokens
  and keeps no Botcraft cache. A private legacy device-code fallback for
  Botcraft's public app stays behind an explicit warning flag.
- **Admin panel**: create users with one-time link box and copy button, edit
  limits/admin role, disable/enable, reset password, new invite,
  sign out sessions, registration settings, stats and audit log.
- **Bot lifecycle**: start, stop, live status, low-health disconnect, chat
  events over SSE. Bots report their Minecraft version and capabilities.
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

To run the real stack, build at least one worker first
(`scripts/build-worker.sh`, output in `../workers/<version>/`), then:

```bat
run-test.bat live
```

The first run creates the git-ignored `live.env` from `live.env.example` with
its own random encryption key. Set `MS_CLIENT_ID` in it to your approved
Microsoft app and start again. Live mode uses its own database
(`data/live.db`) and starts one BotServer per Minecraft version on demand.

1. Open `http://127.0.0.1:8000/`.
2. In a second window run `run-test.bat admin` and open the link it prints.
   Choose the user name and password of the first admin.
3. Click **Add account**, sign in with Microsoft, enter your server and start.

In demo mode you can also use the demo sign-in at the bottom of the login card,
choose limits and tick **Admin** to open the admin panel without setup.
Delete `data/test.db` to start over.

## Account setup (invite-only)

- **First admin**: while no active admin exists, `GET /api/health` reports
  `setup_required: true` (if `ADMIN_SETUP_TOKEN` is set) and the website shows the setup card.
  `POST /api/auth/setup` needs `ADMIN_SETUP_TOKEN` and creates the first admin
  with 20 accounts, 10 instances and 10 Smart instances. The setup works once. `APP_ENV=production` refuses to
  start without `ADMIN_SETUP_TOKEN`.
- **Admin link**: `python -m backend --env-file <file> --admin-link [user]`
  prints a one-time link for whoever runs the server. It makes that user an
  admin with a login of their own and keeps their Minecraft accounts. Use it for
  the first admin, a lost admin password, or users from before website logins.
  On an empty database it creates the admin.
- **Create a user**: `POST /api/admin/users` creates a user with status
  `invited` and returns a link `FRONTEND_URL/?invite=<token>` (shown once in
  the Admin tab with a copy button). Creating a new invite replaces the old
  link; old links become invalid.
- **Accept an invite**: `GET /api/auth/invites/{token}` shows the purpose and
  the user name. `POST /api/auth/invites/{token}` with `{password}` sets the
  password, marks the user `active`, deletes every token and session of the user
  and signs them in. Only a user who has no name yet (from `--admin-link`) also
  sends `username`.
- **Disable / enable**: disabling revokes sessions and links, stops the user's
  running bots, and blocks login and Microsoft sign-in. Enabling returns the
  user to `active`; a user without a password needs a new invite link to sign
  in.
- **Password reset**: admins create a one-time link `FRONTEND_URL/?reset=<token>`
  for an active user. Accepting it sets the new password and signs out every
  existing session. An admin could open such a link themselves, so using an
  invite or reset link also stops the user's instances and removes their linked
  Minecraft accounts; they link them again through Microsoft. Password reset never shows or creates a password for the
  admin.
- **Sessions**: admins can sign out all sessions of a user. Admins cannot
  disable, reset or demote themselves, and the server always keeps at least
  one active admin.
- **Audit log**: `user.create`, `user.update`, `user.disable`, `user.enable`,
  `user.invite`, `user.reset_password`, `user.revoke_sessions`, `admin.setup`,
  `auth.invite_accepted` and `auth.password_reset`, with actor, target, time
  and non-secret details.

## Limits

Each user row stores `max_accounts`, `max_bots` and `max_smart_bots`. An admin
enters them when creating a user and can change them later with
`PATCH /api/admin/users/{id}`. There are no presets or plans. The instance limits
(`max_bots`, `max_smart_bots`) count all running instances of a user over all
their accounts; `BotService._check_start_quota` is the one place that decides
this. `max_smart_bots` can never be higher than `max_bots`.

Limits are checked in one place, `BotService`, for account linking, starting a
bot, Smart commands and automatic restore. Lowering a limit never stops running
bots; it blocks new starts, new commands when no Smart slot remains, and
auto-restore beyond the current limits. `can_send_commands` is true only when
`max_smart_bots > 0`. Smart bots use the `SMART` kind; quota queries count
rows with `kind = 'SMART'`.

Public registration is off by default. **Admin → Registration** opens it and sets
the limits new users get. Until an admin saves that form, `REGISTRATION_ENABLED`
decides and the limits are 3 accounts, 3 instances and 0 Smart. Registration never grants admin.

## Microsoft sign-in and account linking

`backend/auth_service.py` links Minecraft accounts to the signed-in website user.
It never signs anyone in to the website. `backend/microsoft.py` only talks to
Microsoft, Xbox Live and Minecraft; `backend/accounts.py` stores tokens.

### Approved app: browser Authorization Code + PKCE

Set `MS_CLIENT_ID` to an app ID approved for your deployment (plus
`MS_CLIENT_SECRET` only for a confidential client, `MS_TENANT` if needed, and
`MS_REDIRECT_URI` when it differs from
`PUBLIC_URL/api/auth/microsoft/callback`).

For a local test, register `http://localhost:8000/api/auth/microsoft/callback`
under "Mobile and desktop applications" and set `MS_REDIRECT_URI` to exactly
that. Microsoft does not match `127.0.0.1` to it. When `PUBLIC_URL` is another
loopback name, the backend forwards the callback there, so the cookies match.

1. `POST /api/auth/microsoft/start` (signed in) creates a one-time flow and returns `flow_id`,
   `auth_mode:"pkce"` and `authorization_url`. The backend stores only the
   SHA-256 hash of the OAuth state and of the browser binder value; the PKCE
   verifier is encrypted (AES-256-GCM, bound to the flow id). It also sets an
   HttpOnly `SameSite=Lax` `ms_oauth` binder cookie on
   `/api/auth/microsoft`. This cookie ties the flow to the browser that started
   it.
2. The browser goes to Microsoft. Microsoft redirects to
   `GET /api/auth/microsoft/callback?code=...&state=...`. The callback checks
   the state hash, the binder cookie and that the user who started the flow is
   still signed in, consumes the flow atomically (one
   UPDATE from `pending` to `processing`), decrypts the verifier and exchanges
   the code.
3. The callback records the account on the signed-in user and redirects to
   `FRONTEND_URL/?ms_flow=<flow_id>`. The website clears the query,
   polls `GET /api/auth/microsoft/{flow_id}` (read-only for PKCE) and shows the
   result. A state, code or cookie replay does nothing.
4. `DELETE /api/auth/microsoft/{flow_id}` cancels a pending sign-in. Pending
   flows expire after `MS_FLOW_TTL_S` (default 600 seconds). Errors and
   completions clear the encrypted flow secret.

### Private legacy fallback: Botcraft public app + device code

Botcraft's public app ID is not approved for your deployment. It is accepted
only with the explicit `MS_ALLOW_BOTCRAFT_CLIENT_ID=true` warning flag, which
is meant for private self-hosting; startup logs a warning. Setting
`MS_CLIENT_ID` to Botcraft's ID without the flag is a config error. This mode
needs no redirect URI but is not phishing-resistant.

1. `POST /api/auth/microsoft/start` returns `flow_id`, `auth_mode:"device"`,
   `verification_uri` and `user_code`. The device code is encrypted at rest.
2. The website shows the link and code. The user opens
   `https://www.microsoft.com/link` and enters the code.
3. `GET /api/auth/microsoft/{flow_id}` polls Microsoft at most once per code
   interval, consumes the flow atomically, and stores the account. The poll and cancel
   require the same `ms_oauth` binder cookie set at start, so another browser
   cannot finish it from the flow id alone. The exchange uses the
   redirect URI stored on the flow. Pending flows can be cancelled; a flow
   already processing or finished is kept.

### Accounts and tokens

- Accounts store the encrypted MSA refresh token and short-lived Minecraft
  token in SQLite (`token_source="pkce"` for an approved app, `"v1"` for the
  legacy client, `"demo"` for simulated accounts). Refreshes use the client
  that issued the token; concurrent refreshes for one account share one
  request through a per-account lock. SQLite updates are single transactions.
- Old accounts linked through BotServer's Botcraft cache (`token_source`
  `"botcraft"`) are flagged `reauth_required` by the schema migration and must
  be linked again. BotServer no longer reads or writes
  `botcraft_cached_credentials.json`; it receives only short-lived Minecraft
  tokens in `bot.start`.
- Linking is refused when the user is disabled or already at `max_accounts`;
  an existing Minecraft account already linked to the same user is re-linked
  and gets the new token source.

## API

All routes are under `/api`. Authentication is the `bs_session` cookie; there is
no bearer token for browsers. `POST`/`PATCH`/`DELETE` with an `Origin` header
must come from an allowed origin. API responses send `Cache-Control: no-store`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | status, BotServer, demo/registration/Microsoft/setup flags (`microsoft_auth`, `microsoft_auth_mode`, `microsoft_legacy`) |
| POST | `/auth/setup` | first admin only: `{username,password,setup_token}` → session |
| POST | `/auth/register` | only when registration is enabled: `{username,password}` → session |
| POST | `/auth/login` | `{username,password}` → session |
| POST | `/auth/logout` | revoke session |
| POST | `/auth/password` | `{current_password,new_password}` → rotate password + session |
| GET | `/auth/invites/{token}` | inspect an invite or reset link (`purpose`, user name, expiry) |
| POST | `/auth/invites/{token}` | `{password,username?}` → accept link, set the login, session |
| POST | `/auth/microsoft/start` | signed in: link a Minecraft account → `{flow_id, auth_mode, authorization_url, ...}`; PKCE also sets the `ms_oauth` binder cookie |
| GET | `/auth/microsoft/callback` | Microsoft redirect target for PKCE: validates state + binder, consumes the flow, links the account and redirects to `/?ms_flow=` or `/?ms_auth_error=invalid` |
| GET | `/auth/microsoft/{flow_id}` | poll flow status (`pending`\|`complete`\|`error`); legacy device flow may complete here |
| DELETE | `/auth/microsoft/{flow_id}` | cancel a pending sign-in |
| POST | `/auth/demo` | demo only: `{username,max_accounts?,max_bots?,max_smart_bots?,is_admin?}` local sign-in |
| GET | `/me` | user, limits (`plan`), usage (accounts, bots, smart_bots), accounts with the settings of their newest bot (`last_run`) |
| GET | `/accounts` | linked accounts |
| POST | `/accounts/demo` | demo only: simulated account |
| DELETE | `/accounts/{id}` | unlink (refused while a bot uses it) |
| GET | `/accounts/{id}/chat` | last 300 chat lines of this account, kept in memory only |
| GET | `/bots` | running bots with live state |
| POST | `/bots` | `{account_id,host,port,kind?,low_health_disconnect?,mc_version?}`; kind `CONNECTION` (default), `SMART` or legacy `AFK`/`ACTIVE` alias (quota checked) |
| GET | `/bots/{id}` | one bot (includes `mc_version` and `capabilities`) |
| DELETE | `/bots/{id}` | stop a bot |
| POST | `/bots/{id}/commands` | follow/unfollow/goto/say/cancel (needs a Smart slot and a SMART bot) |
| GET | `/events` | SSE: `snapshot`, then bot/chat/account events |
| GET | `/admin/overview` | admin: stats (counts only), users, registration, recent audit |
| POST | `/admin/registration` | admin: `{enabled,max_accounts,max_bots,max_smart_bots}` for people who register themselves |
| POST | `/admin/users` | admin: `{username,max_accounts,max_bots,max_smart_bots,is_admin?}` creates an invited user → `{url,expires_at,purpose,user}` |
| PATCH | `/admin/users/{id}` | admin: `{max_accounts?,max_bots?,max_smart_bots?,is_admin?}` |
| POST | `/admin/users/{id}/disable` | admin: disable, revoke access, stop bots |
| POST | `/admin/users/{id}/enable` | admin: re-enable user |
| POST | `/admin/users/{id}/reset-password` | admin: one-time reset link |
| POST | `/admin/users/{id}/invite` | admin: new one-time invite link |
| POST | `/admin/users/{id}/revoke-sessions` | admin: sign out all sessions |

Example (local test config, fresh database):

```bash
curl -c cookies.txt -H "Content-Type: application/json" -H "Origin: http://127.0.0.1:8000" \
  -d '{"username":"admin","password":"correct horse battery staple","setup_token":"test-setup-token"}' \
  http://127.0.0.1:8000/api/auth/setup
curl -b cookies.txt -H "Content-Type: application/json" -H "Origin: http://127.0.0.1:8000" \
  -d '{"username":"player","max_accounts":3,"max_bots":3,"max_smart_bots":0}' \
  http://127.0.0.1:8000/api/admin/users
```

## Security model

- **Ownership**: accounts, instances and chat are always looked up together with
  the signed-in user; anyone else, admins included, gets 404. The limit of this
  is the machine itself: whoever can read `TOKEN_ENCRYPTION_KEY` and the database
  can decrypt the stored tokens.
- **Passwords**: scrypt (N=2^14, r=8, p=1) with a per-user salt, stored as a
  self-describing `scrypt$...` hash. Login verification is constant-time and
  malformed hashes fail closed. Unknown user names still run a dummy hash to reduce
  timing enumeration. A password must not equal the user name.
- **Failed logins**: user names are easier to guess than emails, so failures are
  limited: `LOGIN_FAILURE_LIMIT` (default 10) per user name and address and five
  times that per user name over all addresses, each in 10 minutes, on top of
  the limit on sign-in attempts per address. A correct login clears the count
  for that address. The register form tells whether a name is taken.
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
  first admin once. No automatic promotion on login or registration.
- **Transport**: `ws://` is only accepted on loopback; anything else requires
  `wss://` with a verified certificate (optionally mutual TLS). The manager
  token travels in `X-Auth-Token`, not the URL.
- **CSRF**: writes are checked against an Origin allowlist. Sign-in flows live
  server-side and their ids are unguessable. Every flow is bound to the
  starting browser with an HttpOnly `SameSite=Lax` `ms_oauth` binder cookie:
  the PKCE callback, legacy device-code poll and cancel require it. OAuth
  state is matched by SHA-256 hash.
- **Tokens and sign-in secrets at rest**: AES-256-GCM with
  `TOKEN_ENCRYPTION_KEY`, bound to the account id for tokens and to the flow
  id for PKCE verifiers or legacy device codes. Passwords scrypt; session,
  invite, reset and OAuth state/binder values stored only as SHA-256 hashes.
  Flow secrets are cleared on completion or error.
- **No secrets in responses or audit**: the API never returns refresh or
  Minecraft tokens, and the audit log stores no passwords or link tokens.
  OAuth codes, verifiers and device codes are never logged.
- **Rate limits** on registration, login, setup, invite acceptance, password
  changes and Microsoft starts; legacy device polls are throttled to the code
  interval.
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
BotServer.exe --port 8765 --token <token> \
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

## Version workers

A BotServer speaks one Minecraft version. With `WORKER_MODE` set, the backend
runs a pool of them (`backend/workers.py`) instead of connecting to the one at
`BOTSERVER_URL`:

- `POST /api/bots` takes an optional `mc_version`; without it the bot uses
  `DEFAULT_MC_VERSION`, or the newest installed version. `/api/health` lists the
  choices in `bot_server.mc_versions` and the label of every version in
  `bot_server.version_support` (`tested`, `untested` or `unsupported`, see
  `backend/versions.py`). The website's version picker uses both.
- The first bot for a version starts its worker. A worker without bots stops
  after `WORKER_IDLE_S`. `WORKER_MAX` limits how many run at once.
- A crash affects only the bots on that worker. With `AUTO_RESTORE_BOTS=true`
  they are restarted on the same version; after three crashes in ten minutes
  they stay stopped. Without it they are marked stopped.
- `WORKER_ISOLATE_SMART=true` gives each Smart bot its own worker.
- Each worker gets its own manager token, derived from `BOTSERVER_TOKEN`, and a
  short-lived Minecraft token per bot start. Refresh tokens stay here.
- The admin overview lists the workers in `bot_server.workers`.

`WORKER_MODE=process` runs local programs on loopback. Set `WORKER_DIR` to the
`workers` folder that `scripts/build-worker.sh` creates. Each version has a
folder with a BotServer built for it and its assets:

```text
workers/26.2/bin/BotServer(.exe)      plus botcraft and protocolCraft libraries
workers/26.2/Assets/26.2/...          from the Botcraft build
```

These workers stop when the backend stops. `WORKER_MODE=agent` runs containers
through `backend/worker_agent.py`; see [`../deploy/README.md`](../deploy/README.md).

To test the pool against real workers, set `WORKER_TEST_DIR` to such a folder
and run `python -m pytest tests/test_workers.py -k real`.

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

Tests use temporary SQLite files, a fake Microsoft client (with PKCE verifier
checking), a fake BotServer and the demo BotServer, so they run offline. They
cover first-admin setup, invites, resets, disabling, session revocation, the
last-admin guard, audit log redaction, user names, failed logins, quota enforcement,
restore limits, bot kinds and legacy aliases, capability/version reporting,
cancel, schema migration, PKCE state/binder/replay/expiry security, legacy
device fallback, token refresh sources, concurrent refresh locking and
Microsoft HTTP request shapes.

## Schema upgrade

The database is at schema version 7. Opening an older file upgrades it in
place. Version 6 files replace `users.email` with `users.username`: the display
name becomes the user name, or the part before the `@` if another user already
has that name. Passwords, limits and linked accounts stay, and emails are
removed from the audit log too. An old `quota_preset` column stays
but is no longer read. Version 5 files get PKCE columns on `ms_flows` (`auth_mode`, hashed
`state_hash` and `binder_hash`, encrypted `flow_secret`, `redirect_uri`), a
unique partial index on `state_hash`, and lose the old `auth_flows` table and
plaintext device-code rows. Accounts with `token_source="botcraft"` are marked
`reauth_required` with a re-link reason. Version 4 files get `bots.mc_version`
and have `AFK`/`ACTIVE` bot kinds rewritten to `CONNECTION`/`SMART`. Version
1–3 files also get the earlier account and quota schema: `users.status`,
`users.max_accounts`, `users.max_bots`,
`users.max_smart_bots`, the `user_tokens` table and the `audit_log` table. Old
fixed tiers map to limits: tier 2 users and admins get 20/10/10, other users
3/3/0. The legacy `tier` column stays in upgraded
files but is no longer read. Existing sessions stay valid for active users.
Version 1 files still get the older email/password columns,
`accounts.auth_profile` and `bots.low_health_disconnect`. Version 2 files drop
the old Azure OAuth state table (`oauth_states`) and add the `ms_flows` table.

## Limits / next steps

- One backend process only: rate limiting and per-account locks are in memory.
  A second instance needs a shared store and a single BotServer client.
- BotServer holds no refresh tokens and no Botcraft cache. WebBackend is the
  only token store; workers receive a short-lived token per bot start.
- SQLite is deliberate for the first version; the queries are plain SQL and move
  to Postgres by replacing `backend/db.py`.
- BotServer treats every manager as equal; the backend is the only intended
  client, so keep its port private.
- Commands are fire-and-forget (BotServer returns "queued", not "arrived").
  `cancel` stops the current `goto`/`follow` within about one game tick and
  drops waiting commands.
- No email addresses are stored, so a forgotten password needs an
  admin, who creates a reset link and sends it. A lost admin password needs
  `--admin-link` on the server.
  Two-factor login is not implemented.

## License

AFKeeper is licensed under the GNU GPL, version 3 only (`GPL-3.0-only`). See
[`../LICENSE`](../LICENSE) and [`../NOTICE`](../NOTICE) for the full text and
third-party notices. Botcraft is an upstream library fetched by
`../scripts/fetch-botcraft.sh`.
