# Project progress and plan

Last updated: 2026-12-27

This folder is the working record for turning the current private beta into a
safe, easy-to-host, multi-version bot platform. Update this file when a step
starts, changes scope, or finishes.

## Current stage

The project is an early alpha.

- **BotServer (C++)**: runs `CONNECTION` (light) and `SMART` (full) bots on
  Minecraft 26.2 by default. Eleven versions from 1.12.2 to 26.3 are built and
  live-tested (see `WebBackend/backend/version_evidence.json`). Smart commands are follow, unfollow, goto, say and cancel. It
  has low-health disconnect, reconnect, TLS and optional mutual TLS. It accepts
  only `offline` or short-lived Minecraft `token` auth and keeps no Botcraft
  credential cache. Old `AFK`/`ACTIVE` names are accepted as aliases.
- **WebBackend (Python/FastAPI)**: owns the single Microsoft auth service
  (browser PKCE for an approved app; private legacy device-code fallback behind
  an explicit flag), website users, encrypted Minecraft account tokens, limits,
  admin tools, sessions and the bot API. It uses SQLite.
- **Website**: static HTML/CSS/JS served by the backend. It has a sign-in
  page, one panel per Minecraft account, settings and an admin page.
- **Version workers (optional)**: WebBackend can start one BotServer per
  Minecraft version on demand, as local processes or containers. The default is
  still one BotServer.
- **Deployment**: Docker Compose for BotServer and WebBackend, generated private
  TLS certificates, volumes and self-hosting docs.
- **Tests**: the backend test suite runs offline with a fake Microsoft client
  and a fake or simulated BotServer.

Done in step 7 (version matrix):

- Live-tested against vanilla servers on Windows: 1.12.2, 1.16.5, 1.18.2,
  1.19.4, 1.20.1, 1.20.4, 1.21.1, 1.21.4, 1.21.8, 26.2 and 26.3.
- `BotServer/tools/live_test.py` runs eleven checks per version and records the
  evidence. The website has a version picker and labels every version Tested,
  Built but untested, or Not supported from that evidence.
- `scripts/build-worker.sh` builds local workers without Docker.
- CI builds one worker image per version and live-tests it when the repository
  variable `ACCEPT_MINECRAFT_EULA` is `true`. It has not run on GitHub yet.

Done in step 6 (version workers):

- `backend/workers.py` routes each bot to a worker for its exact version, starts
  workers on demand, stops idle ones and restarts crashed ones without touching
  other versions. A worker that keeps crashing is given up.
- Launchers: local processes, or containers through `backend/worker_agent.py`,
  the only part with access to Docker.
- `BotServer/src/VersionAdapter.hpp` handles chat, position and disconnect
  packets of all versions.
- Not run yet: the Docker setup.

Done in step 5 (safe Minecraft sign-in):

- One auth service in WebBackend handles website Microsoft login and Minecraft
  account linking. Approved app IDs use Authorization Code + PKCE (S256) with
  hashed state, an HttpOnly binder cookie and an atomic single-use callback.
- Refresh tokens, Minecraft tokens, PKCE verifiers and legacy device codes are
  encrypted at rest; flow secrets are cleared on completion or error.
- BotServer protocol 4 has no sign-in messages and accepts only `offline` or
  short-lived `token` auth. Old Botcraft-cache accounts need a re-link.

Done in step 4 (real bot kinds):

- Bot kinds are `CONNECTION` (light connection-only client on Botcraft's
  `ConnectionClient`) and `SMART` (full `SimpleBehaviourClient`). `AFK` and
  `ACTIVE` remain input aliases and are stored in canonical form.
- `CONNECTION` bots have no world, entity, inventory or physics managers and no
  behaviour tree. They connect, respawn, reconnect, read chat and stop at the
  low-health threshold. `SMART` bots add follow, unfollow, goto, say and cancel.
- `cancel` stops a running `goto`/`follow` within about one game tick and drops
  waiting commands.
- BotServer protocol version 3 reports `mc_version` (server and per bot) and
  `capabilities` (per kind and per bot). The website stores `bots.mc_version`,
  returns `mc_version` and `capabilities` per bot, and shows the BotServer
  version.
- Database schema version 5 rewrites old `AFK`/`ACTIVE` rows to
  `CONNECTION`/`SMART` and adds `bots.mc_version`.
- Connection bots reject commands in both BotServer and WebBackend. The total
  bot quota and the Smart bot quota remain enforced.
