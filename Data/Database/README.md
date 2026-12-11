# Unified market data database

AlgoT stores all market observations and operational metadata in one DuckDB file. The Oracle service uses `/data/unified/market_data.duckdb` on the protected 80 GiB block volume. Live ingestion, historical backfills, monitoring, and the weekly backup job use the private `market-data-db-unified:8001` Service.

The API is in `server/unified_app.py`; the storage engine is in `market_data_db/unified.py`. Writes append every observation. Reads support exact or canonical deduplication, date bounds, and point-in-time cutoffs. Timestamp values are stored as UTC epoch nanoseconds to preserve trade and quote precision.

## Local development

```sh
cp .env.example .env
# Set MARKET_DATA_DB_API_KEYS in .env
docker compose up --build
```

The local service binds `127.0.0.1:8001` and uses the `algot_market_data_unified` Docker volume. It is separate from Oracle.

Run unit tests from this directory with `.venv/bin/python -m pytest tests --ignore=tests/integration -q`. Run the on-cluster client contract with `deployment/scripts/run-database-integration-tests.sh` from the repository root.

## Oracle operations

`deployment/scripts/deploy-data-platform.sh` renders and applies `kubernetes/database/unified-*.yaml`. The unified StatefulSet checks the migration verification marker before starting. The PVC retains its historical resource name `market-data-db-data`; it now holds only the unified database and its local backups. The PV reclaim policy is `Retain`.

The weekly backup CronJob runs Sunday at 02:45 UTC. It requests a checkpointed snapshot from the API, uploads it under `database/unified/` in OCI Object Storage, verifies remote size, and prunes local copies only after verification. The pre-cleanup backup restore drill and migration evidence are recorded in [UNIFIED_DB.md](UNIFIED_DB.md).
