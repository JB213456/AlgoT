# Single image for the AlgoT data-ingestion platform: continuous live
# ingestion (Alpaca) as the container's main process, plus the
# `market-backfill` CLI (Alpaca + London Strategic Edge) for on-demand
# historical backfills via `docker compose exec`.
#
# Deliberately does NOT contain the market_data_db package or server --
# that's a separately built/deployed image (see ../Database). This image
# talks to it only over HTTP (MARKET_DATA_DB_URL), so it stays independently
# deployable and has none of that service's heavier dependencies
# (duckdb/pyarrow/sqlalchemy).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Security patches that the pinned base digest does not yet carry. The
# release gate in deployment/scripts/build-arm64-images.sh fails the build on
# any HIGH/CRITICAL CVE that has a fix available, so each pin below exists to
# clear a specific finding and must be bumped when a newer fix is published:
#
#   libzstd1                 CVE-2026-124851  uninitialised-buffer information disclosure
#   libssl3t64/openssl-*     CVE-2026-107494  OpenSSL QUIC unbounded frame queueing DoS
#                            CVE-2026-124709  OpenSSL QUIC stream-handling memory leak
#   libc-bin/libc6           CVE-2026-136270  glibc privilege escalation in AT_SECURE
#                                              programs via OUTPUT_CHARSET
#   passwd                   CVE-2026-150246  shadow-utils prefix symlink race via
#                                              AccountsService
#
# Applied in `base` so the builder and runtime stages share one patched layer.
#
# The base image's apt sources default to plain http://, and this cluster's
# egress only permits outbound 443, not 80 (confirmed by a live probe: TLS
# to deb.debian.org on 443 succeeds, the same IP on 80 times out) -- so
# rewrite to https:// first, covering either the classic sources.list or the
# deb822 sources.list.d/*.sources layout, whichever this base image ships.
RUN find /etc/apt \( -name '*.list' -o -name '*.sources' \) -exec sed -i \
        -e 's|http://deb.debian.org|https://deb.debian.org|g' \
        -e 's|http://security.debian.org|https://security.debian.org|g' \
        -e 's|http://snapshot.debian.org|https://snapshot.debian.org|g' {} + \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        libzstd1=1.5.7+dfsg-1+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1 \
        libc-bin=2.41-12+deb13u6 \
        libc6=2.41-12+deb13u6 \
        passwd=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

# ---- builder: build wheels for all three local packages in one isolated layer ----
FROM base AS builder
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential=12.12 \
    && rm -rf /var/lib/apt/lists/*

COPY constraints.lock /build/constraints.lock
COPY Live/live_ingestion ./live_ingestion
COPY Live/pyproject.toml ./live_pyproject.toml
COPY Backfill/backfill_engine ./backfill_engine
COPY Backfill/pyproject.toml ./backfill_pyproject.toml
COPY ingestion_runtime ./ingestion_runtime
COPY pyproject.toml ./runtime_pyproject.toml

# Each sub-project keeps its own pyproject.toml at its own root for local
# dev (`pip install -e .` inside Live/ or Backfill/ unchanged); for the
# image build we stage each one under the name its own file expects.
RUN mkdir -p /build/live_src /build/backfill_src /build/runtime_src \
    && cp -r live_ingestion /build/live_src/live_ingestion \
    && cp live_pyproject.toml /build/live_src/pyproject.toml \
    && cp -r backfill_engine /build/backfill_src/backfill_engine \
    && cp backfill_pyproject.toml /build/backfill_src/pyproject.toml \
    && cp -r ingestion_runtime /build/runtime_src/ingestion_runtime \
    && cp runtime_pyproject.toml /build/runtime_src/pyproject.toml

RUN pip wheel --constraint /build/constraints.lock --wheel-dir /wheels /build/live_src \
    && pip wheel --constraint /build/constraints.lock --wheel-dir /wheels /build/backfill_src \
    && pip wheel --constraint /build/constraints.lock --wheel-dir /wheels --find-links=/wheels /build/runtime_src

# ---- runtime: minimal image, non-root ---------------------------------------------
FROM base AS runtime

RUN groupadd --system --gid 10002 algoting \
    && useradd --system --uid 10002 --gid algoting --home-dir /home/algoting --create-home algoting

WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-index --find-links=/wheels \
        live-ingestion==0.1.0 backfill-engine==0.1.0 ingestion-runtime==0.1.0 \
    && rm -rf /wheels

ENV LOG_LEVEL=INFO \
    LIVE_HEARTBEAT_PATH=/tmp/live_ingestion_heartbeat \
    BACKFILL_DB_PATH=/data/backfill_coverage/market_data.sqlite3

RUN mkdir -p /data/backfill_coverage && chown -R algoting:algoting /data /home/algoting
VOLUME ["/data"]

USER 10002:10002

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "ingestion_runtime.healthcheck"]

ENTRYPOINT ["python", "-m", "ingestion_runtime.live_runner"]
