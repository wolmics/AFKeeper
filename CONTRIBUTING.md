# Contributing to AFKeeper

Thanks for helping. AFKeeper is licensed under the GNU GPL, version 3 only
(`GPL-3.0-only`). By contributing, you agree that your changes are released
under the same license.

## Before you start

- Open an issue first for large changes, new features or new dependencies.
- Keep a pull request small and focused. One change per pull request is best.
- Do not commit real secrets, account data, `.env` files or databases.

## Set up a development environment

Requirements:

- Python 3.10 or newer (Docker uses 3.12)
- Node.js 20 or newer, optional: only for the `node --check` syntax check
- For BotServer: CMake 3.19 or newer, a C++17 compiler, OpenSSL 3 and zlib
  headers
- Docker with Compose v2, optional: only for image and deploy tests
- Git. On Windows, use Git Bash or WSL for the shell scripts.

1. Fetch Botcraft at the pinned commit and apply AFKeeper's patch:

   ```sh
   sh scripts/fetch-botcraft.sh
   ```

2. Install the backend dependencies and run the tests:

   ```sh
   cd WebBackend
   python -m venv .venv
   # Windows: .venv\Scripts\activate    Linux/macOS: . .venv/bin/activate
   python -m pip install -r requirements-dev.txt
   python -m pytest tests -q
   ```

   `requirements.txt` lists the direct runtime pins,
   `requirements.lock` pins every package, and `requirements-dev.txt` adds the
   test tools.

3. Start the demo. It needs no Minecraft server and no Microsoft sign-in:

   ```sh
   python -m backend --env-file test.env
   ```

   Open `http://127.0.0.1:8000/`. On Windows, `run-test.bat` does the same.
   Read [`WebBackend/TESTING.md`](WebBackend/TESTING.md) for the setup steps.

4. Build BotServer when you change C++ code. The commands are in
   [`BotServer/README.md`](BotServer/README.md).

## Checks before a pull request

- `python -m pytest tests -q` in `WebBackend` passes. Tests run offline with
  fake Microsoft and BotServer clients.
- `node --check web/app.js` passes if you changed JavaScript.
- A BotServer build passes if you changed C++ code, the CMake files or the
  Botcraft patch.
- Update [`progress/README.md`](progress/README.md) when a plan step starts,
  changes scope or finishes.
- Start every new source file with these two lines (use `//` for C++,
  `#` for Python and shell, `/* ... */` for CSS and JavaScript):

  ```text
  SPDX-FileCopyrightText: 2026 AFKeeper contributors
  SPDX-License-Identifier: GPL-3.0-only
  ```

## Changing Botcraft

Do not fork Botcraft inside this repository. Put local changes in
`BotServer/patches/botcraft-local-changes.patch`, and describe them in
`Botcraft/MODIFICATIONS.md` (the patch creates that file). Keep the patch
small. Send generic fixes upstream to
[Botcraft](https://github.com/adepierre/Botcraft) as well.

## Code style

- Python: standard library first. Add a dependency only when it is clearly
  needed. Keep functions small and use type hints.
- Website: plain HTML, CSS and JavaScript. No build step and no framework.
- Tests: no network. Use the fake Microsoft client and the simulated
  BotServer.
- Error messages: say what went wrong and what to do next. Do not show secrets
  or stack traces to users.
- Admin actions write an audit entry without passwords or tokens.

## Commits and pull requests

- Write a short first line that says what changed. Add a body that says why.
- Say how you tested the change. Name what you could not test.
- Keep existing files, formatting and names unless the change needs them.
- Do not add generated build output, caches or local files.

## License headers and notices

Every file you add must keep the GPLv3 notices intact. Do not remove license
headers from third-party files such as `BotServer/third_party/nlohmann/json.hpp`
or anything under `Botcraft/`.