- 77 offline backend tests pass, including the new step 4 tests.

Done in steps 2-3 (invite-only accounts and admin-managed quotas):

- First admin setup with `ADMIN_SETUP_TOKEN`, invite-only users and an opt-in
  public registration switch.
- Admin panel: create users, one-time invite and password reset links, preset
  or custom limits, disable/enable, session revocation and audit log.
- Preset and custom limits (accounts, bots, Smart bots) enforced on link,
  start, command and automatic restore.
- 70 offline backend tests pass, including the new account and quota tests.

Done in step 1 (legal and project base):

- Neutral project name **AFKeeper**. The old "Botcraft Cloud" brand is gone
  from the website, API title and docs. Botcraft is credited as the upstream
  library only. AFKeeper is not affiliated with Botcraft, Mojang or Microsoft.
- Root GPLv3 `LICENSE` (`GPL-3.0-only`), `NOTICE`, `README.md`, `SECURITY.md`
  and `CONTRIBUTING.md`. Own source files carry SPDX headers.
- Local Botcraft changes are a patch (`BotServer/patches/botcraft-local-changes.patch`)
  with a modification notice in each changed file and `Botcraft/MODIFICATIONS.md`.
- `botcraft.lock` pins Botcraft commit
  `3e54657a3ccd250657c887baa46a0e43cb0515bf`; `scripts/fetch-botcraft.sh`
  fetches that commit, checks an existing checkout and applies the patch.
- Python dependencies are pinned in `WebBackend/requirements.txt`,
  `requirements.lock` and `requirements-dev.txt`; the Dockerfile installs the
  lock.
- Git repository with `.gitignore`, `.gitattributes` and an initial commit.
- CI workflow `.github/workflows/ci.yml`: backend tests on Python 3.10 and
  3.12, BotServer build, Docker image builds and CycloneDX SBOM artifacts
  (repository with Botcraft, plus both images). It has not run on GitHub yet
  (no remote exists).

Main gaps at the start of this plan:

1. BotServer is built for one Minecraft version. Botcraft lists 52 versions
   (1.12.2 to 26.3), but only 26.2 is built and verified.
2. Microsoft sign-in uses Botcraft's client ID. Website sign-in by device code
   can be phished. Public use needs an approved Minecraft app ID.
3. Users self-register and get one of two fixed tiers. Admins cannot create
   users, invite them, disable them, reset passwords or set custom limits.
4. `AFK` and `ACTIVE` both use the full behaviour client. Smart bots have only
   four commands.
5. The setup is self-hostable, but not one-command. Mutual TLS is optional.
6. There is no root license, README, CI or release process.

## Accepted decisions

### Account setup system

- Accounts are **invite-only by default**. Public registration is an opt-in
  setting and never grants admin rights.
- The first admin is created with a one-time setup flow and the
  `ADMIN_SETUP_TOKEN`.
- An admin creates a user from the Admin panel. The server returns a one-time
  invite link. The admin sends it directly to the user. No email server is
  needed.
- The invite link expires after `INVITE_TTL_HOURS` (default 24 hours), works
  once, and is stored only as a SHA-256 hash.
- The user opens the invite link, sets a password, and is signed in.
- An admin can change a user's admin role and limits, disable or enable the
  user, create a new invite, send a password reset link, and sign out all of
  the user's sessions. Admins cannot disable, reset or demote themselves.
- The system always keeps at least one active admin.
- The admin chooses the limits of each user on creation; there are no presets
  (decided 2027-01-01):
  - `max_accounts`: linked Minecraft accounts
  - `max_bots`: total running bots
  - `max_smart_bots`: how many of those may be Smart bots
- `max_smart_bots` cannot be higher than `max_bots`.
- Smart commands need at least one Smart bot slot. Bot kinds are `CONNECTION`
  and `SMART`; `AFK` and `ACTIVE` are kept as input aliases.
- Limits are checked in one place: account linking, starting a bot, Smart
  commands, and automatic bot restore. Lowering a limit does not kill running
  bots. Disabling a user stops their bots.
- Every admin change is written to an audit log without passwords or tokens.
- Website logins are user name + password only, without emails (decided
  2027-01-01). A name can be used once, ignoring case. Microsoft
  sign-in only links Minecraft accounts to the signed-in user.

### Minecraft workers

