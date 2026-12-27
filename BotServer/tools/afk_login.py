#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Sign in with a Microsoft account from Python, then run an AFK bot on BotServer.

This does the same OAuth device-code flow Botcraft's Authentifier does,
but in this script, so the "open this URL and enter this code" prompt shows
up in your terminal instead of the server's console. The resulting Minecraft
access token is sent in `bot.start` as `{"token": "..."}`, which the server
passes to Botcraft's ConnectMinecraftToken().

Usage (start the server first, see README):

    pip install websockets
    python BotServer/tools/afk_login.py --manager-token secret

The first run asks you to open https://microsoft.com/link once. Tokens are
cached in tools/msa_account.json (git-ignored) and refreshed automatically.
Use --relogin to ignore the cache and sign in again.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import websockets

# Public client id of the Botcraft app registration. Device-code flow needs a
# public client, so reusing it from here is no different from running Botcraft.
CLIENT_ID = "a0ad834d-e78a-4881-87f6-390aa0f4b283"
SCOPE = "XboxLive.signin offline_access"

DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
MSA_TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
MSA_REFRESH_URL = "https://login.live.com/oauth20_token.srf"
XBL_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
MC_LOGIN_URL = "https://api.minecraftservices.com/authentication/login_with_xbox"
MC_PROFILE_URL = "https://api.minecraftservices.com/minecraft/profile"

XSTS_ERRORS = {
    2148916233: "this Microsoft account has no Xbox profile; create one at https://xbox.com",
    2148916235: "Xbox Live is not available in this account's country",
    2148916236: "this account needs adult verification",
    2148916237: "this account needs adult verification",
    2148916238: "this is a child account; add it to a Microsoft family first",
}

CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "msa_account.json")


class AuthError(RuntimeError):
    pass


def _request(url, body, content_type, headers=None, method="POST"):
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": content_type, "Accept": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode(errors="replace")
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"raw": raw}
    except urllib.error.URLError as error:
        raise AuthError(f"cannot reach {url}: {error.reason}") from error


def post_form(url, fields):
    return _request(url, urllib.parse.urlencode(fields).encode(), "application/x-www-form-urlencoded")


def post_json(url, payload):
    return _request(url, json.dumps(payload).encode(), "application/json")


def get_json(url, bearer):
    return _request(url, None, "application/json", {"Authorization": "Bearer " + bearer}, method="GET")


def device_code_login():
    """Run the interactive device-code flow and return the MSA token response."""
    status, data = post_form(DEVICE_CODE_URL, {"client_id": CLIENT_ID, "scope": SCOPE})
    if status != 200:
        raise AuthError(f"device code request failed ({status}): {data}")

    print()
    print("  " + data.get("message", "Open the URL shown in your browser and enter the code."))
    print()

    interval = int(data.get("interval", 5))
    deadline = time.time() + int(data.get("expires_in", 900))

    while time.time() < deadline:
        time.sleep(interval)
        status, token = post_form(MSA_TOKEN_URL, {
            "client_id": CLIENT_ID,
            "scope": SCOPE,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": data["device_code"],
        })
        if status == 200:
            return token

        error = token.get("error", "")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        raise AuthError(f"sign-in failed: {error}: {token.get('error_description', '')}")

    raise AuthError("sign-in timed out, run the script again for a fresh code")


def refresh_msa(refresh_token):
    status, token = post_form(MSA_REFRESH_URL, {
        "client_id": CLIENT_ID,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
        "redirect_uri": "https://login.microsoftonline.com/common/oauth2/nativeclient",
    })
    return token if status == 200 and token.get("access_token") else None


def msa_to_minecraft(msa_token):
    """Exchange a Microsoft access token for a Minecraft access token."""
    status, data = post_json(XBL_URL, {
        "Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com", "RpsTicket": "d=" + msa_token},
        "RelyingParty": "http://auth.xboxlive.com",
        "TokenType": "JWT",
    })
    if status != 200 or "Token" not in data:
        raise AuthError(f"Xbox Live authentication failed ({status}): {data}")

    status, data = post_json(XSTS_URL, {
        "Properties": {"SandboxId": "RETAIL", "UserTokens": [data["Token"]]},
        "RelyingParty": "rp://api.minecraftservices.com/",
        "TokenType": "JWT",
    })
    if status == 401:
        xerr = data.get("XErr")
        raise AuthError("XSTS authorization failed: " + XSTS_ERRORS.get(xerr, str(data)))
    if status != 200 or "Token" not in data:
        raise AuthError(f"XSTS authorization failed ({status}): {data}")

    user_hash = data["DisplayClaims"]["xui"][0]["uhs"]
    status, data = post_json(MC_LOGIN_URL, {"identityToken": f"XBL3.0 x={user_hash};{data['Token']}"})
    if status != 200 or "access_token" not in data:
        raise AuthError(f"Minecraft login failed ({status}): {data}")

    return data["access_token"], int(data.get("expires_in", 86400))


def load_cache(path):
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return {}


def save_cache(path, cache):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(cache, file, indent=2)


