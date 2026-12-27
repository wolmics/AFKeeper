#!/bin/sh
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
# Container entrypoint for BotServer: always start with wss:// (TLS) enabled.
#
# The first start creates a private CA and server certificate in /certs
# (overridable with BOTSERVER_CERT_DIR). The backend container mounts the same
# volume read-only and trusts /certs/ca.crt.
#
# To use your own certificates, mount them into /certs as:
#   server.crt  (full chain), server.key, ca.crt
# If ca.crt is missing, server.crt is used as the trust anchor (fine for a
# self-signed certificate).
set -eu

CERT_DIR="${BOTSERVER_CERT_DIR:-/certs}"
CERT="$CERT_DIR/server.crt"
KEY="$CERT_DIR/server.key"
CA="$CERT_DIR/ca.crt"

if [ ! -s "$CERT" ] || [ ! -s "$KEY" ]; then
    echo "BotServer: no certificate in $CERT_DIR; generating one"
    /usr/local/bin/gen-botserver-certs.sh "$CERT_DIR"
fi

if [ ! -s "$CA" ]; then
    echo "BotServer: $CA is missing; trusting $CERT instead"
    cp "$CERT" "$CA"
fi

chmod 644 "$CERT" "$CA" 2>/dev/null || true
chmod 600 "$KEY" 2>/dev/null || true

exec /app/bin/BotServer --tls-cert "$CERT" --tls-key "$KEY" "$@"