Botcraft chooses the Minecraft version when it is compiled. One BotServer
binary cannot speak several protocols. BotServer also uses chat packets that
do not exist before 1.19, so the current code cannot build for 1.18.2 or older.

Accepted design:

- Keep a small control plane. It stores users, servers, bots and schedules
  work.
- Build one worker image per Minecraft version. Each image has Botcraft and
  assets for that one version.
- Start workers when needed and stop them after an idle period.
- Route each bot to a worker that matches its exact Minecraft version.
- Use version adapters for chat, disconnect, health and reconnect events.
- Keep token storage in one auth service. Workers get short-lived Minecraft
  access tokens. Workers must not share Botcraft's mutable cache file.
- A worker crash must not stop bots on other versions. For untrusted users,
  isolate Smart bots further because Botcraft can terminate a process on a
  packet-thread exception.
- First test wave: 8-10 popular versions (for example 1.12.2, 1.16.5, 1.18.2,
  1.19.4, 1.20.1, 1.20.4, 1.21.1, 1.21.4, 1.21.8, 26.2/26.3). Expand to all 52
  after CI builds and live tests pass.
- The UI shows each version as Tested, Built but untested, or Not supported.
  Never claim support without test evidence.

## Ten-step plan

| Step | Work | Status |
|---|---|---|
| 1 | Legal and project base: GPLv3 root license, neutral name, README, NOTICE, SECURITY, CONTRIBUTING, git, CI, pinned dependencies | Done |
| 2 | Invite-only accounts: first admin setup, admin-created users, one-time invite links, disable/enable, reset links, session revocation, last-admin guard, audit log | Done |
| 3 | Admin-managed quotas: presets and per-user limits, enforced on link, start, command and restore | Done |
| 4 | Real bot kinds: light connection-only bot and full Smart bot, capability reporting, cancellable commands | Done |
| 5 | Safe Minecraft sign-in: one auth service, approved app ID, browser PKCE, encrypted tokens and atomic cache | Done |
| 6 | Version workers: scheduler, on-demand worker images, version adapters, isolated processes, central token handoff | Done in code; Docker setup not run yet |
| 7 | Version matrix: CI images and live vanilla tests, version picker and honest support labels | Done in code; CI and images not run yet |
| 8 | Isolation and abuse hardening: block internal targets, mTLS by default, strict CSP, non-root containers, persistent rate limits | Not started |
| 9 | One-command self-hosting: Compose with Caddy, setup wizard, health checks, backup/restore, LAN mode | Not started |
| 10 | Open-source UX and v0.1 release: onboarding, docs, screenshots, changelog, install testing | Not started |

Run steps 1-4 before inviting users. Run steps 5-7 before promising public
Microsoft sign-in or multi-version support. Run steps 8-9 before public
internet exposure.

## Notes for the next steps

- Step 4 renamed `AFK` to `CONNECTION` and `ACTIVE` to `SMART` in the API and
  database, with aliases during migration. Step 6 can use the `mc_version` and
  `capabilities` fields from BotServer to route bots to the matching version
  worker.
- Step 5 is done in code with an approved-app PKCE path and a private legacy
  device-code fallback behind `MS_ALLOW_BOTCRAFT_CLIENT_ID=true`. Before public
  sign-in, finish the Microsoft app allowlist review and run a live sign-in
  with the approved app ID; live Microsoft and Minecraft sign-in were not
  tested here.
- Step 6 workers must not share Botcraft's cache. BotServer no longer reads or
  writes `botcraft_cached_credentials.json`; WebBackend is the only token
  store and sends short-lived Minecraft tokens per bot start/restart.
- To add a version: build it, run `live_test.py <version> --accept-eula
  --record`, and add it to the CI matrix. 41 of Botcraft's 52 versions are not
  built or tested yet.
- The live tests ran on Windows with offline-mode servers. Linux images,
  online-mode servers with a real account, and modded servers are untested.
- Step 8: containers still run as root (without capabilities), workers can reach
  internal addresses, and `WORKER_ISOLATE_SMART` is off by default.
- Keep the single-backend-process rule until rate limits, locks and flows move
  to a shared store.

## Progress log

- **2026-12-26**: Created this progress folder. Recorded the current stage, the
  ten-step plan, and the accepted account and worker designs. Started the
  invite-only account system and admin-managed quotas.
