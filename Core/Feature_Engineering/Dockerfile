FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FEATURE_CACHE_PATH=/tmp/algot-features.sqlite3
WORKDIR /app
# The base image's apt sources default to plain http://, and this cluster's
# egress only permits outbound 443, not 80 (confirmed by a live probe: TLS
# to deb.debian.org on 443 succeeds, the same IP on 80 times out) -- so
# rewrite to https:// first, covering either the classic sources.list or the
# deb822 sources.list.d/*.sources layout, whichever this base image ships.
RUN find /etc/apt \( -name '*.list' -o -name '*.sources' \) -exec sed -i \
        -e 's|http://deb.debian.org|https://deb.debian.org|g' \
        -e 's|http://security.debian.org|https://security.debian.org|g' \
        -e 's|http://snapshot.debian.org|https://snapshot.debian.org|g' {} + \
    && apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml ./
COPY feature_engineering ./feature_engineering
RUN pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home algot
USER 10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=3).close()"
EXPOSE 8080
CMD ["uvicorn", "feature_engineering.api:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
