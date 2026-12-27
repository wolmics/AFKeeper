#!/bin/sh
# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only
# Generate a private CA and a server certificate for BotServer wss://.
#
#   ./gen-botserver-certs.sh [output-dir]     (default: ./certs)
#
# Writes three files:
#   ca.crt      certificate the backend trusts (BOTSERVER_CA_FILE)
#   server.crt  certificate BotServer serves (--tls-cert)
#   server.key  private key (--tls-key), kept mode 600
#
# The certificate is valid for the names the backend uses: "botserver" (the
# Docker Compose service name), "localhost" and 127.0.0.1. If you connect with
# another host name, pass it as EXTRA_SAN=DNS:my-host.
set -eu

# Git Bash on Windows rewrites arguments that start with "/" (such as the
# openssl -subj value). Disable that; the variables are ignored on Linux.
MSYS_NO_PATHCONV=1
MSYS2_ARG_CONV_EXCL='*'
export MSYS_NO_PATHCONV MSYS2_ARG_CONV_EXCL

DIR="${1:-certs}"
EXTRA_SAN="${EXTRA_SAN:-}"

if [ -s "$DIR/server.crt" ] && [ -s "$DIR/server.key" ]; then
    echo "Certificates already exist in $DIR; keeping them."
    exit 0
fi

command -v openssl >/dev/null 2>&1 || {
    echo "openssl is needed to create the BotServer certificate." >&2
    exit 1
}

mkdir -p "$DIR"
chmod 755 "$DIR"

SAN="DNS:botserver,DNS:localhost,IP:127.0.0.1"
if [ -n "$EXTRA_SAN" ]; then
    SAN="$SAN,$EXTRA_SAN"
fi

TMP_CA_KEY="$DIR/.ca.key"
TMP_CSR="$DIR/.server.csr"
TMP_EXT="$DIR/.server.ext"
TMP_CA_SRL="$DIR/.ca.srl"

cleanup() {
    rm -f "$TMP_CA_KEY" "$TMP_CSR" "$TMP_EXT" "$TMP_CA_SRL" "$DIR/ca.srl"
}
trap cleanup EXIT

(
    umask 077

    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
        -keyout "$TMP_CA_KEY" -out "$DIR/ca.crt" \
        -subj "/CN=BotServer private CA" \
        -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null

    openssl req -newkey rsa:2048 -nodes \
        -keyout "$DIR/server.key" -out "$TMP_CSR" \
        -subj "/CN=botserver" 2>/dev/null

    cat > "$TMP_EXT" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=$SAN
EOF

    openssl x509 -req -in "$TMP_CSR" -days 825 \
        -CA "$DIR/ca.crt" -CAkey "$TMP_CA_KEY" -CAcreateserial \
        -out "$DIR/server.crt" -extfile "$TMP_EXT" 2>/dev/null
)

chmod 600 "$DIR/server.key"
chmod 644 "$DIR/server.crt" "$DIR/ca.crt"
echo "Created BotServer TLS files in $DIR:"
echo "  $DIR/ca.crt      (trust this in the backend: BOTSERVER_CA_FILE)"
echo "  $DIR/server.crt  (BotServer --tls-cert)"
echo "  $DIR/server.key  (BotServer --tls-key)"
