# BotServer

A small local bot server built on [Botcraft](https://github.com/adepierre/Botcraft).
A manager connects over WebSocket, starts/stops bots and reads their events.

Two bot kinds:

- `AFK`: connects, stays online, respawns if it dies, reconnects on disconnect.
- `ACTIVE`: same, plus a command queue: `follow`, `unfollow`, `goto`, `say`.

The WebSocket thread only enqueues commands and drains an event queue. Each bot
owns a thread that is the only one touching its Botcraft client.

## Build

Requires the sibling `Botcraft/` clone, CMake and Visual Studio (or another
C++17 toolchain).

```bash
cmake -S BotServer -B BotServer/build -G "Visual Studio 17 2022" -DBOTCRAFT_GAME_VERSION=26.2
cmake --build BotServer/build --config Release --target BotServer
```

The executable ends up in `BotServer/build/bin/Release/` together with
`botcraft.dll` and `protocolCraft.dll`.

## Run

Botcraft loads assets from a **relative** `./Assets/<version>` path, so start
the server from a folder that has them (the Botcraft clone's `bin/` is fine):

```bash
cd Botcraft/bin
../../BotServer/build/bin/Release/BotServer.exe --port 8765 --token secret
```

`botcraft_cached_credentials.json` is also resolved against the working
directory, which is where Microsoft tokens are cached.

Options: `--bind` (default `127.0.0.1`), `--port` (default `8765`), `--token`
(optional; checked as `?token=` or the `X-Auth-Token` header),
`--reconnect-delay` (default 15 s), `--tls-cert` / `--tls-key` (serve wss://),
`--tls-client-ca` (require client certificates issued by that CA),
`--botcraft-auth` (allow `auth.start` device-code sign-ins over the manager
connection).

For a Docker start, `BotServer/docker-entrypoint.sh` always adds `--tls-cert`
and `--tls-key` from `/certs`. On first start it runs
`deploy/gen-botserver-certs.sh` to create a private CA (`ca.crt`) and a server
certificate for `botserver`, `localhost` and `127.0.0.1`. Use that script by
hand for a bare-metal `wss://` setup; the website backend trusts `ca.crt` via
`BOTSERVER_CA_FILE`.

`--botcraft-auth` is what the website uses to link Minecraft accounts. Botcraft
runs the Microsoft device flow on a worker thread, reports the URL and code to
the manager, and writes the token into `botcraft_cached_credentials.json` under
the requested profile key. The website never sees a refresh token and needs no
Python login script or Azure app registration.

## Protocol (version 2)

Server sends this right after the handshake:

```json
{"type":"sync","protocol_version":2,"features":["low-health-disconnect","botcraft-auth"],"bots":[{"bot_id":"b1","kind":"AFK","host":"mc.example.com","port":25565,"state":"connected","name":"Bot","health":20.0,"pos":[0.0,64.0,0.0],"following":false,"low_health_disconnect":6.0}]}
```

`features` tells the manager which optional messages are available.
`botcraft-auth` is present only with `--botcraft-auth`.

Manager to server:

```json
{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"AFK","host":"mc.example.com","port":25565,"auth":{"profile":"alt1"},"low_health_disconnect":6}}
{"id":"c2","type":"bot.command","bot_id":"b1","data":{"action":"follow","player":"Wolmics"}}
{"id":"c3","type":"bot.command","bot_id":"b1","data":{"action":"goto","x":10,"y":64,"z":-5}}
{"id":"c4","type":"bot.command","bot_id":"b1","data":{"action":"say","message":"hi"}}
{"id":"c5","type":"bot.stop","bot_id":"b1"}
{"id":"c6","type":"auth.start","login_id":"login_1","data":{"profile":"bs-my-profile"}}
{"id":"c7","type":"auth.cancel","login_id":"login_1"}
```

`low_health_disconnect` is optional: `0` (default) disables it, otherwise the
bot disconnects when health is at or below that value and does **not** reconnect
(state `stopped` with a reason). It applies to AFK and ACTIVE bots.

`auth` takes exactly one of:

- `{"offline":"BotName"}` for an offline-mode (`online-mode=false`) server
- `{"profile":"name"}` for a cached Microsoft account; `""` is Botcraft's
  default cache key. Unknown names start the device-code sign-in flow and print
  the URL/code on the server console.
- `{"token":"..."}` for an existing Minecraft access token

`auth.start` asks BotServer to perform that device flow for the manager instead
of the console. It returns `{"ok":true}` immediately and then emits:

```json
{"type":"event.auth","login_id":"login_1","data":{"status":"code","verification_uri":"https://www.microsoft.com/link","user_code":"ABCD1234","message":"To sign in, use a web browser...","expires_in":900}}
{"type":"event.auth","login_id":"login_1","data":{"status":"success","profile":"bs-my-profile","mc_name":"Player","mc_uuid":"0123456789abcdef0123456789abcdef"}}
{"type":"event.auth","login_id":"login_1","data":{"status":"error","error":"Microsoft sign-in failed"}}
```

`auth.cancel` marks the login cancelled; the worker exits at the next poll and
emits `{"status":"cancelled"}`. Starting a bot with the resulting `profile`
uses the cached Botcraft token and refreshes it as needed.

Optional `reconnect_delay` (seconds) per bot.

Replies:

```json
{"reply_to":"c1","ok":true}
{"reply_to":"c1","ok":false,"error":"..."}
```

Events (fire and forget):

```json
{"type":"event.status","bot_id":"b1","data":{"state":"connected","name":"Bot","health":20.0,"pos":[0.0,64.0,0.0],"following":false}}
{"type":"event.chat","bot_id":"b1","data":{"sender":"Wolmics","message":"hello"}}
{"type":"event.kicked","bot_id":"b1","data":{"reason":"..."}}
```

`state` is one of `connecting`, `connected`, `reconnecting`, `stopped`.
Status is sent on every state change and about once per second. A bot that hit
its low-health threshold ends in `stopped` with the reason in `error`.

## Python client

```bash
pip install websockets
python BotServer/tools/bot_client.py --token secret --once
python BotServer/tools/bot_client.py --token secret --send '{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"AFK","host":"mc.example.com","port":25565,"auth":{"profile":""}}}'
```

It prints the sync list and streams events. `--once` prints the bot info and
exits.

## Python login example

This is optional: with `--botcraft-auth` the manager can use `auth.start` and
never needs a Python OAuth script. `tools/afk_login.py` remains useful as a
standalone console test. It signs in with a Microsoft account **from Python**,
then starts an AFK bot with the resulting Minecraft token:

```bash
pip install websockets
python BotServer/tools/afk_login.py --manager-token secret
python BotServer/tools/afk_login.py --manager-token secret --seconds 0
```

It runs the same device-code flow Botcraft uses, so the sign-in URL and code
appear in your terminal. Tokens are cached in `tools/msa_account.json`
(git-ignored) and refreshed automatically; `--relogin` forces a new sign-in.
`--seconds 0` keeps the bot online until Ctrl+C. The token is sent as
`{"auth":{"token":"..."}}`, which is the same field you would fill in by hand.

## Local Botcraft hooks

`--botcraft-auth` uses two small additions to the vendored Botcraft clone
(`botcraft/private_include/botcraft/Network/Authentifier.hpp` and
`src/Network/Authentifier.cpp`): a C-style device-code callback and a
cancellation callback. They let the server forward the URL/code and abort a
pending sign-in without changing Botcraft's OAuth logic. If you replace the
`Botcraft/` checkout with an unpatched copy, re-apply those hooks or BotServer
will not compile/link the auth worker.

## Caveats

- Botcraft rethrows exceptions from its packet thread, which terminates the
  process. The common case is connecting in offline mode to an online-mode
  server ("Authentication asked while no valid account has been provided").
  Use the right `auth` mode; there is no in-process recovery from that error.
- The first bot in a process loads the Minecraft assets (~20 s for 26.2).
  Later bots start almost immediately (assets are shared).
- `bot.stop` waits for the bot thread. A sign-in waiting for a device code can
  therefore delay the reply.
- Without `--tls-cert`/`--tls-key` the manager token and Minecraft tokens cross
  the network in plaintext, so keep the listener on loopback (the Docker image
  always starts with TLS). `--tls-client-ca` adds mutual TLS on top of the
  shared token.
- `bot.command` on an `AFK` bot is accepted and queued but never processed, so
  the reply only means "queued". Use an `ACTIVE` bot; the WebBackend rejects
  commands for AFK bots instead of silently dropping them.
