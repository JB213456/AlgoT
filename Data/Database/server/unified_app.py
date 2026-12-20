"""HTTP API for the unified market data store."""
from __future__ import annotations

import json
import os
import re
import shutil
import anyio.to_thread
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg2.errors
import psycopg2.pool
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from market_data_db.schema import Dataset, get_spec
from market_data_db.unified import UnifiedDBConfig, UnifiedMarketDataDB
from market_data_db.postgres_backend import PostgresDBConfig, PostgresMarketDataDB

from .auth import require_api_key


_db: UnifiedMarketDataDB | PostgresMarketDataDB | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _db
    if not os.environ.get("MARKET_DATA_DB_API_KEYS"):
        raise RuntimeError("MARKET_DATA_DB_API_KEYS must be set")
    # Every route here is a sync `def`, so Starlette runs each call on
    # anyio's default thread pool (40 threads otherwise). read()'s pandas
    # DataFrame is built *after* its DB connection is already released
    # back to the postgres pool, so the connection pool's size never
    # bounded how many of these could be building a DataFrame in memory
    # at once -- this thread limiter is what actually does. Observed
    # live, 2026-12-17: shrinking the postgres pool from 25 down to 5
    # didn't stop unified-db's own container (capped at 2Gi, already the
    # namespace max) from being OOM-killed every few minutes under real
    # concurrent traffic, because that wasn't the bottleneck it was
    # bounding.
    anyio.to_thread.current_default_thread_limiter().total_tokens = 10
    # DuckDB -> Postgres migration: an opt-in backend switch, defaulting to
    # the existing DuckDB path so nothing live changes until this is
    # explicitly set. PostgresMarketDataDB now covers every route except
    # backup()/restore() (DuckDB-file-specific; create_backup() 501s under
    # postgres) and storage_status() (works under both -- see
    # _storage_root()).
    if os.environ.get("UNIFIED_DB_BACKEND", "duckdb") == "postgres":
        _db = PostgresMarketDataDB(PostgresDBConfig.from_env())
    else:
        path = Path(os.environ.get("UNIFIED_DB_PATH", "./unified-data/market_data.duckdb"))
        _db = UnifiedMarketDataDB(UnifiedDBConfig(path=path))
    try:
        yield
    finally:
        _db.close()
        _db = None


app = FastAPI(title="market-data-db-unified", lifespan=lifespan)


try:
    import ctypes
    _libc = ctypes.CDLL("libc.so.6")
except OSError:
    _libc = None


@app.middleware("http")
async def _release_freed_heap_memory(request, call_next):
    # glibc's malloc doesn't always return large freed blocks to the OS --
    # repeated big pandas DataFrames (each read() builds one from a fresh
    # fetchall()) fragment the heap, so RSS climbs on request churn alone,
    # independent of how many requests run concurrently. Observed live,
    # 2026-12-17: unified-db (capped at 2Gi, already the namespace max)
    # kept getting OOM-killed every ~4-5 minutes under real traffic even
    # after dropping the concurrent-request ceiling to 4 -- a concurrency
    # cap can't fix a cumulative effect. malloc_trim(0) asks glibc to hand
    # unused heap back to the OS; cheap enough to call after every request.
    response = await call_next(request)
    if _libc is not None:
        # Offloaded to a worker thread, not called inline here: glibc's
        # malloc_trim() walks the whole heap and gets slower as it
        # fragments under request churn -- called straight from this
        # coroutine it blocks the entire event loop for that duration,
        # delaying every other request (including /health, no matter
        # its own capacity limiter) regardless of concurrency. Found
        # live 2026-12-18: /health timed out for ~150 minutes under
        # heavy backfill+ingestion traffic with no CPU throttling, no
        # memory pressure and no Postgres saturation -- the one thing
        # left running synchronously in the event loop was this call.
        await anyio.to_thread.run_sync(_libc.malloc_trim, 0)
    return response


