#!/bin/sh
set -eu

: "${UNIFIED_DB_PATH:=/data/market_data.duckdb}"
: "${HOST:=0.0.0.0}"
: "${PORT:=8001}"
: "${UVICORN_WORKERS:=1}"

if [ -z "${MARKET_DATA_DB_API_KEYS:-}" ]; then
    echo "FATAL: MARKET_DATA_DB_API_KEYS must be set (comma-separated secret keys)" >&2
    exit 1
fi

mkdir -p "$(dirname "$UNIFIED_DB_PATH")"

# exec replaces this shell as PID 1 so SIGTERM/SIGINT reach uvicorn directly,
# which triggers the FastAPI lifespan shutdown hook (flush + close the db)
# instead of being swallowed by an intermediate shell process.
exec uvicorn server.unified_app:app \
    --host "$HOST" \
    --port "$PORT" \
    --workers "$UVICORN_WORKERS" \
    --no-access-log \
    --timeout-graceful-shutdown 30
