# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Run the API with uvicorn, optionally with TLS.

    python -m backend --port 8000
    python -m backend --tls-cert certs/fullchain.pem --tls-key certs/privkey.pem
"""

from __future__ import annotations

import argparse
from pathlib import Path

from .config import ConfigError, load_config
from .main import create_app


def main() -> int:
    parser = argparse.ArgumentParser(description="AFKeeper backend")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--tls-cert", default=None, help="PEM certificate chain")
    parser.add_argument("--tls-key", default=None, help="PEM private key")
    parser.add_argument("--env-file", default=".env", help="dotenv file to load")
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