@app.exception_handler(psycopg2.pool.PoolError)
def _pool_exhausted(request, exc: psycopg2.pool.PoolError):
    # Every postgres-backend route can hit this under a big enough burst
    # (observed live, 2026-12-17: real Reconciler/Feature-Engineering/
    # ingestion traffic exhausted a 10-connection pool within minutes of
    # cutover). One handler covering every route beats a try/except in
    # each of them. 503 routes it through the same retry-with-backoff
    # path every write client already has for lock/serialization
    # contention.
    return JSONResponse(status_code=503, content={"detail": "database busy, retry"})


def get_db() -> UnifiedMarketDataDB | PostgresMarketDataDB:
    assert _db is not None, "database not initialised"
    return _db


def _dataset(name: str) -> Dataset:
    try:
        return Dataset(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"unknown dataset '{name}'") from exc


def _rows_response(frame) -> Response:
    return Response(
        content='{"rows":' + frame.to_json(orient="records", date_format="iso", default_handler=str) + "}",
        media_type="application/json",
    )


class WriteRequest(BaseModel):
    provider: str
    source: str
    records: list[dict[str, Any]]


class ReadRequest(BaseModel):
    symbols: list[str] | None = None
    providers: list[str] | None = None
    sources: list[str] | None = None
    timeframes: list[str] | None = None
    start: datetime | None = None
    end: datetime | None = None
    as_of: datetime | None = None
    dedup: str | None = "canonical"
    columns: list[str] | None = None
    limit: int | None = None
    # `raw` (the full provider payload JSON) is the single biggest column
    # on every row of a heavy dataset (quotes/trades/bars) and most
    # callers never look at it -- Feature Engineering's reader never
    # touches it, for instance. A convenience flag beats making every
    # caller hardcode a column list that silently goes stale as schema.py
    # adds fields; the server already knows the current schema.
    exclude_raw: bool = False


_health_limiter = anyio.CapacityLimiter(2)


def _run_health_check(db: UnifiedMarketDataDB) -> dict[str, Any]:
    # db._lock serializes every DuckDB call (DuckDB allows one writer); a
    # real write under load can legitimately hold it well past the
    # liveness probe's timeout. Bound the wait so that contention -- the
    # server being busy, not dead -- doesn't get the pod killed (observed
    # live: a crash loop with zero request logs, from kubelet repeatedly
    # killing an otherwise-healthy pod stuck waiting on this same lock).
    # The postgres backend checks a connection out of its own pool per
    # call (postgres_backend.py's `_connection`) instead of sharing one --
    # branch on the backend's actual type, not on attribute presence (an
    # earlier version of this backend also had a `_lock`, for a since-
    # removed single-shared-connection design; `hasattr(db, "_lock")`
    # silently took the wrong branch and 500'd here, observed live
    # 2026-12-17, once that attribute existed on both backends for
    # different reasons).
    if isinstance(db, UnifiedMarketDataDB):
        if db._lock.acquire(timeout=2.0):
            try:
                db._con.execute("SELECT 1")
            finally:
                db._lock.release()
        return {"status": "ok", "path": str(db.config.path)}
    db.ping()
    return {"status": "ok", "path": "postgres"}


@app.get("/health")
async def health(db: UnifiedMarketDataDB = Depends(get_db)) -> dict[str, Any]:
    # Deliberately bypasses the shared thread limiter below (total_tokens
    # = 10, used by every other route) via its own dedicated, tiny one.
    # FastAPI would otherwise run this plain `def` route through that same
    # shared pool -- so once 10 concurrent backfill/ingestion reads or
    # writes are each legitimately slow (not stuck, just busy: a
    # sequential scan under real load, or a Postgres backend genuinely
    # saturated at its CPU limit), the health check can't even get a
    # thread to run on, no matter how fast ping()/SELECT 1 itself is, and
    # queues behind them until kubelet's own timeout fires first. Observed
    # live, 2026-12-18: the pod restarted again on the fully-fixed image
    # (the write-predicate and row-count bugs both already resolved),
    # confirmed via pg_stat_activity showing only a handful of ordinary,
    # if slow, SELECTs -- not a stuck-query pileup -- meaning the probe
    # failure had to be queuing for a thread, not waiting on the database
    # itself. A dedicated 2-slot limiter guarantees the health check is
    # never blocked by how busy every other route's shared pool is.
    return await anyio.to_thread.run_sync(_run_health_check, db, limiter=_health_limiter)


