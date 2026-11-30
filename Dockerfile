# SPDX-License-Identifier: Apache-2.0
#
# AgroDuet API (Tier B) and PWA (Tier C, served as static files) - lab prototype v0.1.0.
#
# STATUS: this file was written for v0.1.0 but the image has NOT yet been built or run:
# no container runtime was available on the development machine (see docs/DEPLOYMENT.md).
# The v0.1.0 tests ran on CPython 3.14.3 (Windows 11); the image uses the same Python minor version and
# installs the exact tested package versions (constraints.txt) plus the IoTO SDK at its tested commit.
# BASE IMAGE pinned by digest (both stages). Digest of python:3.14-slim looked up on 2026-11-30 from Docker
# Hub's public API (https://hub.docker.com/v2/repositories/library/python/tags/3.14-slim, field "digest":
# the multi-architecture OCI image index). On that day the same digest also carried the tags 3.14.10-slim
# and 3.14.10-slim-trixie, i.e. Python 3.14.10 on Debian trixie (the tests ran on 3.14.3). To update, look
# the digest up again (or: docker buildx imagetools inspect python:3.14-slim) and replace it below.
#
# Build:   docker build -t agroduet-api:0.1.0 .
# Run:     docker run --rm -p 127.0.0.1:8000:8000 -v agroduet-data:/data -e AGRODUET_EDGE_TOKEN=<token> agroduet-api:0.1.0
#          (publishes the port on the host's loopback interface only; without AGRODUET_EDGE_TOKEN the edge
#          uploads and the observation listing are closed, see docs/DEPLOYMENT.md)
# Offline: docker run --rm -p 127.0.0.1:8000:8000 -e AGRODUET_OFFLINE=1 agroduet-api:0.1.0
#          (replay dates covered by tests/fixtures only; live cards need network)
# Open:    http://127.0.0.1:8000/   (OpenAPI: /docs and /openapi.json)

# ---- build stage: resolve the runtime dependencies into a virtual environment ----------------
# python:3.14-slim, digest looked up on 2026-11-30 (see the header)
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
# git is needed only to install nostradamus-ioto-sdk from its GitHub repository
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY requirements.txt constraints.txt ./
# Runtime part of requirements.txt = every line above the "# Test" header
# (test- and validation-only packages such as playwright are not installed); versions as tested.
RUN sed -n '1,/^# Test/p' requirements.txt | grep -v '^# Test' > requirements-runtime.txt \
 && python -m venv /opt/venv \
 && /opt/venv/bin/pip install -r requirements-runtime.txt -c constraints.txt

# ---- runtime stage --------------------------------------------------------------------------
# python:3.14-slim, digest looked up on 2026-11-30 (see the header)
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
LABEL org.opencontainers.image.title="AgroDuet API" \
      org.opencontainers.image.description="AgroDuet lab prototype (TRL 4): drought x cereal-disease risk cards, REST API and offline-first PWA" \
      org.opencontainers.image.version="0.1.0" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.vendor="MB Synergius Lab"

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGRODUET_CACHE_DIR=/data/cache \
    AGRODUET_DB_PATH=/data/agroduet.db

# Non-root user; the only writable location is /data (download cache + SQLite store)
RUN groupadd --system --gid 10001 agroduet \
 && useradd --system --uid 10001 --gid agroduet --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin agroduet \
 && mkdir -p /data/cache \
 && chown -R agroduet:agroduet /data

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
# Application code, PWA static files and the committed fixtures (offline fallback for replay
# dates). Files are owned by root and read-only for the service user.
COPY agroduet ./agroduet
COPY pwa ./pwa
COPY tests/fixtures ./tests/fixtures
COPY LICENSE NOTICE ./

USER agroduet
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"]

# One worker: the risk-card cache and the edge rule-state lock are per process (see
# docs/ARCHITECTURE.md); several workers need database-level locking first.
CMD ["uvicorn", "agroduet.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
