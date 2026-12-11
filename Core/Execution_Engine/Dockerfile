FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 EXECUTION_DB_PATH=/data/execution.sqlite3
WORKDIR /app
RUN find /etc/apt \( -name '*.list' -o -name '*.sources' \) -exec sed -i \
        -e 's|http://deb.debian.org|https://deb.debian.org|g' \
        -e 's|http://security.debian.org|https://security.debian.org|g' {} + \
    && apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml ./
COPY execution_engine ./execution_engine
RUN pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home algot && mkdir /data && chown 10001:10001 /data
USER 10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=3).close()"
CMD ["uvicorn", "execution_engine.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
