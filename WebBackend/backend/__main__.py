# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Run the API with uvicorn, optionally with TLS.

    python -m backend --port 8000
    python -m backend --tls-cert certs/fullchain.pem --tls-key certs/privkey.pem
    python -m backend --env-file live.env --admin-link
"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import audit, plans, user_tokens, users
from .config import Config, ConfigError, load_config
from .db import Database
from .errors import ServiceError
from .main import create_app


def _print_admin_link(config: Config, wanted: str) -> int:
    """For whoever runs the server: first admin, lost password, old users."""
    db = Database(config.db_path)
    db.init()
    found = users.find_users(db, wanted)
    if not found and not wanted:
        found = [
            users.create_invited_user(
                db, username=None, display_name="Admin", limits=plans.ADMIN_LIMITS
            )
        ]
    if len(found) != 1:
        print(f"No user matches {wanted!r}." if not found else "Say which user you mean:")
        for user in found:
            print(f"  {user.id}  {user.username or '(no user name)'}  {user.display_name}")
        return 1
    try:
        token, _ = user_tokens.create_admin_link(db, config, found[0])
    except ServiceError as error:
        print(f"Could not create the link: {error}")
        return 1
    audit.record(
        db, actor=None, action="admin.link", target=found[0], detail={"from": "command line"}
    )
    base = (config.frontend_url or config.public_url).rstrip("/")
    print(
        f"Admin link for {found[0].display_name}, works once within "
        f"{config.invite_ttl_hours} hours:\n{base}/?invite={token}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AFKeeper backend")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--tls-cert", default=None, help="PEM certificate chain")
    parser.add_argument("--tls-key", default=None, help="PEM private key")
    parser.add_argument("--env-file", default=".env", help="dotenv file to load")
    parser.add_argument(
        "--admin-link", nargs="?", const="", metavar="USER",
        help="print a one-time link that makes USER (name or id) an admin with "
        "their own user name and password, then exit",
    )
    args = parser.parse_args()

    try:
        from dotenv import load_dotenv

        if args.env_file and Path(args.env_file).is_file():
            load_dotenv(args.env_file, override=False)
    except ImportError:
        pass

    try:
        config = load_config()
    except ConfigError as error:
        print("Configuration error:\n" + str(error))
        return 2

    if args.admin_link is not None:
        return _print_admin_link(config, args.admin_link)

    import uvicorn

    uvicorn.run(
        create_app(config),
        host=args.host or config.host,
        port=args.port or config.port,
        log_level=config.log_level,
        ssl_certfile=args.tls_cert or config.tls_certfile,
        ssl_keyfile=args.tls_key or config.tls_keyfile,
        proxy_headers=True,
        forwarded_allow_ips=config.forwarded_allow_ips,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
