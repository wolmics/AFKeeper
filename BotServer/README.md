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

BotServer does **not** sign in to Microsoft and does **not** read or write
Botcraft's credential cache. WebBackend is the single auth service: it links
accounts, refreshes tokens, and sends a short-lived Minecraft access token for
each bot start or restart.

## Build

Requires the sibling `Botcraft/` clone, CMake and Visual Studio (or another
C++17 toolchain).

```bash
cmake -S BotServer -B BotServer/build -G "Visual Studio 17 2022" -DBOTCRAFT_GAME_VERSION=26.2
cmake --build BotServer/build --config Release --target BotServer
```

The executable ends up in `BotServer/build/bin/Release/` together with
`botcraft.dll` and `protocolCraft.dll`.

One binary speaks one Minecraft version. Packet differences between versions
(chat, position, disconnect reason) are in `src/VersionAdapter.hpp`. The sources
compile for 1.12.2 to 26.3; `../WebBackend/backend/version_evidence.json` lists
the versions that passed a live test. `src/ChatText.hpp` turns text components
into plain text, including the translated ones Botcraft leaves empty.

`sh scripts/build-worker.sh 1.21.4 26.2` builds one or more versions into
`workers/<version>/`, ready for WebBackend's `WORKER_MODE=process`.

## Live test

```bash
python BotServer/tools/live_test.py 1.21.4 --accept-eula --record
```

