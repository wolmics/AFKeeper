# syntax=docker/dockerfile:1
# Build BotServer (C++ bot server) with Botcraft on Linux.
# The build context is the repository root; deploy/docker-compose.yml calls it.
# Botcraft downloads the Minecraft client jar for the chosen game version during
# the CMake configure step, so the build needs network access.

# Pinned base image digest for debian:bookworm-slim.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS build

ARG BOTCRAFT_GAME_VERSION=26.2

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential cmake ca-certificates libssl-dev zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY Botcraft ./Botcraft
COPY BotServer ./BotServer

RUN cmake -S BotServer -B /build \
      -DCMAKE_BUILD_TYPE=Release \
      -DBOTCRAFT_GAME_VERSION=${BOTCRAFT_GAME_VERSION} \
      -DBOTCRAFT_OUTPUT_DIR=/src/Botcraft \
 && cmake --build /build --parallel "$(nproc)" --target BotServer

# Pinned base image digest for debian:bookworm-slim.
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c AS runtime

# openssl generates the self-signed BotServer certificate on first start.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libssl3 zlib1g openssl \
 && rm -rf /var/lib/apt/lists/*

# Botcraft resolves Assets/ and botcraft_cached_credentials.json against the
# working directory, so keep the binaries, assets and login cache under /app
# and mount a volume there.
WORKDIR /app
COPY --from=build /build/bin/ /app/bin/
COPY --from=build /src/Botcraft/bin/Assets/ /app/Assets/
# GPLv3 and third-party notices travel with the binaries in the image.
COPY LICENSE NOTICE /usr/share/doc/afkeeper/
COPY deploy/gen-botserver-certs.sh /usr/local/bin/gen-botserver-certs.sh
COPY BotServer/docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/gen-botserver-certs.sh /app/docker-entrypoint.sh
ENV LD_LIBRARY_PATH=/app/bin

EXPOSE 8765
VOLUME ["/app"]

# Always starts with --tls-cert/--tls-key, so the manager speaks wss://.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
