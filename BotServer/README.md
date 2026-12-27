# BotServer

A small local bot server built on [Botcraft](https://github.com/adepierre/Botcraft).
A manager connects over WebSocket, starts/stops bots and reads their events.

Two bot kinds:

- `CONNECTION`: light client based on Botcraft's `ConnectionClient`. It keeps
  the connection alive, reads chat, respawns when it dies, reconnects on
  disconnect and stops at the low-health threshold. It has no world, entity,
  inventory or physics managers and no behaviour tree, so it uses fewer
  resources.
- `SMART`: full client based on Botcraft's `SimpleBehaviourClient`, with the
  same connection features plus a command queue: `follow`, `unfollow`, `goto`,
  `say` and `cancel`.

The old names `AFK` and `ACTIVE` are accepted as input aliases (`AFK` ->
`CONNECTION`, `ACTIVE` -> `SMART`). Replies, snapshots and bot info always use
the canonical names. `bot.command` for a `CONNECTION` bot is rejected.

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

## Protocol (version 3)

Server sends this right after the handshake:

```json
{"type":"sync","protocol_version":3,"mc_version":"26.2","features":["low-health-disconnect","botcraft-auth"],"capabilities":{"CONNECTION":["auto-respawn","chat-read","low-health-disconnect","reconnect"],"SMART":["auto-respawn","cancel","chat-read","chat-send","commands","follow","goto","low-health-disconnect","reconnect","say","unfollow"]},"bots":[{"bot_id":"b1","kind":"SMART","mc_version":"26.2","capabilities":["auto-respawn","cancel","chat-read","chat-send","commands","follow","goto","low-health-disconnect","reconnect","say","unfollow"],"host":"mc.example.com","port":25565,"state":"connected","name":"Bot","health":20.0,"pos":[0.0,64.0,0.0],"following":false,"low_health_disconnect":6.0}]}
```

- `mc_version` is the Minecraft version this BotServer was compiled for
  (`BOTCRAFT_GAME_VERSION`). The top-level value is the server version; each
  bot entry reports the same version.
- `capabilities` maps each kind to the features a client of that kind has.
  Each bot entry repeats the list for its own kind. `features` tells the
  manager which optional messages are available; `botcraft-auth` is present
  only with `--botcraft-auth`.
- `health` is `null` until the first health packet arrives. `pos` is `null`
  until a position is known.
- The website backend requires `protocol_version` 3 in the first `sync` and
  refuses a BotServer with any other version. Update both together.

Manager to server:

```json
{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"SMART","host":"mc.example.com","port":25565,"auth":{"profile":"alt1"},"low_health_disconnect":6}}
{"id":"c2","type":"bot.command","bot_id":"b1","data":{"action":"follow","player":"Wolmics"}}
{"id":"c3","type":"bot.command","bot_id":"b1","data":{"action":"goto","x":10,"y":64,"z":-5}}
{"id":"c4","type":"bot.command","bot_id":"b1","data":{"action":"say","message":"hi"}}
{"id":"c5","type":"bot.command","bot_id":"b1","data":{"action":"cancel"}}
{"id":"c6","type":"bot.stop","bot_id":"b1"}
{"id":"c7","type":"auth.start","login_id":"login_1","data":{"profile":"bs-my-profile"}}
{"id":"c8","type":"auth.cancel","login_id":"login_1"}
```

`kind` defaults to `CONNECTION` when omitted. `AFK` and `ACTIVE` are accepted
as aliases and normalised to `CONNECTION` and `SMART`.

`low_health_disconnect` is optional: `0` (default) disables it, otherwise the
bot disconnects when health is at or below that value and does **not** reconnect
(state `stopped` with a reason). It applies to `CONNECTION` and `SMART` bots.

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

`SMART` bots run commands from one queue:

- `follow` follows a player by name; `unfollow` stops following.
- `goto` walks to the block position `x`, `y`, `z`.
- `say` sends a chat message.
- `cancel` stops the current `goto` or `follow` within about one game tick and
  drops commands that were waiting. Commands sent after `cancel` still run.

`bot.command` on a `CONNECTION` bot returns `{"ok":false,"error":"CONNECTION
bots do not run commands; use a SMART bot"}`.

## Python client

```bash
pip install websockets
python BotServer/tools/bot_client.py --token secret --once
python BotServer/tools/bot_client.py --token secret --send '{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"CONNECTION","host":"mc.example.com","port":25565,"auth":{"profile":""}}}'
```

It prints the sync list and streams events. `--once` prints the bot info and
exits.

## Python login example

This is optional: with `--botcraft-auth` the manager can use `auth.start` and
never needs a Python OAuth script. `tools/afk_login.py` remains useful as a
standalone console test. It signs in with a Microsoft account **from Python**,
then starts a `CONNECTION` bot with the resulting Minecraft token:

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
- The first `SMART` bot in a process loads the Minecraft assets (~20 s for
  26.2). Later `SMART` bots start almost immediately (assets are shared).
  `CONNECTION` bots do not load the world assets.
- `bot.stop` waits for the bot thread. A sign-in waiting for a device code can
  therefore delay the reply.
- Without `--tls-cert`/`--tls-key` the manager token and Minecraft tokens cross
  the network in plaintext, so keep the listener on loopback (the Docker image
  always starts with TLS). `--tls-client-ca` adds mutual TLS on top of the
  shared token.
- `bot.command` is fire-and-forget: a successful reply only means "queued".
- `CONNECTION` bots do not accept commands; the WebBackend rejects them before
  they reach BotServer, and BotServer rejects them too.