This runs `workers/1.21.4/` against Mojang's own 1.21.4 server on loopback and
checks joining, health and position, server and player chat, `goto`, `follow`,
`cancel`, respawn, kick and reconnect, stop and the low-health stop for the
bot kinds they apply to. It needs Java and downloads the server jar once.
`--accept-eula` accepts the [Minecraft EULA](https://aka.ms/MinecraftEULA).
`--record` updates the evidence the website labels are based on; a failed run
removes the entry. Logs and test worlds stay in `workers/.runs/`.

## Run

Botcraft loads assets from a **relative** `./Assets/<version>` path, so start
the server from a folder that has them (the Botcraft clone's `bin/` is fine):

```bash
cd Botcraft/bin
../../BotServer/build/bin/Release/BotServer.exe --port 8765 --token secret
```

Options: `--bind` (default `127.0.0.1`), `--port` (default `8765`), `--token`
(optional; checked as `?token=` or the `X-Auth-Token` header; the
`BOTSERVER_TOKEN` environment variable sets it without showing it in the process
list), `--exit-with-stdin` (stop when standard input closes, used by WebBackend
for local workers),
`--reconnect-delay` (default 15 s), `--tls-cert` / `--tls-key` (serve wss://),
`--tls-client-ca` (require client certificates issued by that CA).

For a Docker start, `BotServer/docker-entrypoint.sh` always adds `--tls-cert`
and `--tls-key` from `/certs`. On first start it runs
`deploy/gen-botserver-certs.sh` to create a private CA (`ca.crt`) and a server
certificate for `botserver`, `localhost` and `127.0.0.1`. Use that script by
hand for a bare-metal `wss://` setup; the website backend trusts `ca.crt` via
`BOTSERVER_CA_FILE`.

## Protocol (version 4)

Server sends this right after the handshake:

```json
{"type":"sync","protocol_version":4,"mc_version":"26.2","features":["low-health-disconnect"],"capabilities":{"CONNECTION":["auto-respawn","chat-read","low-health-disconnect","reconnect"],"SMART":["auto-respawn","cancel","chat-read","chat-send","commands","follow","goto","low-health-disconnect","reconnect","say","unfollow"]},"bots":[{"bot_id":"b1","kind":"SMART","mc_version":"26.2","capabilities":["auto-respawn","cancel","chat-read","chat-send","commands","follow","goto","low-health-disconnect","reconnect","say","unfollow"],"host":"mc.example.com","port":25565,"state":"connected","name":"Bot","health":20.0,"pos":[0.0,64.0,0.0],"following":false,"low_health_disconnect":6.0}]}
```

- `mc_version` is the Minecraft version this BotServer was compiled for
  (`BOTCRAFT_GAME_VERSION`). The top-level value is the server version; each
  bot entry reports the same version.
- `capabilities` maps each kind to the features a client of that kind has.
  Each bot entry repeats the list for its own kind. `features` tells the
  manager which optional messages are available; `low-health-disconnect` is
  always present.
- `health` is `null` until the first health packet arrives. `pos` is `null`
  until a position is known.
- The website backend requires `protocol_version` 4 in the first `sync` and
  refuses a BotServer with any other version. Update both together.

Manager to server:

```json
{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"SMART","host":"mc.example.com","port":25565,"auth":{"token":"<minecraft access token>"},"low_health_disconnect":6}}
{"id":"c2","type":"bot.command","bot_id":"b1","data":{"action":"follow","player":"Wolmics"}}
{"id":"c3","type":"bot.command","bot_id":"b1","data":{"action":"goto","x":10,"y":64,"z":-5}}
{"id":"c4","type":"bot.command","bot_id":"b1","data":{"action":"say","message":"hi"}}
{"id":"c5","type":"bot.command","bot_id":"b1","data":{"action":"cancel"}}
{"id":"c6","type":"bot.stop","bot_id":"b1"}
```

`kind` defaults to `CONNECTION` when omitted. `AFK` and `ACTIVE` are accepted
as aliases and normalised to `CONNECTION` and `SMART`.

`low_health_disconnect` is optional: `0` (default) disables it, otherwise the
bot disconnects when health is at or below that value and does **not** reconnect
(state `stopped` with a reason). It applies to `CONNECTION` and `SMART` bots.

`auth` takes exactly one of:

- `{"offline":"BotName"}` for an offline-mode (`online-mode=false`) server
- `{"token":"..."}` for a short-lived Minecraft access token. The token is
  passed to Botcraft's `ConnectMinecraftToken()`; BotServer never refreshes or
  stores it.

BotServer has no sign-in messages. `auth.start`, `auth.cancel`, `event.auth`
and a `profile` auth field are rejected; older managers must be updated with
this server (protocol 4).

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
- `say` sends a chat message. A message that starts with `/` runs as a server
  command.
- `cancel` stops the current `goto` or `follow` within about one game tick and
  drops commands that were waiting. Commands sent after `cancel` still run.

`bot.command` on a `CONNECTION` bot returns `{"ok":false,"error":"CONNECTION
bots do not run commands; use a SMART bot"}`.

## Python client

```bash
pip install websockets
python BotServer/tools/bot_client.py --token secret --once
python BotServer/tools/bot_client.py --token secret --send '{"id":"c1","type":"bot.start","bot_id":"b1","data":{"kind":"CONNECTION","host":"mc.example.com","port":25565,"auth":{"offline":"BotName"}}}'
```

It prints the sync list and streams events. `--once` prints the bot info and
exits.

## Python login example

`tools/afk_login.py` is an optional standalone developer helper. It is not
used by the website or by BotServer. It runs the legacy Botcraft public-app
device-code flow from Python, caches the result in `tools/msa_account.json`
(git-ignored), and starts a `CONNECTION` bot with `{"auth":{"token":"..."}}`:

```bash
pip install websockets
python BotServer/tools/afk_login.py --manager-token secret
python BotServer/tools/afk_login.py --manager-token secret --seconds 0
```

It uses the public client ID and device-code flow for local debugging only;
the platform's supported sign-in path is WebBackend's auth service.

## Local Botcraft hooks

The pinned Botcraft patch (`patches/botcraft-local-changes.patch`) still
contains per-thread device-code callbacks added for an earlier BotServer
sign-in path. BotServer no longer compiles or calls that code; the hooks are
unused and can be removed when the patch is next refreshed. The physics,
teleport-response and network changes in the same patch are still used by
BotServer. Re-apply the patch after replacing the `Botcraft/` checkout.

## Caveats

- Botcraft rethrows exceptions from its packet thread, which terminates the
  process. The common case is connecting in offline mode to an online-mode
  server ("Authentication asked while no valid account has been provided").
  Use the right `auth` mode; there is no in-process recovery from that error.
- The first `SMART` bot in a process loads the Minecraft assets (~20 s for
  26.2). Later `SMART` bots start almost immediately (assets are shared).
  `CONNECTION` bots do not load the world assets.
- `bot.stop` waits for the bot thread to finish.
- Without `--tls-cert`/`--tls-key` the manager token and Minecraft tokens cross
  the network in plaintext, so keep the listener on loopback (the Docker image
  always starts with TLS). `--tls-client-ca` adds mutual TLS on top of the
  shared token.
- `bot.command` is fire-and-forget: a successful reply only means "queued".
- `CONNECTION` bots do not accept commands; the WebBackend rejects them before
  they reach BotServer, and BotServer rejects them too.
