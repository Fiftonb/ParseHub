# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM node:24.22.3-bookworm-slim AS node

FROM python:3.12.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/cache

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && ffmpeg -version >/dev/null \
    && ffprobe -version >/dev/null \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/node

RUN node --version

WORKDIR /app

COPY pyproject.toml uv.lock LICENSE README.md README.en.md ./

RUN uv sync --frozen --no-dev --no-install-project --no-cache

COPY src ./src

RUN groupadd --gid 10001 parsehub \
    && useradd --uid 10001 --gid parsehub --home-dir /tmp --no-create-home parsehub \
    && mkdir -p /data/imports /run/parsehub/session \
    && chown -R parsehub:parsehub /data/imports /run/parsehub

ENV PATH="/app/.venv/bin:${PATH}"

USER parsehub

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import json,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=3)); raise SystemExit(0 if d.get('status') == 'ok' else 1)"]

ENTRYPOINT ["python", "-m", "parsehub.import_api"]
