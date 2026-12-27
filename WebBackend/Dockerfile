# Website backend + bundled website. Build context: WebBackend/.
# Pinned base image digest for python:3.12-slim.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY backend ./backend
COPY web ./web

EXPOSE 8000
VOLUME ["/data"]

CMD ["python", "-m", "backend"]
