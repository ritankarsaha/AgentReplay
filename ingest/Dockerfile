# Digest-pinned (index digest, multi-arch); Dependabot (docker ecosystem) bumps tag+digest together.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS base

WORKDIR /app

# Build deps only needed transiently for asyncpg/etc wheels on slim images.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Build context is the monorepo root (see fly.toml: dockerfile points here,
# context is repo root) — ingest/app/testgen.py imports agentreplay.testgen.*
# directly at runtime, so the SDK package has to ship in this image too, not
# just ingest/'s own code.
COPY pyproject.toml LICENSE NOTICE README.md ./
COPY agentreplay ./agentreplay
RUN pip install --no-cache-dir .

COPY ingest/pyproject.toml ./ingest/pyproject.toml
COPY ingest/app ./ingest/app
COPY ingest/migrations ./ingest/migrations
COPY ingest/alembic.ini ./ingest/alembic.ini
RUN pip install --no-cache-dir ./ingest

RUN useradd --create-home --uid 1000 appuser
USER appuser

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
