#!/bin/sh
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
# Build one worker image per Minecraft version: afkeeper-worker:<version>.
#
#   sh deploy/build-workers.sh 1.21.4 26.2
#   sh deploy/build-workers.sh          (uses WORKER_VERSIONS from deploy/.env)
#
# Needs the Botcraft/ checkout from scripts/fetch-botcraft.sh. Each build
# compiles Botcraft and downloads that version's Minecraft client jar.
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"

if [ "$#" -eq 0 ] && [ -f "$ROOT/deploy/.env" ]; then
    # shellcheck disable=SC2046
    set -- $(sed -n 's/^WORKER_VERSIONS=//p' "$ROOT/deploy/.env" | tr -d '\r' | tr ',' ' ')
fi
if [ "$#" -eq 0 ]; then
    echo "usage: $0 <version>...   or set WORKER_VERSIONS in deploy/.env" >&2
    exit 1
fi

for version in "$@"; do
    case "$version" in
        *[!0-9.]*|.*|*.|"") echo "not a Minecraft version: $version" >&2; exit 1 ;;
    esac
    echo "Building afkeeper-worker:$version"
    docker build -f "$ROOT/BotServer/Dockerfile" \
        --build-arg "BOTCRAFT_GAME_VERSION=$version" \
        -t "afkeeper-worker:$version" "$ROOT"
done
