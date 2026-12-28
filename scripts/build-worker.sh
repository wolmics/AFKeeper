#!/bin/sh
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
# Build local version workers without Docker:
#
#   sh scripts/build-worker.sh 1.21.4 26.2
#
# Each version ends up in workers/<version>/, the layout WORKER_DIR expects.
# Needs the Botcraft/ checkout, CMake, a C++17 compiler and OpenSSL. CMake
# downloads that version's Minecraft client jar from Mojang for the assets.
# For containers use deploy/build-workers.sh instead.
#
# JOBS sets the number of parallel compile jobs (default 4).
set -eu

[ "$#" -gt 0 ] || { echo "usage: $0 <version>..." >&2; exit 1; }
cd "$(dirname -- "$0")/.."
# Windows CMake needs C:/... instead of /c/...
ROOT="$(pwd -W 2>/dev/null || pwd)"
WORK="$ROOT/workers/.build"
SOURCE="$ROOT/Botcraft"

# An older checkout may lack Botcraft's own asset files, which every version
# needs. Build from a clean export then and leave the checkout alone.
if [ -n "$(git -C Botcraft ls-files --deleted -- Assets 2>/dev/null | head -n 1)" ]; then
    SOURCE="$WORK/botcraft"
    if [ ! -f "$SOURCE/.ready" ]; then
        echo "Botcraft/ lacks some asset files; exporting a clean copy to $SOURCE"
        mkdir -p "$SOURCE"
        git -C Botcraft archive "$(tr -d '[:space:]' < botcraft.lock)" | tar -x -C "$SOURCE"
        git -C "$SOURCE" init -q
        git -C "$SOURCE" apply "$ROOT/BotServer/patches/botcraft-local-changes.patch"
        mkdir -p "$SOURCE/3rdparty/asio/asio"
        cp -R Botcraft/3rdparty/asio/asio/include "$SOURCE/3rdparty/asio/asio/"
        if [ -d Botcraft/3rdparty/zlib/install ]; then
            mkdir -p "$SOURCE/3rdparty/zlib"
            cp -R Botcraft/3rdparty/zlib/install "$SOURCE/3rdparty/zlib/"
        fi
        touch "$SOURCE/.ready"
    fi
fi

for version in "$@"; do
    case "$version" in
        *[!0-9.]*|.*|*.|"") echo "not a Minecraft version: $version" >&2; exit 1 ;;
    esac
    build="workers/.build/$version"
    out="workers/$version"
    echo "Building the worker for Minecraft $version"
    cmake -S BotServer -B "$build" \
        -DCMAKE_BUILD_TYPE=Release \
        -DBOTCRAFT_DIR="$SOURCE" \
        -DBOTCRAFT_GAME_VERSION="$version" \
        -DBOTCRAFT_OUTPUT_DIR="$ROOT/$build/output"
    cmake --build "$build" --config Release --parallel "${JOBS:-4}" --target BotServer
    mkdir -p "$out/bin" "$out/Assets"
    # Visual Studio adds a Release folder; other generators do not.
    from="$build/bin"
    [ ! -d "$from/Release" ] || from="$from/Release"
    cp "$from"/* "$out/bin/"
    cp -R "$build/output/bin/Assets/$version" "$out/Assets/"
    echo "Ready: $out"
done
