#!/bin/sh
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
#
# Fetch Botcraft at the pinned commit into Botcraft/ and apply AFKeeper's
# local changes. Safe to run again: an existing checkout is kept and the
# patch is applied only once.
#
# Usage (from the repository root):  sh scripts/fetch-botcraft.sh

set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BOTCRAFT_DIR="$ROOT/Botcraft"
BOTCRAFT_URL="https://github.com/adepierre/Botcraft.git"
PIN_FILE="$ROOT/botcraft.lock"
PATCH="$ROOT/BotServer/patches/botcraft-local-changes.patch"

if [ ! -f "$PIN_FILE" ]; then
    echo "error: missing pin file: $PIN_FILE" >&2
    exit 1
fi
BOTCRAFT_COMMIT=$(tr -d '[:space:]' < "$PIN_FILE")
if [ -z "$BOTCRAFT_COMMIT" ]; then
    echo "error: $PIN_FILE is empty" >&2
    exit 1
fi
if [ ! -f "$PATCH" ]; then
    echo "error: missing patch file: $PATCH" >&2
    exit 1
fi

ensure_asio() {
    if [ ! -f "$BOTCRAFT_DIR/3rdparty/asio/asio/include/asio.hpp" ]; then
        git -C "$BOTCRAFT_DIR" submodule update --init --depth 1 -- 3rdparty/asio
    fi
}

if [ ! -f "$BOTCRAFT_DIR/botcraft/src/Network/Authentifier.cpp" ]; then
    echo "Fetching Botcraft $BOTCRAFT_COMMIT ..."
    rm -rf "$BOTCRAFT_DIR"
    mkdir -p "$BOTCRAFT_DIR"
    git -C "$BOTCRAFT_DIR" init -q
    git -C "$BOTCRAFT_DIR" remote add origin "$BOTCRAFT_URL"
    git -C "$BOTCRAFT_DIR" fetch -q --depth 1 origin "$BOTCRAFT_COMMIT"
    git -C "$BOTCRAFT_DIR" checkout -q FETCH_HEAD
    # Asio is the only dependency BotServer needs from Botcraft's submodules.
    # Botcraft's CMake fetches OpenSSL or zlib submodules only when the system
    # libraries are missing.
    ensure_asio
else
    echo "Botcraft sources already present in $BOTCRAFT_DIR"
    if [ -e "$BOTCRAFT_DIR/.git" ]; then
        HEAD_COMMIT=$(git -C "$BOTCRAFT_DIR" rev-parse HEAD 2>/dev/null || true)
        if [ "$HEAD_COMMIT" != "$BOTCRAFT_COMMIT" ]; then
            echo "error: $BOTCRAFT_DIR is at ${HEAD_COMMIT:-an unknown commit}, expected $BOTCRAFT_COMMIT." >&2
            echo "Move it away, then run this script again." >&2
            exit 1
        fi
    fi
    ensure_asio
fi

if git -C "$BOTCRAFT_DIR" apply --reverse --check "$PATCH" >/dev/null 2>&1; then
    echo "AFKeeper's Botcraft patch is already applied."
elif git -C "$BOTCRAFT_DIR" apply --check "$PATCH" >/dev/null 2>&1; then
    git -C "$BOTCRAFT_DIR" apply "$PATCH"
    echo "Applied AFKeeper's Botcraft patch."
else
    echo "error: $BOTCRAFT_DIR is not the pinned Botcraft checkout or has conflicting changes." >&2
    echo "Move it away, then run this script again." >&2
    exit 1
fi

echo "Botcraft is ready in $BOTCRAFT_DIR"