def get_minecraft_token(cache_path, relogin):
    """Return (minecraft access token, player name) using cache, refresh or sign-in."""
    cache = {} if relogin else load_cache(cache_path)

    if cache.get("mc_token") and cache.get("mc_expires_at", 0) > time.time() + 300:
        print(f"Using cached Minecraft token for {cache.get('name', 'unknown')}.")
        return cache["mc_token"], cache.get("name")

    msa_token = None
    if cache.get("refresh_token"):
        print("Refreshing Microsoft token...")
        refreshed = refresh_msa(cache["refresh_token"])
        if refreshed:
            msa_token = refreshed["access_token"]
            cache["refresh_token"] = refreshed.get("refresh_token", cache["refresh_token"])

    if msa_token is None:
        signed_in = device_code_login()
        msa_token = signed_in["access_token"]
        cache["refresh_token"] = signed_in["refresh_token"]

    print("Exchanging for a Minecraft token...")
    mc_token, expires_in = msa_to_minecraft(msa_token)

    status, profile = get_json(MC_PROFILE_URL, mc_token)
    if status != 200 or "name" not in profile:
        raise AuthError(
            f"this account cannot play Minecraft ({status}): {profile.get('errorMessage', profile)}"
        )

    cache.update({
        "mc_token": mc_token,
        "mc_expires_at": int(time.time()) + expires_in,
        "refresh_token": cache["refresh_token"],
        "name": profile["name"],
        "uuid": profile.get("id", ""),
    })
    save_cache(cache_path, cache)
    print(f"Signed in as {profile['name']}.")
    return mc_token, profile["name"]


def websocket_url(base, token):
    if not token:
        return base
    separator = "&" if "?" in base else "?"
    return base + separator + urllib.parse.urlencode({"token": token})


async def run_bot(args, mc_token, name):
    bot_id = args.bot_id or "afk-" + (name or "bot").lower()
    uri = websocket_url(args.url, args.manager_token)

    async with websockets.connect(uri, max_size=4 * 1024 * 1024) as ws:
        print(f"Connected to {args.url}")

        while True:
            message = json.loads(await ws.recv())
            if message.get("type") == "sync":
                print(f"Server has {len(message.get('bots', []))} bot(s): "
                      f"{[b.get('bot_id') for b in message.get('bots', [])]}")
                break

        request = {
            "id": "start-1",
            "type": "bot.start",
            "bot_id": bot_id,
            "data": {
                "kind": "CONNECTION",
                "host": args.host,
                "port": args.port,
                "auth": {"token": mc_token},
            },
        }
        await ws.send(json.dumps(request))

        connected_at = None
        announced = False
        started_at = time.time()

        try:
            while True:
                try:
                    message = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
                except asyncio.TimeoutError:
                    message = None

                if message is not None:
                    if message.get("reply_to") == "start-1":
                        if not message.get("ok"):
                            raise SystemExit(f"bot.start failed: {message.get('error')}")
                        print(f"Server accepted bot '{bot_id}', waiting for it to join...")

                    elif message.get("type") == "event.status":
                        data = message["data"]
                        if data.get("state") == "connected":
                            if connected_at is None:
                                connected_at = time.time()
                            # The first status is sent before the world state is
                            # populated (health 0, no position); wait for one
                            # with real values so the line is not misleading.
                            if not announced and (data.get("pos") or time.time() - connected_at > 10):
                                announced = True
                                print(f"Joined {args.host}:{args.port} as {data.get('name')} "
                                      f"(health {data.get('health')}, pos {data.get('pos')})")
                                print("AFK, press Ctrl+C to stop." if not args.seconds else
                                      f"AFK for {args.seconds}s.")
                        else:
                            detail = data.get("error") or "no error reported"
                            print(f"State: {data.get('state')} ({detail})")
                            if data.get("state") == "reconnecting" and time.time() - started_at > 120:
                                raise SystemExit("bot failed to connect, giving up")

                    elif message.get("type") == "event.kicked":
                        print(f"Kicked: {message['data'].get('reason')}")

                if connected_at is not None and args.seconds and time.time() - connected_at >= args.seconds:
                    break
                if not args.seconds and connected_at is not None and time.time() - started_at > 86400:
                    break

        except (KeyboardInterrupt, asyncio.CancelledError):
            pass

        finally:
            try:
                await ws.send(json.dumps({"id": "stop-1", "type": "bot.stop", "bot_id": bot_id}))
                print("Stopping bot...")
            except BaseException:
                pass


def main():
    parser = argparse.ArgumentParser(description="Log in with Microsoft and run an AFK bot on BotServer.")
    parser.add_argument("--url", default="ws://127.0.0.1:8765", help="BotServer WebSocket URL")
    parser.add_argument("--manager-token", default=os.environ.get("BOTSERVER_TOKEN", ""),
                        help="server --token value, if one was set")
    parser.add_argument("--host", default="mc.example.com")
    parser.add_argument("--port", type=int, default=25567)
    parser.add_argument("--bot-id", default="", help="bot_id on the server (default: afk-<player>)")
    parser.add_argument("--seconds", type=int, default=60,
                        help="stay connected this long after joining, 0 = until Ctrl+C")
    parser.add_argument("--cache", default=CACHE_PATH, help="token cache file")
    parser.add_argument("--relogin", action="store_true", help="ignore the cache and sign in again")
    args = parser.parse_args()

    try:
        mc_token, name = get_minecraft_token(args.cache, args.relogin)
        asyncio.run(run_bot(args, mc_token, name))
    except AuthError as error:
        print(f"Login failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