- **2026-12-26**: Finished steps 2 and 3.
  - New `backend/plans.py` presets (Starter 3/3/0, Standard 10/6/2, Full
    20/10/10) and custom limits 0-1000; `max_smart_bots <= max_bots`.
  - New `backend/audit.py` and `backend/user_tokens.py` (hashed one-time
    invite/reset links, `INVITE_TTL_HOURS`).
  - `backend/users.py` now stores status, preset and limits. Added setup,
    create, disable, enable, revoke and update flows with a last-admin guard.
  - Database schema version 4 adds `user_tokens` and `audit_log`; old tier
    rows migrate to presets.
  - New API routes: `/api/auth/setup`, `/api/auth/invites/{token}`, admin user
    create/update/disable/enable/invite/reset-password/revoke-sessions.
  - Quotas enforced in account linking, bot start, Smart commands and
    automatic restore. Disabling a user stops their bots.
  - Website: first-admin setup card, one-time link card, new Admin panel
    (create user, limits, actions, audit log), plan-based header and start
    form. Admin panel no longer auto-refreshes.
  - Updated tests: 70 pass. Updated env templates, README and TESTING docs.
  - Checked the demo stack in a browser: setup, create user, invite accept,
    account link, Smart bot start, `say` command, limit edit, custom limits,
    reset link, disable (bot stopped) and enable.
  - Admin self-protection: admins cannot disable, reset, invite or demote
    themselves from the Admin panel. Use Settings to change your own password.
    A preset change in the Admin panel fills the limit boxes with that preset's
    values.
  - Not done yet: steps 4-10 (bot kinds, sign-in, version workers, hardening,
    self-hosting, release).
- **2026-12-27**: Finished step 1 (legal and project base).
  - Renamed the product to AFKeeper in the website, API title and docs.
  - Added root `LICENSE` (GPLv3 only, verbatim from gnu.org), `NOTICE`,
    `README.md`, `SECURITY.md` and `CONTRIBUTING.md`; SPDX headers in own
    source files; copyright, license and Botcraft credit line in the website
    footer; MIT text for nlohmann/json in
    `BotServer/third_party/nlohmann/LICENSE.MIT`; `LICENSE` and `NOTICE`
    copied into the BotServer image.
  - Stored local Botcraft changes as a patch, added a modification notice
    to the five changed Botcraft files, added `Botcraft/MODIFICATIONS.md`,
    added `botcraft.lock` with the pinned commit
    `3e54657a3ccd250657c887baa46a0e43cb0515bf`, and added
    `scripts/fetch-botcraft.sh` to fetch that commit, verify an existing
    checkout and apply the patch.
  - Pinned Python dependencies (`requirements.txt`, `requirements.lock`,
    `requirements-dev.txt`); the WebBackend Dockerfile installs the lock.
  - Created the root git repository with `.gitignore` and `.gitattributes`,
    and made the initial commit. No remote and nothing pushed.
  - Added `.github/workflows/ci.yml`: backend tests (Python 3.10 and 3.12),
    BotServer build, Docker image builds, and CycloneDX SBOM artifacts for
    the repository (with Botcraft) and both images. Base Docker images are
    pinned by digest.
  - Checked locally: 70 backend tests pass with the pinned lock on Python
    3.10; Linux Python 3.12 wheels exist for all pins; JS syntax check;
    the Botcraft patch applies and reverses cleanly on a fresh checkout;
    the CI YAML parses. Docker and GitHub CI were not run here.
- **2026-12-27**: Finished step 4 (real bot kinds).
  - BotServer: `CONNECTION` uses a light `ConnectionClient` subclass (packet
    hooks only: chat read, player names, health, position, kick reason,
    auto-respawn); `SMART` keeps the full `SimpleBehaviourClient`. Old
    `AFK`/`ACTIVE` kinds are accepted as aliases and normalised.
  - `cancel` command: `SmartBotClient::Yield` swaps the behaviour tree to null
    when a cancel is pending, so `goto`/`follow` stop within about one tick;
    waiting commands are dropped. `CONNECTION` bots reject commands.
  - Protocol version 3 adds `mc_version` (server and each bot) and
    `capabilities` (per kind and per bot). Status `health` is null until known.
  - WebBackend: schema version 5 migrates kinds and adds `bots.mc_version`;
    bots return `mc_version` and `capabilities`; `cancel` is a supported
    command; BotServer `mc_version` is stored on start and shown in health and
    the admin view. DemoBotServer mirrors the new kinds and fields.
  - Website: Connection/Smart labels, version on bot cards and in the admin
    table, Cancel action button, cancel command option, and updated capability
    text.
  - Review fixes: WebBackend requires BotServer sync protocol version 3 and
    refuses older servers; Smart bots pass player-info packets to Botcraft's
    `ManagersClient` again so its tab list stays filled; BotServer trims
    whitespace in bot kinds; tests compare BotServer's C++ capability lists
    and protocol version with the backend.
  - Checked locally: 77 backend tests pass; JS syntax check passes; BotServer
    sources compile and link against the prebuilt Botcraft libraries with
    Visual Studio 2022 (the old `BotServer/build` cache points to the former
    `C:/coding` path, so no in-place CMake rebuild was possible). A local
    protocol smoke check passed. A live Minecraft connection was not tested.
  - Not done yet: steps 5-10.
