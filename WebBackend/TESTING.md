# Testing the stack locally

| Piece | Config | Needs |
|---|---|---|
| `BotServer` (C++) | flags below, started by `run-test.bat live` | built exe, Minecraft account |
| `WebBackend` (website) | [`test.env`](test.env) | Python packages |
| Website | served by the backend at `/` | nothing else |

All local test files are throwaway: `test.env` uses a public fixed encryption
key and `data/test.db`, and demo mode is refused on non-loopback hosts.

The commands below are Windows `cmd`; `run-test.bat` also works when
double-clicked, because it switches to its own folder first.

## 0. One-time setup

```bat
cd WebBackend
python -m pip install -r requirements-dev.txt
```

`requirements-dev.txt` installs the pinned runtime lock plus pytest. Demo mode
needs no BotServer, Minecraft account or Microsoft app. Live mode needs
`BotServer` built (`..\BotServer\build\bin\Release\BotServer.exe`).
Microsoft sign-in and account linking run in WebBackend. `test.env` uses the
private legacy fallback (Botcraft's public app ID + device code) behind
`MS_ALLOW_BOTCRAFT_CLIENT_ID=true`. For an approved app, set `MS_CLIENT_ID`
(and `MS_REDIRECT_URI` if needed) and remove the legacy flag; browser PKCE is
used. Pytest runs offline with a fake Microsoft client.

## 1. Automated tests (offline, ~20 s)

```bat
cd WebBackend
python -m pytest tests -q        rem expect: all passed
node --check web\app.js          rem optional: website syntax
```

The tests use temp SQLite files, fake Microsoft/BotServer clients and the demo
BotServer, so no network is touched.

## 2. Demo stack (no Minecraft account)

```bat
cd WebBackend
run-test.bat
rem page:     http://127.0.0.1:8000/
rem api docs: http://127.0.0.1:8000/api/docs
```

Leave it running and open the **exact** URL `http://127.0.0.1:8000/`
(`localhost` is a different origin and writes get rejected).

`test.env` uses an easy local setup token: `ADMIN_SETUP_TOKEN=test-setup-token`
and `ADMIN_EMAILS=admin@example.com`. Delete `data\test.db` before starting if
you want a clean first run. Checklist:

1. The toolbar says `BotServer: demo (simulated)`.
2. **First admin:** on a fresh database the page shows **Create the first
   admin**. Enter `admin@example.com`, a 10+ character password and
   `test-setup-token`. You are signed in as admin with the Full preset
   (20 accounts, 10 bots, 10 Smart) and the **Admin** tab appears.
3. **Admin → Create user:** create `player@example.com` with the Starter preset
   and empty limits. Copy the one-time invite link from the green box (or use
   the Copy link button). Open it in a private window: the page shows the
   **One-time link** card, asks for a password, and signs the user in. The user
   sees `Starter`, `0/3` accounts, `0/3` bots and `0/0` Smart.
4. As the Starter user, create a simulated account in **Accounts → Simulated
   account name → Create simulated account** (no Microsoft sign-in is involved
   in demo mode). Start a Connection client with “disconnect at health” 6 and
   confirm the card shows `≤ 6 hp`. The client type list offers only Connection
   and the note says the plan does not include Smart bots.
5. In the private window, try to start a Smart bot from a plan that has none:
   it is not offered. As the admin, edit the user in **Admin → Users**: change
   the preset to Standard and press **Save**. The limits become 10 / 6 / 2.
6. Back in the user window (wait for the 4 s refresh or use Refresh), create
   more simulated accounts and start Smart bots. Two start; with two
   running, the Smart option shows “Smart limit reached (2)” and the server
   rejects a third with 409. Send `say "hello"` to a Smart bot: the Chat panel
   shows the message. Send `cancel` (or press **Cancel action** on the bot
   card): waiting commands are dropped and `following` clears. A Connection bot
   rejects commands.
7. **Custom limits and errors:** as admin, set Max bots to 4 and Max Smart to 5
   and press Save: the server answers `max_smart_bots cannot be higher than
   max_bots`. Set them to 4 / 3 and Save: the user keeps the Standard preset
   name with custom limits. Lower the preset to Starter while the user still
   runs Smart bots: the running bots stay up, but the user can no longer send
   commands or start a new Smart bot.
8. **Invite, reset, disable, sessions:** as admin, press **New invite** on an
   invited user: the old link stops working. Press **Reset password** on an
   active user: open the link in a private window, set a new password; the old
   password fails and old sessions are signed out. Press **Disable** on a user
   with a running bot: the bot stops, the user's session ends and login says
   the account is disabled. Press **Enable**: login works again. Press **Sign
   out sessions**: the user's saved session stops working.
9. Confirm your own row has no Reset password or New invite button, that you
   cannot disable yourself or remove your own admin checkbox, and that
   **Admin → Audit log** lists create/update/disable/enable/invite/reset
   entries without any password or link token text. Use **Settings → Change
   password** to change your own password.
   Also select another preset in a user row: the limit boxes fill with that
   preset's numbers (3 / 3 / 0, 10 / 6 / 2 or 20 / 10 / 10).
10. Confirm the admin tab does not reload on the 4 s timer: edit a limit field,
    wait 5 seconds, the edit is still there. **Refresh** reloads the data.
11. **Demo login:** log out and use the demo box at the bottom of the login
    card: pick a preset and tick **Demo admin** to open the admin panel, or
    pick Starter without admin to see the read-only chat notice and
    Connection-only plans. `test.env` also enables public sign-up (`REGISTRATION_ENABLED=true`)
    so the Create account tab is visible; new accounts get Starter and are
    never admin. With `REGISTRATION_ENABLED=false` the tab and hero button are
    hidden and the login card says accounts are invite-only.
12. **Settings → Change password** (password accounts only): try a wrong
    current password (error banner), then the right one with a new 10+ char
    password. Expect a success banner, cleared fields, and the browser still
    signed in. Log out: the old password must fail and the new one must work.
    Demo and Microsoft accounts show a notice instead of the form.

### Scripted API check

With the demo stack running, in a second terminal:

```bat
cd WebBackend
smoke-test.bat
```

It signs in a demo user with the Full preset, creates an account and a SMART
bot, sends `say`, `cancel` and stops the bot. Expect `say: 204`, `cancel: 204`
and `stop: 204`; errors come back as `{"error":"...","message":"..."}`. Pass another base URL as the
first argument if you changed the port: `smoke-test.bat http://127.0.0.1:9000`.

## 2b. BotServer TLS (wss://) locally

`run-test.bat live` uses plain loopback `ws://127.0.0.1:8765`, which is
allowed. To exercise the TLS path by hand, in Git Bash from the repo root:

```bash
sh deploy/gen-botserver-certs.sh certs
cd Botcraft/bin
../../BotServer/build/bin/Release/BotServer.exe --bind 127.0.0.1 --port 8765 \
  --token test-botserver-token \
  --tls-cert ../../certs/server.crt --tls-key ../../certs/server.key
```

The banner must say `wss://127.0.0.1:8765`. Then start the backend from
`WebBackend` (new terminal) with TLS settings:

```bash
BOTSERVER_URL=wss://localhost:8765 BOTSERVER_CA_FILE=../certs/ca.crt \
DEMO_MODE=false python -m backend --env-file test.env
```

`curl http://127.0.0.1:8000/api/health` must show `"connected": true`. If the
CA file is wrong or missing, the backend logs `bot server connection problem`
and retries; it never falls back to plaintext.

With Docker (on a machine that has it), `cd deploy && cp .env.example .env`,
fill in the secrets (including `ADMIN_SETUP_TOKEN`), `docker compose up -d
--build`, then `docker compose logs backend` should show `connected to bot
server wss://botserver:8765`.

## 3. BotServer on its own (offline bot or a Minecraft token)

BotServer has no Microsoft sign-in and keeps no Botcraft cache. It accepts
either `{"offline":"Name"}` or `{"token":"..."}` from its manager. Start it
with the same token `test.env` uses, from a directory with the assets:

```bat
cd Botcraft\bin
..\..\BotServer\build\bin\Release\BotServer.exe ^
  --bind 127.0.0.1 --port 8765 --token test-botserver-token
```

Then, in another terminal:

```bat
cd BotServer\tools
python bot_client.py --token test-botserver-token --once
python afk_login.py --manager-token test-botserver-token --seconds 120
```

`afk_login.py` is an optional standalone helper: it signs in with the legacy
Botcraft public app device-code flow from Python, then starts a CONNECTION bot
with `{"token":"..."}` (defaults: mc.example.com:25567). The first Smart bot
takes ~20 s to load assets; watch `event.status` reach `connected` with health
20. The website does not use this script.

To check that sign-in messages are gone, send
`{"id":"a1","type":"auth.start","login_id":"login_1","data":{"profile":"bs-test"}}`
over the WebSocket: protocol 4 rejects unknown types. A `profile` auth field is
also rejected; use `offline` or `token`.

## 4. Live stack (real Minecraft account, no Azure)

`run-test.bat live` starts BotServer (no sign-in flags), waits for its port and
then starts the backend with `DEMO_MODE=false`. `test.env` sets
`MS_ALLOW_BOTCRAFT_CLIENT_ID=true`, so the backend handles account linking
with the private legacy device-code flow. The optional website login button is
**off** by default (`MICROSOFT_SIGNIN=false`); set it to `true` if you want it.
For browser PKCE instead, remove `MS_ALLOW_BOTCRAFT_CLIENT_ID`, set
`MS_CLIENT_ID` (approved app) and `MS_REDIRECT_URI` to
`http://127.0.0.1:8000/api/auth/microsoft/callback`.

1. Open `http://127.0.0.1:8000/`. On a fresh database, use the first-time setup
   form with `admin@example.com` and `test-setup-token` (`ADMIN_SETUP_TOKEN`
   from `test.env`).
2. **Admin → Create user**: create a user, copy the invite link and open it in
   a private window. Set a password. The new user starts with the Starter
   preset (Connection only).
3. **Accounts → Link a Minecraft account**. With the legacy fallback in
   `test.env`, open `https://www.microsoft.com/link` and enter the code shown.
   With an approved app, Microsoft sign-in opens in the browser and returns to
   the site. The account must own Minecraft.
4. Wait for the account to appear as `Microsoft (legacy)` or
   `Microsoft sign-in` / `Linked`.
5. **Clients**: start a Connection client on `mc.example.com` port `25567`
   with low-health disconnect enabled.
6. As admin, raise the user to Standard or Full (or set custom limits) in
   **Admin → Users**, then reload the user window and start a Smart client and
   use `say` / `goto` / `follow` / `cancel`.
7. As admin, try **Reset password**, **Disable** (their bot stops) and
   **Enable**, and check the **Audit log**.

Stop with Ctrl+C. If cmd asks `Terminate batch job (Y/N)?`, answer `N` — then
the script also shuts its BotServer down. Answering `Y` leaves BotServer
running (close its window, or `taskkill /F /IM BotServer.exe`).

## Resetting / troubleshooting

- **Start over:** stop the backend, `del data\test.db` (from `WebBackend`),
  start again. Users, sessions, invite/reset links, accounts, bots and the
  audit log live there. The first-run setup card appears again.
- **Setup card missing or "already set up":** an active admin exists. Sign in
  with that admin, or delete `data\test.db` to start fresh. On a fresh
  database, first-admin setup only works while no active admin exists.
- **"Setup token is missing or incorrect":** use the exact `ADMIN_SETUP_TOKEN`
  from `test.env` (`test-setup-token`). If `ADMIN_EMAILS` is set, the setup
  email must be on it.
- **Invite or reset link invalid:** links work once and expire after
  `INVITE_TTL_HOURS` (24 by default). Create a new invite or reset link in the
  Admin tab. A new link invalidates the previous one.
- **Account link button disabled:** the user reached `max_accounts`, or
  Microsoft auth is not configured. Set `MS_CLIENT_ID` (approved app; browser
  PKCE) or `MS_ALLOW_BOTCRAFT_CLIENT_ID=true` (private legacy device-code
  fallback). `test.env` sets the legacy flag.
- **Smart bot option missing or disabled:** the plan has `max_smart_bots = 0`
  or all Smart slots are in use. Raise the preset or custom limit in the Admin
  tab, or stop a Smart bot.
- **Old tier environment variables:** `DEFAULT_TIER`, `MAX_ACCOUNTS_TIER1/2`
  and `MAX_BOTS_TIER1/2` are gone. Use `DEFAULT_PRESET` and per-user limits.
- **Port already in use:** `netstat -ano | findstr 127.0.0.1:8000`, then
  `taskkill /F /PID <pid>`; change `PORT` and `PUBLIC_URL` together.
- **`Origin is not allowed`:** open the exact `PUBLIC_URL` host and port.
- **`502 bot server unavailable` (live):** BotServer is down or the token in
  `test.env` differs from `--token`.
- **BotServer exits with an assets error:** it must run from `Botcraft\bin`;
  `run-test.bat live` handles that, a manual start must `cd` there first.
- **`404` on `/api/auth/demo`:** `DEMO_MODE` is not `true`; use email/password
  or an invite link.
- **Microsoft sign-in does not finish:** with browser PKCE, confirm
  `MS_REDIRECT_URI` matches the app registration and open the site from the
  same browser that started the sign-in. With the legacy device code, the
  backend polls Microsoft every ~6 s; leave the dialog open. Pending flows
  expire after `MS_FLOW_TTL_S` (600 s).
- **An old Minecraft account says Needs re-link:** accounts linked through the
  old BotServer/Botcraft cache can no longer be refreshed. Remove the account
  and link it again through Microsoft sign-in.