def _storage_root(db: UnifiedMarketDataDB | PostgresMarketDataDB) -> Path:
    # Both backends' data live under the same PVC mount -- DuckDB's own file
    # path still works for that backend, but PostgresDBConfig has no `path`
    # (just a `dsn`), so fall back to the shared mount point explicitly
    # rather than a backend-specific attribute. Override for local/dev runs
    # where that mount doesn't exist.
    override = os.environ.get("STORAGE_STATUS_PATH")
    if override:
        return Path(override)
    if hasattr(db, "config") and hasattr(db.config, "path"):
        return db.config.path.parent
    return Path("/data")


@app.get("/v1/storage/status")
def storage_status(db: UnifiedMarketDataDB = Depends(get_db),
                   _: str = Depends(require_api_key)) -> dict[str, Any]:
    capacity = shutil.disk_usage(_storage_root(db))
    minimum_free = max(5 * 1024**3, capacity.total // 10)
    return {
        "total_bytes": capacity.total,
        "free_bytes": capacity.free,
        "minimum_free_bytes": minimum_free,
        "backfill_allowed": capacity.free > minimum_free,
    }


@app.post("/v1/datasets/{dataset}/write")
def write(dataset: str, body: WriteRequest, db: UnifiedMarketDataDB = Depends(get_db),
          _: str = Depends(require_api_key)):
    # Bounded like health()'s own db._lock wait: a heavy concurrent write
    # (e.g. a large tick-quotes batch) can legitimately hold the lock for a
    # long time. Without this, every other write call blocks indefinitely
    # right here, each pinning a FastAPI threadpool worker, and once enough
    # of them pile up there's no worker left even to answer /health --
    # kubelet then kills an otherwise-healthy pod (observed live,
    # 2026-12-16: a 172-symbol quotes backfill crash-looped the DB for 8h,
    # 0 symbols written). Returning 503 instead lets the caller's own retry
    # logic (backfill_engine's retry_request) back off and retry, same as
    # a lock it never got this far toward. The postgres backend has no
    # such lock -- it checks a connection out of its own pool per call
    # (postgres_backend.py's `_connection`), so concurrent writes get
    # genuinely separate Postgres sessions instead of contending for one
    # Python lock.
    if hasattr(db, "_lock") and not db._lock.acquire(timeout=2.0):
        raise HTTPException(status_code=503, detail="database busy, retry")
    try:
        return {"rows_written": db.write(_dataset(dataset), body.records,
                                         provider=body.provider, source=body.source)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (psycopg2.errors.SerializationFailure, psycopg2.errors.DeadlockDetected) as exc:
        # By design (postgres_backend.py's write() runs the dedup check in
        # a SERIALIZABLE transaction): two concurrent writers touching
        # overlapping rows get one of these, and the loser is meant to
        # retry rather than silently double-insert. 503 routes it through
        # the same retry-with-backoff path as the lock-contention case
        # above, which every write client here already has.
        raise HTTPException(status_code=503, detail="write conflict, retry") from exc
    finally:
        if hasattr(db, "_lock"):
            db._lock.release()


# Hard ceiling for any read that doesn't specify its own limit. Without
# this, `limit: int | None = None` on ReadRequest means an unbounded read
# -- fetchall() on a whole observations_<dataset> table -- lands entirely
# in this process's memory in one shot. unified-db is capped at 2Gi by the
# namespace LimitRange (unraisable) and was observed OOM-killed (exitCode
# 137) with RSS flat and low (~150-165MB sampled every 15s) right up until
# the kill, which fits a single oversized read spiking past the limit in
# well under a sampling interval far better than a gradual leak. Every
# caller in this repo already sets an explicit limit <= 250001; this only
# changes behavior for a caller that omits it.
_MAX_UNBOUNDED_READ_ROWS = 300_000


def _read_kwargs(ds: Dataset, body: ReadRequest) -> dict[str, Any]:
    kwargs = body.model_dump()
    exclude_raw = kwargs.pop("exclude_raw")
    if exclude_raw and kwargs["columns"] is None:
        kwargs["columns"] = [name for name in get_spec(ds).schema.names if name != "raw"]
    if kwargs["limit"] is None:
        kwargs["limit"] = _MAX_UNBOUNDED_READ_ROWS
    return kwargs


@app.post("/v1/datasets/{dataset}/read")
def read(dataset: str, body: ReadRequest, db: UnifiedMarketDataDB = Depends(get_db),
         _: str = Depends(require_api_key)) -> Response:
    ds = _dataset(dataset)
    try:
        return _rows_response(db.read(ds, **_read_kwargs(ds, body)))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/datasets/{dataset}/point-in-time")
def point_in_time(dataset: str, body: ReadRequest,
                  db: UnifiedMarketDataDB = Depends(get_db),
                  _: str = Depends(require_api_key)) -> Response:
    if body.as_of is None:
        raise HTTPException(status_code=400, detail="as_of is required")
    ds = _dataset(dataset)
    try:
        return _rows_response(db.read(ds, **_read_kwargs(ds, body)))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/v1/datasets/{dataset}/latest/{symbol}")
def latest(dataset: str, symbol: str, db: UnifiedMarketDataDB = Depends(get_db),
           _: str = Depends(require_api_key)):
    row = db.get_latest(_dataset(dataset), symbol)
    if row is None:
        return {"row": None}
    return {"row": json.loads(row.to_frame().T.to_json(
        orient="records", date_format="iso", default_handler=str))[0]}


@app.get("/v1/datasets/{dataset}/row-count")
def row_count(dataset: str, dedup: str = "exact", approx: bool = False,
              db: UnifiedMarketDataDB = Depends(get_db),
              _: str = Depends(require_api_key)):
    if approx:
        return {"row_count": db.approx_row_count(_dataset(dataset))}
    mode = None if dedup == "none" else dedup
    return {"row_count": db.row_count(_dataset(dataset), dedup=mode)}


@app.get("/v1/datasets/{dataset}/coverage")
def coverage(dataset: str, symbol: str | None = None,
             db: UnifiedMarketDataDB = Depends(get_db),
             _: str = Depends(require_api_key)) -> Response:
    return _rows_response(db.coverage(_dataset(dataset), symbol))


@app.get("/v1/migration/status")
def migration_status(db: UnifiedMarketDataDB = Depends(get_db),
                     _: str = Depends(require_api_key)):
    datasets = db.migration_status()
    return {"datasets": datasets, "matched": all(row["matched"] for row in datasets)}


@app.post("/v1/datasets/{dataset}/integrity/purge-provider")
def purge_provider(dataset: str, provider: str, db: UnifiedMarketDataDB = Depends(get_db),
                   _: str = Depends(require_api_key)):
    ds = _dataset(dataset)
    rows_removed = db.delete_provider_observations(ds, provider)
    coverage_rows = db.recompute_coverage(ds)
    return {"dataset": dataset, "provider": provider, "rows_removed": rows_removed,
            "coverage_rows_rebuilt": coverage_rows}


@app.get("/v1/datasets/{dataset}/integrity/duplicates")
def duplicates(dataset: str, db: UnifiedMarketDataDB = Depends(get_db),
               _: str = Depends(require_api_key)):
    return db.duplicates(_dataset(dataset))


@app.post("/v1/datasets/{dataset}/integrity/deduplicate")
def deduplicate(dataset: str, symbol: str | None = None, db: UnifiedMarketDataDB = Depends(get_db),
                _: str = Depends(require_api_key)):
    ds = _dataset(dataset)
    if symbol is not None:
        try:
            rows_removed = db.remove_duplicate_observations(ds, symbol=symbol)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        # Memory-safe default: one symbol's rows at a time, not a GROUP BY
        # over the whole table (that OOM'd DuckDB's memory_limit on a
        # multi-million-row dataset in practice).
        rows_removed = db.remove_duplicate_observations_all_symbols(ds)
    coverage_rows = db.recompute_coverage(ds)
    return {"dataset": dataset, "rows_removed": rows_removed, "coverage_rows_rebuilt": coverage_rows}


@app.get("/v1/datasets/{dataset}/integrity/gaps")
def gaps(dataset: str, symbol: str, max_gap_seconds: float,
         db: UnifiedMarketDataDB = Depends(get_db),
         _: str = Depends(require_api_key)):
    try:
        frame = db.gaps(_dataset(dataset), symbol, max_gap_seconds=max_gap_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"symbol": symbol, "gaps": json.loads(frame.to_json(
        orient="records", date_format="iso", default_handler=str))}


@app.post("/v1/backups")
def create_backup(label: str | None = None,
                  db: UnifiedMarketDataDB = Depends(get_db),
                  _: str = Depends(require_api_key)):
    if not hasattr(db, "backup"):
        raise HTTPException(status_code=501, detail="backups are not yet supported on the postgres backend")
    if label and not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", label):
        raise HTTPException(status_code=400, detail="invalid backup label")
    root = Path(os.environ.get("UNIFIED_DB_BACKUP_DIR", str(db.config.path.parent / "backups")))
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"-{label}" if label else ""
    destination = root / f"unified-{timestamp}{suffix}.duckdb"
    try:
        db.backup(destination)
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"archive": destination.name, "path": str(destination),
            "bytes": destination.stat().st_size}


@app.get("/v1/backups")
def list_backups(db: UnifiedMarketDataDB = Depends(get_db),
                 _: str = Depends(require_api_key)):
    root = Path(os.environ.get("UNIFIED_DB_BACKUP_DIR", str(db.config.path.parent / "backups")))
    return {"backups": [
        {"name": path.name, "bytes": path.stat().st_size}
        for path in sorted(root.glob("unified-*.duckdb"))
    ]}


class EnqueueTaskRequest(BaseModel):
    provider: str
    dataset: str
    symbol: str
    start: datetime
    end: datetime
    timeframe: str | None = None
    priority: int = 100
    max_attempts: int = 5


class ClaimTasksRequest(BaseModel):
    worker_id: str
    lease_seconds: float
    limit: int = 1
    providers: list[str] | None = None


class FailTaskRequest(BaseModel):
    error: str
    retry: bool = True


class DeferTaskRequest(BaseModel):
    available_at: datetime
    reason: str | None = None


class SetCooldownRequest(BaseModel):
    until: datetime
    reason: str | None = None


@app.post("/v1/tasks")
def enqueue_task(body: EnqueueTaskRequest, db: UnifiedMarketDataDB = Depends(get_db),
                 _: str = Depends(require_api_key)):
    task_id = db.enqueue_task(body.provider, body.dataset, body.symbol, body.start, body.end,
                              timeframe=body.timeframe, priority=body.priority, max_attempts=body.max_attempts)
    return {"id": task_id}


@app.post("/v1/tasks/claim")
def claim_tasks(body: ClaimTasksRequest, db: UnifiedMarketDataDB = Depends(get_db),
                _: str = Depends(require_api_key)):
    return {"tasks": db.claim_tasks(body.worker_id, lease_seconds=body.lease_seconds,
                                    limit=body.limit, providers=body.providers)}


@app.get("/v1/tasks")
def list_tasks(provider: str | None = None, dataset: str | None = None, status: str | None = None,
               limit: int = 1000, db: UnifiedMarketDataDB = Depends(get_db),
               _: str = Depends(require_api_key)):
    return {"tasks": db.list_tasks(provider=provider, dataset=dataset, status=status, limit=limit)}


@app.post("/v1/tasks/{task_id}/complete")
def complete_task(task_id: int, db: UnifiedMarketDataDB = Depends(get_db),
                  _: str = Depends(require_api_key)):
    db.complete_task(task_id)
    return {"id": task_id, "status": "done"}


@app.post("/v1/tasks/{task_id}/fail")
def fail_task(task_id: int, body: FailTaskRequest, db: UnifiedMarketDataDB = Depends(get_db),
              _: str = Depends(require_api_key)):
    db.fail_task(task_id, body.error, retry=body.retry)
    return {"id": task_id}


@app.post("/v1/tasks/{task_id}/defer")
def defer_task(task_id: int, body: DeferTaskRequest, db: UnifiedMarketDataDB = Depends(get_db),
               _: str = Depends(require_api_key)):
    db.defer_task(task_id, body.available_at, reason=body.reason)
    return {"id": task_id, "status": "deferred"}


@app.post("/v1/providers/{provider}/cooldown")
def set_provider_cooldown(provider: str, body: SetCooldownRequest, db: UnifiedMarketDataDB = Depends(get_db),
                          _: str = Depends(require_api_key)):
    db.set_provider_cooldown(provider, body.until, reason=body.reason)
    return {"provider": provider, "cooldown_until": body.until.isoformat()}


@app.get("/v1/providers/{provider}/cooldown")
def get_provider_cooldown(provider: str, db: UnifiedMarketDataDB = Depends(get_db),
                          _: str = Depends(require_api_key)):
    return {"cooldown": db.get_provider_cooldown(provider)}


@app.delete("/v1/providers/{provider}/cooldown")
def clear_provider_cooldown(provider: str, db: UnifiedMarketDataDB = Depends(get_db),
                            _: str = Depends(require_api_key)):
    db.clear_provider_cooldown(provider)
    return {"provider": provider, "cleared": True}


class SetReservationRequest(BaseModel):
    owner: str
    reserved_per_minute: float
    ttl_seconds: float


@app.post("/v1/providers/{provider}/reservation")
def set_provider_reservation(provider: str, body: SetReservationRequest,
                             db: UnifiedMarketDataDB = Depends(get_db),
                             _: str = Depends(require_api_key)):
    db.set_provider_reservation(provider, body.reserved_per_minute, owner=body.owner,
                                ttl_seconds=body.ttl_seconds)
    return {"provider": provider}


@app.get("/v1/providers/{provider}/reservation")
def get_provider_reservation(provider: str, db: UnifiedMarketDataDB = Depends(get_db),
                             _: str = Depends(require_api_key)):
    return {"reservation": db.get_provider_reservation(provider)}


class AggregateBarsRequest(BaseModel):
    symbol: str
    from_timeframe: str
    to_timeframe: str
    start: datetime
    end: datetime
    session_timezone: str = "America/New_York"
    min_completeness: float = 0.5


@app.post("/v1/datasets/bars/aggregate")
def aggregate_bars(body: AggregateBarsRequest, db: UnifiedMarketDataDB = Depends(get_db),
                   _: str = Depends(require_api_key)):
    try:
        rows_written = db.aggregate_bars(body.symbol, body.from_timeframe, body.to_timeframe,
                                         body.start, body.end, session_timezone=body.session_timezone,
                                         min_completeness=body.min_completeness)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"rows_written": rows_written}


@app.get("/v1/monitoring/status")
def monitoring_status(recent_failures_limit: int = 20, db: UnifiedMarketDataDB = Depends(get_db),
                      _: str = Depends(require_api_key)):
    return db.monitoring_status(recent_failures_limit=recent_failures_limit)
