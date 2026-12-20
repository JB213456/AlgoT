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
#                            CVE-2026-124709  OpenSSL QUIC stream handling memory leak DoS
#   libc-bin/libc6           CVE-2026-136270  glibc privilege escalation via OUTPUT_CHARSET
#   passwd                   CVE-2026-150246  shadow-utils LPE via AccountsService symlink race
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

# ---- builder: build a wheel + resolve deps in an isolated layer -----------------
FROM base AS builder
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential=12.12 \
    && rm -rf /var/lib/apt/lists/*
COPY constraints.lock ./
COPY pyproject.toml ./
COPY market_data_db ./market_data_db
COPY server ./server
RUN pip wheel --constraint constraints.lock --wheel-dir /wheels ".[server]"

# ---- runtime: minimal image, non-root, read-only-friendly -----------------------
FROM base AS runtime

RUN groupadd --system --gid 10001 algotdb \
    && useradd --system --uid 10001 --gid algotdb --home-dir /home/algotdb --create-home algotdb

WORKDIR /app
COPY --from=builder /wheels /wheels
RUN pip install --no-index --find-links=/wheels 'market-data-db[server]==0.1.0' \
    && rm -rf /wheels

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY scripts /app/scripts
RUN chmod +x /usr/local/bin/entrypoint.sh

ENV UNIFIED_DB_PATH=/data/market_data.duckdb \
    HOST=0.0.0.0 \
    PORT=8001

RUN mkdir -p /data && chown -R algotdb:algotdb /data /app
VOLUME ["/data"]

USER 10001:10001
EXPOSE 8001

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8001')+'/health',timeout=3)"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
