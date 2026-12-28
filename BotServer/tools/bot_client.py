#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Minimal BotServer manager client.

Connects to the local BotServer, prints the sync message (running bots and
their status) and then streams events. Requires the `websockets` package:

    pip install websockets
"""

import argparse
import asyncio
import json
import os
from urllib.parse import quote

import websockets


def format_pos(position):
    if not position:
        return "-"
    return "({:.1f}, {:.1f}, {:.1f})".format(*position)


def print_bot(bot):
    print(
        "- {id:<12} {kind:<10} {state:<12} health={health:<4} pos={pos:<22} name={name}".format(
            id=bot.get("bot_id") or "?",
            kind=bot.get("kind") or "?",
            state=bot.get("state") or "?",
            # Null until the bot has joined.
            health="-" if bot.get("health") is None else bot["health"],
            pos=format_pos(bot.get("pos")),
            name=bot.get("name") or "",
        )
    )


def print_event(message):
    kind = message.get("type", "?")
    bot_id = message.get("bot_id", "?")
    data = message.get("data", {})

    if kind == "event.status":
        line = "[status] {bot} {state} health={health} pos={pos}".format(
            bot=bot_id,
            state=data.get("state"),
            health=data.get("health"),
            pos=format_pos(data.get("pos")),
        )
        if data.get("following"):
            line += " following"
        if data.get("error"):
            line += " error={!r}".format(data["error"])
        print(line)
    elif kind == "event.chat":
        sender = data.get("sender") or "server"
        print("[chat] {bot} <{sender}> {message}".format(
            bot=bot_id, sender=sender, message=data.get("message")))
    elif kind == "event.kicked":
        print("[kicked] {bot} {reason}".format(bot=bot_id, reason=data.get("reason")))
    else:
        print(json.dumps(message))


async def run(args):
    url = args.url
    if args.token:
        url += ("&" if "?" in url else "?") + "token=" + quote(args.token, safe="")

    async with websockets.connect(url, ping_interval=20, ping_timeout=20) as socket:
        sync = json.loads(await socket.recv())
        bots = sync.get("bots", [])
        print("Connected, protocol {}: {} bot(s)".format(
            sync.get("protocol_version", "?"), len(bots)))
        for bot in bots:
            print_bot(bot)

        if args.once:
            return

        if args.send:
            await socket.send(args.send)
            # Status events may arrive before the command reply.
            while True:
                raw = await socket.recv()
                message = json.loads(raw)
                if "reply_to" in message or "ok" in message:
                    print("reply:", raw)
                    break
                print_event(message)

        async for raw in socket:
            try:
                print_event(json.loads(raw))
            except json.JSONDecodeError:
                print("[raw]", raw)


def main():
    parser = argparse.ArgumentParser(description="Connect to BotServer and show bot info")
    parser.add_argument("--url", default="ws://127.0.0.1:8765",
                        help="BotServer WebSocket URL")
    parser.add_argument("--token", default=os.environ.get("BOTSERVER_TOKEN", ""),
                        help="Shared token (or BOTSERVER_TOKEN)")
    parser.add_argument("--send", default="",
                        help="JSON command to send after connecting, e.g. '{\"id\":\"c1\",\"type\":\"bot.stop\",\"bot_id\":\"b1\"}'")
    parser.add_argument("--once", action="store_true",
                        help="Print the sync message and exit")
    args = parser.parse_args()

    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
