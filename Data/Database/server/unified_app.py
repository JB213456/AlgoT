"""HTTP API for the unified market data store."""
from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel

from market_data_db.schema import Dataset
from market_data_db.unified import UnifiedDBConfig, UnifiedMarketDataDB

from .auth import require_api_key


_db: UnifiedMarketDataDB | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _db
    if not os.environ.get("MARKET_DATA_DB_API_KEYS"):
        raise RuntimeError("MARKET_DATA_DB_API_KEYS must be set")
    path = Path(os.environ.get("UNIFIED_DB_PATH", "./unified-data/market_data.duckdb"))
    _db = UnifiedMarketDataDB(UnifiedDBConfig(path=path))
    try:
        yield
    finally:
        _db.close()
        _db = None


app = FastAPI(title="market-data-db-unified", lifespan=lifespan)


def get_db() -> UnifiedMarketDataDB:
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


@app.get("/health")
def health(db: UnifiedMarketDataDB = Depends(get_db)) -> dict[str, Any]:
    # db._lock serializes every DB call (DuckDB allows one writer); a real
    # write under load can legitimately hold it well past the liveness
    # probe's timeout. Bound the wait so that contention -- the server
    # being busy, not dead -- doesn't get the pod killed (observed live:
    # a crash loop with zero request logs, from kubelet repeatedly killing
    # an otherwise-healthy pod stuck waiting on this same lock).
    if db._lock.acquire(timeout=2.0):
        try:
            db._con.execute("SELECT 1")
        finally:
            db._lock.release()
    return {"status": "ok", "path": str(db.config.path)}


@app.get("/v1/storage/status")
def storage_status(db: UnifiedMarketDataDB = Depends(get_db),
                   _: str = Depends(require_api_key)) -> dict[str, Any]:
    capacity = shutil.disk_usage(db.config.path.parent)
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
    try:
        return {"rows_written": db.write(_dataset(dataset), body.records,
                                         provider=body.provider, source=body.source)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/datasets/{dataset}/read")
def read(dataset: str, body: ReadRequest, db: UnifiedMarketDataDB = Depends(get_db),
         _: str = Depends(require_api_key)) -> Response:
    try:
        return _rows_response(db.read(_dataset(dataset), **body.model_dump()))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/datasets/{dataset}/point-in-time")
def point_in_time(dataset: str, body: ReadRequest,
                  db: UnifiedMarketDataDB = Depends(get_db),
                  _: str = Depends(require_api_key)) -> Response:
    if body.as_of is None:
        raise HTTPException(status_code=400, detail="as_of is required")
    try:
        return _rows_response(db.read(_dataset(dataset), **body.model_dump()))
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
def row_count(dataset: str, dedup: str = "exact",
              db: UnifiedMarketDataDB = Depends(get_db),
              _: str = Depends(require_api_key)):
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