- **2026-12-27**: Finished step 5 (safe Minecraft sign-in).
  - WebBackend now has one auth service (`backend/auth_service.py`) for
    website Microsoft login and Minecraft account linking. BotServer's
    Botcraft sign-in (`BotAuth`, `auth.start`/`auth.cancel`/`event.auth`,
    `profile` auth, `--botcraft-auth`) and `/api/accounts/botcraft/*` are
    removed; BotServer protocol is now 4 and accepts only `offline` or
    short-lived `token` auth.
  - Approved app path: `MS_CLIENT_ID`, optional `MS_CLIENT_SECRET`, `MS_TENANT`,
    `MS_REDIRECT_URI`, `MS_FLOW_TTL_S`, browser Authorization Code + PKCE
    (S256) with `GET /api/auth/microsoft/callback`. State and binder values
    are stored as SHA-256 hashes, the verifier and legacy device code are
    encrypted with AAD bound to the flow id, the browser holds an HttpOnly
    `SameSite=Lax` binder cookie, and the callback consumes the flow in one
    atomic UPDATE. Replays never create a second session; flow secrets are
    cleared on completion or error.
  - Private fallback: Botcraft's public app ID and device-code flow require
    `MS_ALLOW_BOTCRAFT_CLIENT_ID=true`; startup logs a warning and setting
    Botcraft's ID in `MS_CLIENT_ID` without the flag is a config error.
    `MICROSOFT_SIGNIN=true` only shows the optional login button; account
    linking uses the configured app.
  - Schema version 6 (`_migrate_v5`): new `ms_flows` columns and unique
    `state_hash` index, plaintext old flows dropped, `auth_flows` dropped,
    `token_source='botcraft'` accounts marked `reauth_required` to re-link.
    Tokens refresh with the client that issued them (`pkce` v2 tenant endpoint
    or legacy login.live.com); concurrent refreshes share one request under
    the per-account lock and SQLite updates are single transactions. BotServer
    and deploy no longer keep or mount a Botcraft credential cache.
  - Website: account linking opens Microsoft in the browser for PKCE (device
    code modal only for the legacy fallback), `?ms_flow=`/`?ms_auth_error=`
    return handling, health-driven sign-in text, account source/status labels,
    and new safety copy.
  - Checked locally: 99 backend tests pass (including new PKCE state, binder,
    replay, expiry, link owner, legacy device, Microsoft HTTP shape, config
    validation, schema v5 migration, refresh source and concurrent refresh
    tests); `node --check WebBackend/web/app.js` passes; BotServer sources
    compile and link against the prebuilt Botcraft libraries with Visual
    Studio 2022; local protocol smoke check passes (sync protocol 4,
    `low-health-disconnect` only, `auth.start`/`auth.cancel` rejected,
    `profile` auth rejected, offline start/stop). Docker, GitHub CI and a live
    Microsoft/Minecraft sign-in were not run here.
  - Review fixes: the legacy device-code flow is bound to the starting browser
    with the same `ms_oauth` binder cookie (poll and cancel require it; a
    cross-browser poll cannot get a session), cancel deletes pending flows
    only, the PKCE code exchange uses the redirect URI stored on the flow,
    production requires https for Microsoft auth in legacy mode too, the
    frontend keeps its refresh loop after a PKCE return, and dead compat/template
    text is removed. Tests now cover wrong binder, cross-browser device poll,
    per-flow PKCE verifier binding, pending-only cancel and legacy production
    HTTPS: 103 backend tests pass.
  - Not done yet: steps 6-10.
- **2026-12-27**: Reviewed step 5 and finished step 6 in code (version workers).
  - Step 5 review fixes: `MICROSOFT_SIGNIN=false` only hid the button, and
    `POST /api/auth/microsoft/start` still let anyone with a Microsoft account
    create a website user; the server now refuses. The binder cookie of the
    legacy device flow expired after 10 minutes although the code is valid for
    15; it now lasts as long as the code. Both have regression tests.
  - Step 6: `WorkerPool`, process and agent launchers, worker agent, version
    adapters, `mc_version` on bot start, worker list in the admin overview,
    `--exit-with-stdin` and `BOTSERVER_TOKEN` in BotServer,
    `deploy/docker-compose.workers.yml` and `deploy/build-workers.sh`.
  - A bot whose worker crashes within its first 30 seconds is no longer left
    looking active, and a failed automatic restart marks the bot stopped.
  - Checked locally: 131 backend tests pass. BotServer 26.2 was built with
    Visual Studio 2022 against the prebuilt Botcraft libraries, and the pool
    ran it as a real worker: start, both bot kinds, crash and restore, stop.
    `BotInstance.cpp` passes a compiler syntax check for 24 versions from 1.12.2
    to 26.3.
  - Not run: Docker (images, agent, Compose file), GitHub CI, linking any other
    version, and a connection to a real Minecraft server or Microsoft.
  - Not done yet: steps 7-10.
- **2026-12-27**: Finished step 7 in code (version matrix).
  - Built workers for 11 versions with CMake and Visual Studio 2022 and
    live-tested each against Mojang's vanilla server: join (both kinds), server
    and player chat, goto, follow and cancel, respawn, kick and reconnect, stop
    and low-health stop. All 11 passed all ten checks.
  - The live tests found bugs in every version, including 26.2, now fixed:
    `follow` never found its target, because Botcraft names every player entity
    "player"; it now uses the tab list. `/say`, join, leave and death messages
    were dropped and kick reasons could be raw JSON, because Botcraft only reads
    literal text; `BotServer/src/ChatText.hpp` handles translated text.
  - The Docker build could not work: `.dockerignore` left out Botcraft's own
    asset files, which its CMake needs. They are included now.
  - Website version picker with support labels, checked in a browser with real
    workers. 136 backend tests pass.
  - Not run: Docker, GitHub CI, a real Microsoft account or online-mode server.
  - Not done yet: steps 8-10.
- **2026-12-28**: Prepared the repository page for GitHub and the Minecraft app
  review.
  - New `README.md` with screenshots from demo mode (`docs/images/`), sign-in
    and data explanation, rules for use, contact and Botcraft credits.
  - Small fixes found on the way: the website logo no longer has a gap, the
    chat form shows only the fields of the chosen command, and demo chat shows
    the bot's name.
  - 136 backend tests pass. The repository is not on GitHub yet.
- **2026-12-28**: Redesigned the website as a plain self-hosted panel.
  - Removed the landing page, plan cards and web fonts. Signed out, the page
    shows only the form that is needed.
  - Each Minecraft account has its own panel and link: status, chat, input for
    messages and commands, movement, low-health limit and server settings.
  - New: `GET /api/accounts/{id}/chat` (last 300 lines, memory only) and
    `last_run` in `/api/me`, which fills the panel with the last settings.
  - `say` with a leading `/` now runs a server command on 1.19 and newer too.
    The live test checks it (`server-command`).
  - Changing settings of a running bot restarts it, because BotServer cannot
    change them while the bot runs.
- **2027-01-01**: Separated website accounts from Minecraft accounts.
  - Removed website login through Microsoft and `MICROSOFT_SIGNIN`.
  - Admins open registration and set the limits of new users in the Admin page.
    Invites work without an email; the invited person enters their own.
  - One Minecraft account can run several instances, one per server. The
    instance limits count over all accounts of a user.
  - Admins see counts only, no account names, servers, positions or errors.
    Using a password link removes the linked Minecraft accounts.
  - `--admin-link` (or `run-test.bat admin`) gives an existing user a login.
- **2027-01-01**: User names instead of emails, and no more presets.
  - Schema version 7 turns existing emails into user names and keeps passwords,
    limits and linked accounts. `ADMIN_EMAILS` and `DEFAULT_PRESET` are gone.
  - The admin enters all three limits when creating a user. Registration keeps
    its own limits in the Admin page.
  - Failed logins are limited per user name and address, and per user name.
