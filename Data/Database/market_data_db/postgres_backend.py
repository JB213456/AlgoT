"""Postgres-backed market data store (DuckDB -> Postgres migration).

Phase 1 covered schema init, write(), read(), point_in_time(). Phase 2 added
row_count/coverage/migration_status/duplicates/dedup-purge/delete-provider/
recompute_coverage/gaps/get_latest/aggregate_bars/task-queue/
provider-cooldown/provider-reservation/monitoring_status -- the same public
surface as `UnifiedMarketDataDB` (unified.py) for everything except
backup()/restore() (DuckDB-file-specific, needs pg_dump instead -- a later
phase) and storage_status() (disk-usage of a DuckDB file path, meaningless
for a Postgres connection -- server/unified_app.py handles that one itself).

Every method checks a connection out of a pool (one per call, released in a
`finally`) rather than sharing a single connection across every request
thread. An earlier version of this file shared one psycopg2 connection and
serialized access to it with a Python lock -- that stopped the crash (one
libpq connection can't run concurrent commands; dispatching from multiple
threads corrupted its protocol state, observed live 2026-12-17) but
reintroduced exactly the single-writer serialization this migration was
meant to remove, and started dropping live-ingestion writes under
contention within minutes of going live. A pool gives each concurrent
caller its own session, so Postgres's own MVCC actually parallelizes
readers and writers the way this migration was supposed to let it.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator, Sequence

import pandas as pd
import psycopg2
import psycopg2.extras
import psycopg2.pool
import pyarrow as pa

from .schema import Dataset, DatasetSpec, get_spec, sql_type
from .timestamps import now_utc, parse_utc_series
from .unified import RecordsLike, UnifiedMarketDataDB, _ns  # noqa: F401 (RecordsLike/_ns re-exported for parity with unified.py callers)


@dataclass
class PostgresDBConfig:
    """Connection settings for the Postgres backend."""

    dsn: str = ""
    minconn: int = 2
    # Starlette's sync-route threadpool can have dozens of requests in
    # flight at once; a too-small pool just traded "serialized through one
    # lock" for "PoolError: connection pool exhausted" under real load
    # (observed live, 2026-12-17, within minutes of cutover with
    # maxconn=10). But this process's own container (unified-db, which
    # builds the pandas DataFrame for every read()) is capped at 2Gi --
    # already the namespace's max -- and with nothing serializing
    # requests anymore, several concurrent heavy reads (quotes/trades
    # queries over millions of rows) each materializing their own
    # DataFrame at once adds up fast: maxconn=15 OOM-killed unified-db
    # itself within minutes under real traffic (exitCode 137). 8 trades
    # some throughput for staying inside that ceiling -- still a real
    # improvement over one connection total, just not unlimited.
    #
    # Shrinking this alone didn't actually fix the OOMs that motivated it
    # (even maxconn=5 still OOM-killed unified-db every few minutes under
    # real traffic) -- read()'s DataFrame is built *after* its connection
    # is already released back to this pool, so the pool's size was never
    # what bounded concurrent in-memory pandas work. unified_app.py's
    # lifespan() now bounds that directly via anyio's thread limiter
    # (set to 10); size this pool comfortably above that so a full set of
    # concurrently-running requests never has to wait on PoolError.
    maxconn: int = 12

    @classmethod
    def from_env(cls) -> "PostgresDBConfig":
        dsn = os.environ.get("DATABASE_URL", "")
        if not dsn:
            raise ValueError("DATABASE_URL must be set for the postgres backend")
        return cls(dsn=dsn)


def _prepared_frame(spec: DatasetSpec, records: RecordsLike, provider: str, source: str) -> pd.DataFrame:
    """Same validation/shaping as unified.py's _prepared_table, returned as a
    plain DataFrame (this backend writes rows with execute_values, not Arrow).
    """
    if isinstance(records, pa.Table):
        df = records.to_pandas()
    elif isinstance(records, pd.DataFrame):
        df = records.copy()
    else:
        df = pd.DataFrame(list(records))
    if df.empty:
        return pd.DataFrame(columns=spec.schema.names)

    df["provider"] = provider
    df["source"] = source
    if "ingested_at" not in df:
        df["ingested_at"] = now_utc()
    if "raw" not in df:
        df["raw"] = None
    for col_field in spec.schema:
        if col_field.name not in df:
            raise ValueError(f"missing required column '{col_field.name}' for {spec.name.value}")
        if pa.types.is_timestamp(col_field.type):
            df[col_field.name] = parse_utc_series(df[col_field.name]).apply(lambda v: _ns(v))
        elif pa.types.is_date32(col_field.type):
            # .dt.date on an all/partly-missing column stays datetime64
            # with NaT entries rather than becoming an object column of
            # plain `date`s with None -- and assigning None into a
            # datetime64 column (e.g. via .where) just coerces back to
            # NaT. psycopg2 then adapts that NaT as `'NaT'::timestamp`,
            # which fails against this column's DATE type. Converting
            # element-by-element avoids the dtype ever round-tripping back
            # to datetime64.
            df[col_field.name] = parse_utc_series(df[col_field.name]).apply(
                lambda v: None if pd.isna(v) else v.date()
            )
    return df[list(spec.schema.names)]


class PostgresMarketDataDB:
    """Postgres-backed equivalent of UnifiedMarketDataDB, Phase 1/2 scope.

    Each call checks a connection out of `self._pool` (see `_connection`)
    instead of sharing one connection -- see the module docstring for why.
    """

    def __init__(self, config: PostgresDBConfig | None = None):
        self.config = config or PostgresDBConfig.from_env()
        self._pool = psycopg2.pool.ThreadedConnectionPool(
            self.config.minconn, self.config.maxconn, self.config.dsn
        )
        with self._connection() as con:
            self._init_schema(con)

    def close(self) -> None:
        self._pool.closeall()

    def ping(self, timeout: float = 2.0) -> None:
        """Check connectivity without touching the shared pool.

        `_connection()`'s `pool.getconn()` has no timeout -- if every pool
        connection is tied up (e.g. lock contention between concurrent
        writers), it blocks indefinitely. That makes /health hang right
        along with everything else, which gets a perfectly healthy process
        killed by the liveness probe (observed live, 2026-12-17: repeated
        "failed liveness probe" restarts with sustained, not brief, /health
        timeouts). A dedicated short-timeout connection, opened and closed
        outside the pool, means a healthy Postgres is always reachable here
        even when the pool itself is saturated.
        """
        con = psycopg2.connect(self.config.dsn, connect_timeout=int(timeout),
                                options=f"-c statement_timeout={int(timeout * 1000)}")
        try:
            with con.cursor() as cur:
                cur.execute("SELECT 1")
        finally:
            con.close()

    def __enter__(self) -> "PostgresMarketDataDB":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        con = self._pool.getconn()
        con.autocommit = True
        try:
            yield con
        except Exception:
            # A connection left mid-transaction (autocommit was turned off
            # by this same call, e.g. write()/claim_tasks()) is unusable by
            # the next borrower until it's rolled back -- psycopg2 raises
            # "current transaction is aborted" on every query otherwise.
            try:
                con.rollback()
            except Exception:
                pass
            raise
        finally:
            self._pool.putconn(con)

    def _init_schema(self, con) -> None:
        with con.cursor() as cur:
            cur.execute("CREATE SEQUENCE IF NOT EXISTS observation_id START 1")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS ingestion_runs (
                    id BIGINT PRIMARY KEY DEFAULT nextval('observation_id'),
                    dataset VARCHAR NOT NULL, provider VARCHAR NOT NULL,
                    source VARCHAR NOT NULL, rows_written BIGINT NOT NULL,
                    status VARCHAR NOT NULL, error VARCHAR,
                    started_at_ns BIGINT NOT NULL, completed_at_ns BIGINT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS coverage (
                    dataset VARCHAR NOT NULL, provider VARCHAR NOT NULL,
                    source VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
                    min_ts_ns BIGINT NOT NULL, max_ts_ns BIGINT NOT NULL,
                    row_count BIGINT NOT NULL, last_updated_ns BIGINT NOT NULL,
                    PRIMARY KEY (dataset, provider, source, symbol)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS migrated_files (
                    path VARCHAR PRIMARY KEY,
                    zone VARCHAR NOT NULL,
                    dataset VARCHAR NOT NULL,
                    size_bytes BIGINT NOT NULL,
                    modified_at_ns BIGINT NOT NULL DEFAULT 0,
                    row_count BIGINT NOT NULL,
                    imported_at_ns BIGINT NOT NULL
                )
            """)
            cur.execute("CREATE SEQUENCE IF NOT EXISTS task_id START 1")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id BIGINT PRIMARY KEY DEFAULT nextval('task_id'),
                    provider VARCHAR NOT NULL, dataset VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
                    timeframe VARCHAR, start_ts_ns BIGINT NOT NULL, end_ts_ns BIGINT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 100,
                    status VARCHAR NOT NULL DEFAULT 'pending',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    available_at_ns BIGINT NOT NULL DEFAULT 0,
                    lease_owner VARCHAR, lease_expires_at_ns BIGINT,
                    last_error VARCHAR,
                    created_at_ns BIGINT NOT NULL, updated_at_ns BIGINT NOT NULL
                )
            """)
            # Like the ALTERs below: CREATE INDEX IF NOT EXISTS still takes a
            # SHARE lock on the table before noticing the index exists, so on
            # every startup it queued behind any long-running write (observed
            # 2026-12-20: a bulk quotes reload kept unified-db failing its
            # startup probe, 9 restarts). Only issue it for a missing index.
            cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
            existing_indexes = {row[0] for row in cur.fetchall()}

            def ensure_index(name: str, ddl: str) -> None:
                if name not in existing_indexes:
                    cur.execute(f"CREATE INDEX IF NOT EXISTS {name} {ddl}")

            ensure_index("tasks_claim", "ON tasks (status, provider, priority, available_at_ns)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS provider_cooldowns (
                    provider VARCHAR PRIMARY KEY,
                    cooldown_until_ns BIGINT NOT NULL,
                    reason VARCHAR,
                    updated_at_ns BIGINT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS provider_reservations (
                    provider VARCHAR PRIMARY KEY,
                    owner VARCHAR NOT NULL,
                    reserved_per_minute DOUBLE PRECISION NOT NULL,
                    expires_at_ns BIGINT NOT NULL,
                    updated_at_ns BIGINT NOT NULL
                )
            """)
            for ds in Dataset:
                spec = get_spec(ds)
                fields = ", ".join(f'"{f.name}" {sql_type(f, dialect="postgres")}' for f in spec.schema)
                table = f"observations_{ds.value}"
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} ("
                    "_observation_id BIGINT PRIMARY KEY DEFAULT nextval('observation_id'), "
                    "_origin_rank INTEGER NOT NULL DEFAULT 3, "
                    "_migration_file VARCHAR, "
                    f"{fields})"
                )
                # Only ALTER when a column is actually missing (a schema
                # change since this table was created) -- even a no-op ADD
                # COLUMN IF NOT EXISTS takes an ACCESS EXCLUSIVE lock, which
                # queues behind any in-flight writer and then blocks every
                # writer queued behind it in turn. Checking first means the
                # common case (nothing changed) takes no exclusive lock at
                # all. Observed live: a second process initializing this
                # same schema stalled a running bulk migration's writes for
                # minutes this way.
                cur.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
                    [table],
                )
                existing_columns = {row[0] for row in cur.fetchall()}
                for f in spec.schema:
                    if f.name not in existing_columns:
                        cur.execute(
                            f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{f.name}" '
                            f'{sql_type(f, dialect="postgres")}'
                        )
                if spec.symbol_col:
                    ensure_index(f"{table}_symbol_time", f'ON {table} ("{spec.symbol_col}", "{spec.time_col}")')
                if spec.symbol_col and "timeframe" in spec.schema.names:
                    # 1Day reads otherwise scan every intraday row for the
                    # symbol (~550x more, 2026-12-20). On a live table build
                    # this CONCURRENTLY by hand first; here it is a no-op.
                    ensure_index(f"{table}_symbol_timeframe_time",
                                 f'ON {table} ("{spec.symbol_col}", "timeframe", "{spec.time_col}")')

    def _duplicate_predicate(self, ds: Dataset, spec: DatasetSpec) -> str:
        """Same semantics as unified.py's _duplicate_predicate: a batch row
        's' is a no-op if an existing row 't' matches on both primary key and
        every value column (ingested_at/raw excluded) -- a correction keeps
        the same primary key but changes a value column, so it still compares
        unequal and is inserted as a new row.

        A column declared NOT NULL in schema.py can never actually be null,
        so `=` is exactly as correct as the null-safe `IS NOT DISTINCT FROM`
        there -- but `=` is sargable against {table}_symbol_time (the only
        index on this table) while `IS NOT DISTINCT FROM` is not, so the
        planner was hash-joining this correlated subquery against the
        *entire* table on every single write instead of using the index.
        At real trades/quotes volume that hash table didn't fit in
        work_mem and spilled to disk (BufFileWrite in pg_stat_activity),
        taking minutes per batch and backing up every other request behind
        it, including health checks -- observed live, 2026-12-17, as what
        looked like (but wasn't) an OOM, then a liveness-probe/connection-
        pool bug; it was this the whole time. Nullable columns keep the
        null-safe comparison since they can legitimately differ in null-ness.
        """
        not_null = {f.name for f in spec.schema if not f.nullable}

        def cmp(c: str) -> str:
            op = "=" if c in not_null else "IS NOT DISTINCT FROM"
            return f't."{c}" {op} s."{c}"'

        pk_cols = set(spec.primary_key)
        # source excluded too: a backfill re-fetch of a tick/bar live ingestion
        # already stored is the same observation, not a correction.
        value_cols = [n for n in spec.schema.names
                      if n not in pk_cols and n not in ("ingested_at", "raw", "source")]
        pk_match = " AND ".join(cmp(c) for c in spec.primary_key)
        value_match = " AND ".join(cmp(c) for c in value_cols)
        predicate = pk_match if not value_cols else f"{pk_match} AND {value_match}"
        return f"SELECT 1 FROM observations_{ds.value} t WHERE {predicate}"

    def write(self, dataset: Dataset | str, records: RecordsLike, *, provider: str, source: str) -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        started = _ns(now_utc())
        try:
            frame = _prepared_frame(spec, records, provider, source)
        except Exception as exc:
            with self._connection() as con:
                self._record_run(con, ds, provider, source, 0, "error", str(exc), started)
            raise

        names = ", ".join(f'"{n}"' for n in spec.schema.names)
        rows = [tuple(row) for row in frame.itertuples(index=False, name=None)]
        table = f"observations_{ds.value}"

        with self._connection() as con:
            con.autocommit = False
            try:
                with con.cursor() as cur:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                    rows_written = 0
                    if rows:
                        batch_fields = ", ".join(
                            f'"{f.name}" {sql_type(f, dialect="postgres")}' for f in spec.schema
                        )
                        cur.execute(f"CREATE TEMP TABLE _unified_batch ({batch_fields}) ON COMMIT DROP")
                        psycopg2.extras.execute_values(
                            cur, f"INSERT INTO _unified_batch ({names}) VALUES %s", rows
                        )
                        cur.execute(
                            f"SELECT DISTINCT {names} FROM _unified_batch s "
                            f"WHERE NOT EXISTS ({self._duplicate_predicate(ds, spec)})"
                        )
                        to_insert = cur.fetchall()
                        rows_written = len(to_insert)
                        if rows_written:
                            psycopg2.extras.execute_values(
                                cur, f"INSERT INTO {table} ({names}) VALUES %s", to_insert
                            )
                            if spec.symbol_col:
                                self._update_coverage(cur, ds, spec, to_insert, provider, source)
                    self._record_run_locked(cur, ds, provider, source, rows_written, "ok", None, started)
                con.commit()
                return rows_written
            except Exception as exc:
                con.rollback()
                # autocommit is still False here -- this insert needs its own
                # commit, or it would stay open when `finally` flips autocommit
                # back on, which psycopg2 refuses ("cannot be used inside a
                # transaction").
                self._record_run(con, ds, provider, source, 0, "error", str(exc), started)
                con.commit()
                raise
            finally:
                con.autocommit = True

    def _update_coverage(self, cur, ds: Dataset, spec: DatasetSpec, rows: list[tuple],
                         provider: str, source: str) -> None:
        symbol_idx = spec.schema.names.index(spec.symbol_col)
        time_idx = spec.schema.names.index(spec.time_col)
        by_symbol: dict[str, list[int]] = {}
        for row in rows:
            by_symbol.setdefault(str(row[symbol_idx]), []).append(row[time_idx])
        for symbol, timestamps in by_symbol.items():
            cur.execute("""
                INSERT INTO coverage VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (dataset, provider, source, symbol) DO UPDATE SET
                    min_ts_ns = LEAST(coverage.min_ts_ns, excluded.min_ts_ns),
                    max_ts_ns = GREATEST(coverage.max_ts_ns, excluded.max_ts_ns),
                    row_count = coverage.row_count + excluded.row_count,
                    last_updated_ns = excluded.last_updated_ns
            """, [ds.value, provider, source, symbol, min(timestamps), max(timestamps),
                  len(timestamps), _ns(now_utc())])

    def _record_run(self, con, ds: Dataset, provider: str, source: str, rows: int,
                    status: str, error: str | None, started: int) -> None:
        with con.cursor() as cur:
            self._record_run_locked(cur, ds, provider, source, rows, status, error, started)

    def _record_run_locked(self, cur, ds: Dataset, provider: str, source: str, rows: int,
                           status: str, error: str | None, started: int) -> None:
        cur.execute(
            "INSERT INTO ingestion_runs (dataset, provider, source, rows_written, status, error, "
            "started_at_ns, completed_at_ns) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [ds.value, provider, source, rows, status, error, started, _ns(now_utc())],
        )

    def read(self, dataset: Dataset | str, *, symbols: Sequence[str] | None = None,
             providers: Sequence[str] | None = None, sources: Sequence[str] | None = None,
             timeframes: Sequence[str] | None = None,
             start: datetime | None = None, end: datetime | None = None,
             as_of: datetime | None = None, dedup: str | None = "canonical",
             columns: Sequence[str] | None = None, limit: int | None = None) -> pd.DataFrame:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        selected = list(columns) if columns is not None else list(spec.schema.names)
        if not selected or any(col not in spec.schema.names for col in selected):
            raise ValueError("columns must be nonempty dataset schema fields")
        if limit is not None and limit < 0:
            raise ValueError("limit must be nonnegative")
        clauses: list[str] = []
        params: list[Any] = []
        if symbols:
            if spec.symbol_col is None:
                raise ValueError(f"{ds.value} has no symbol column")
            clauses.append(f'"{spec.symbol_col}" IN ({", ".join("%s" for _ in symbols)})')
            params.extend(symbols)
        for values, field_name in ((providers, "provider"), (sources, "source")):
            if values:
                clauses.append(f'"{field_name}" IN ({", ".join("%s" for _ in values)})')
                params.extend(values)
        if timeframes:
            if "timeframe" not in spec.schema.names:
                raise ValueError(f"{ds.value} has no timeframe column")
            clauses.append(f'"timeframe" IN ({", ".join("%s" for _ in timeframes)})')
            params.extend(timeframes)
        if start is not None:
            clauses.append(f'"{spec.time_col}" >= %s')
            params.append(_ns(start))
        if end is not None:
            clauses.append(f'"{spec.time_col}" < %s')
            params.append(_ns(end))
        if as_of is not None:
            clauses.append('"ingested_at" <= %s')
            params.append(_ns(as_of))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        fields = ", ".join(f'"{col}"' for col in selected)
        table = f"observations_{ds.value}"
        if dedup is None:
            sql = f"SELECT {fields} FROM {table}{where}"
        else:
            if dedup not in ("exact", "canonical"):
                raise ValueError(f"unknown dedup mode: {dedup}")
            keys = list(spec.primary_key)
            if dedup == "canonical":
                keys.remove("provider")
            partition = ", ".join(f'"{key}"' for key in keys)
            if dedup == "exact":
                order = '"ingested_at" DESC, _origin_rank DESC, _observation_id DESC'
            else:
                priority = "CASE source " + " ".join(
                    f"WHEN '{value}' THEN {i}" for i, value in enumerate(spec.source_priority)
                ) + f" ELSE {len(spec.source_priority)} END"
                order = f'{priority} ASC, "ingested_at" DESC, _origin_rank DESC, _observation_id DESC'
            # Postgres has no QUALIFY; the standard equivalent is an outer
            # filter over the windowed subquery.
            sql = (f"SELECT {fields} FROM (SELECT {fields}, "
                   f"ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY {order}) AS _rn "
                   f"FROM {table}{where}) _w WHERE _rn = 1")
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self._connection() as con, con.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        result = pd.DataFrame(rows, columns=selected)
        for col in selected:
            field = spec.schema.field(col)
            if pa.types.is_timestamp(field.type):
                result[col] = pd.to_datetime(result[col], unit="ns", utc=True)
            elif pa.types.is_date32(field.type) and not result.empty:
                result[col] = pd.to_datetime(result[col]).dt.date
        return result

    def point_in_time(self, dataset: Dataset | str, as_of: datetime, *,
                      symbols: Sequence[str] | None = None,
                      providers: Sequence[str] | None = None,
                      timeframes: Sequence[str] | None = None,
                      start: datetime | None = None,
                      end: datetime | None = None,
                      dedup: str = "canonical") -> pd.DataFrame:
        return self.read(dataset, symbols=symbols, providers=providers, timeframes=timeframes,
                         start=start, end=end, as_of=as_of, dedup=dedup)

    def row_count(self, dataset: Dataset | str, *, dedup: str | None = "exact") -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        table = f"observations_{ds.value}"
        if dedup is None:
            sql = f"SELECT COUNT(*) FROM {table}"
        elif dedup in ("exact", "canonical"):
            keys = list(spec.primary_key)
            if dedup == "canonical":
                keys.remove("provider")
            sql = f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(keys)} FROM {table}) _d"
        else:
            raise ValueError(f"unknown dedup mode: {dedup}")
        with self._connection() as con, con.cursor() as cur:
            cur.execute(sql)
            return int(cur.fetchone()[0])

    def approx_row_count(self, dataset: Dataset | str) -> int:
        """Fast, approximate raw row count from Postgres's own catalog
        statistics (pg_class.reltuples, refreshed by autovacuum/analyze),
        not a real COUNT(*). For monitoring/drift-detection callers only
        (the algot-data-monitor CronJob, assert-data-protection.sh) that
        already treat this as a best-effort value, not an exact one --
        row_count(dedup=None) still does a real COUNT(*) for callers (the
        dedup-purge round trip, its own tests) that need exactness. Added
        2026-12-18: at trades/quotes/bars' current size (tens of millions
        of rows), a real COUNT(*) on all three every 30 minutes is a full
        sequential scan each time -- confirmed live via pg_stat_activity as
        several of these stacking up for 1-3+ minutes each under concurrent
        backfill/ingestion load, delaying health checks past the liveness
        probe's timeout.
        """
        ds = Dataset(dataset)
        table = f"observations_{ds.value}"
        with self._connection() as con, con.cursor() as cur:
            # reltuples is -1 until the table's first VACUUM/ANALYZE.
            cur.execute("SELECT GREATEST(reltuples, 0)::bigint FROM pg_class WHERE relname = %s", (table,))
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def coverage(self, dataset: Dataset | str | None = None,
                 symbol: str | None = None) -> pd.DataFrame:
        clauses, params = [], []
        if dataset is not None:
            clauses.append("dataset = %s")
            params.append(Dataset(dataset).value)
        if symbol is not None:
            clauses.append("symbol = %s")
            params.append(symbol)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as con, con.cursor() as cur:
            cur.execute(f"SELECT * FROM coverage{where}", params)
            columns = [c.name for c in cur.description]
            frame = pd.DataFrame(cur.fetchall(), columns=columns)
        for col in ("min_ts_ns", "max_ts_ns", "last_updated_ns"):
            frame[col[:-3]] = pd.to_datetime(frame.pop(col), unit="ns", utc=True)
        return frame

    def migration_status(self) -> list[dict[str, Any]]:
        with self._connection() as con, con.cursor() as cur:
            cur.execute("SELECT dataset, COUNT(*), COALESCE(SUM(row_count), 0) "
                        "FROM migrated_files GROUP BY dataset")
            ledger = {dataset: (int(files), int(rows)) for dataset, files, rows in cur.fetchall()}
            results = []
            for ds in Dataset:
                cur.execute(f"SELECT COUNT(*) FROM observations_{ds.value} "
                           "WHERE _migration_file IS NOT NULL")
                migrated_rows = int(cur.fetchone()[0])
                files, source_rows = ledger.get(ds.value, (0, 0))
                results.append({"dataset": ds.value, "files": files,
                                "source_rows": source_rows,
                                "migrated_rows": migrated_rows,
                                "matched": source_rows == migrated_rows})
        return results

    def duplicates(self, dataset: Dataset | str, *, sample_limit: int = 20) -> dict[str, Any]:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        keys = ", ".join(f'"{name}"' for name in spec.primary_key)
        sql = (f"SELECT {keys}, COUNT(*) AS n FROM observations_{ds.value} "
               f"GROUP BY {keys} HAVING COUNT(*) > 1")
        with self._connection() as con, con.cursor() as cur:
            cur.execute(f"SELECT COUNT(*), COALESCE(SUM(n), 0) FROM ({sql}) _d")
            totals = cur.fetchone()
            cur.execute(sql + " LIMIT %s", [sample_limit])
            columns = [c.name for c in cur.description]
            sample = pd.DataFrame(cur.fetchall(), columns=columns)
        return {"duplicate_keys": int(totals[0]), "duplicate_rows": int(totals[1]),
                "sample": sample.to_dict(orient="records")}

    def remove_duplicate_observations(self, dataset: Dataset | str, symbol: str | None = None) -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        table = f"observations_{ds.value}"
        cols = ", ".join(f'"{n}"' for n in spec.schema.names)
        scope = ""
        params: list[Any] = []
        if symbol is not None:
            if spec.symbol_col is None:
                raise ValueError(f"{ds.value} has no symbol column")
            scope = f'"{spec.symbol_col}" = %s AND '
            params = [symbol]
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                f"DELETE FROM {table} WHERE {scope}_observation_id NOT IN "
                f"(SELECT MIN(_observation_id) FROM {table} WHERE {scope}TRUE GROUP BY {cols}) "
                "RETURNING _observation_id",
                params + params,
            )
            deleted = cur.fetchall()
        return len(deleted)

    def remove_duplicate_observations_all_symbols(self, dataset: Dataset | str) -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        if spec.symbol_col is None:
            return self.remove_duplicate_observations(ds)
        with self._connection() as con, con.cursor() as cur:
            cur.execute(f'SELECT DISTINCT "{spec.symbol_col}" FROM observations_{ds.value}')
            symbols = [row[0] for row in cur.fetchall()]
        total = 0
        for symbol in symbols:
            total += self.remove_duplicate_observations(ds, symbol=symbol)
        return total

    def delete_provider_observations(self, dataset: Dataset | str, provider: str) -> int:
        ds = Dataset(dataset)
        table = f"observations_{ds.value}"
        with self._connection() as con, con.cursor() as cur:
            cur.execute(f'DELETE FROM {table} WHERE provider = %s RETURNING _observation_id', [provider])
            deleted = cur.fetchall()
        return len(deleted)

    def recompute_coverage(self, dataset: Dataset | str) -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        if spec.symbol_col is None:
            return 0
        table = f"observations_{ds.value}"
        with self._connection() as con, con.cursor() as cur:
            cur.execute("DELETE FROM coverage WHERE dataset = %s", [ds.value])
            cur.execute(f"""
                INSERT INTO coverage (dataset, provider, source, symbol,
                                     min_ts_ns, max_ts_ns, row_count, last_updated_ns)
                SELECT %s, provider, source, "{spec.symbol_col}",
                       MIN("{spec.time_col}"), MAX("{spec.time_col}"), COUNT(*), %s
                FROM {table}
                GROUP BY provider, source, "{spec.symbol_col}"
                RETURNING 1
            """, [ds.value, _ns(now_utc())])
            rows = cur.fetchall()
        return len(rows)

    def gaps(self, dataset: Dataset | str, symbol: str, *,
             max_gap_seconds: float) -> pd.DataFrame:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        if spec.symbol_col is None:
            raise ValueError(f"{ds.value} has no symbol column")
        if max_gap_seconds < 0:
            raise ValueError("max_gap_seconds must be nonnegative")
        sql = f"""
            WITH ordered AS (
                SELECT DISTINCT "{spec.time_col}" AS ts
                FROM observations_{ds.value}
                WHERE "{spec.symbol_col}" = %s
            ), pairs AS (
                SELECT ts AS prev_ns, LEAD(ts) OVER (ORDER BY ts) AS next_ns
                FROM ordered
            )
            SELECT prev_ns, next_ns, (next_ns - prev_ns) / 1000000000.0 AS gap_seconds
            FROM pairs
            WHERE next_ns IS NOT NULL AND next_ns - prev_ns > %s
            ORDER BY prev_ns
        """
        with self._connection() as con, con.cursor() as cur:
            cur.execute(sql, [symbol, int(max_gap_seconds * 1_000_000_000)])
            columns = [c.name for c in cur.description]
            frame = pd.DataFrame(cur.fetchall(), columns=columns)
        for name in ("prev_ns", "next_ns"):
            frame[name.replace("_ns", "_ts")] = pd.to_datetime(frame.pop(name), unit="ns", utc=True)
        return frame[["prev_ts", "next_ts", "gap_seconds"]]

    # Bar aggregation only calls self.read()/self.write(), already ported --
    # reuse unified.py's implementation unchanged rather than duplicating it.
    _AGGREGATION_BUCKET_FREQ = UnifiedMarketDataDB._AGGREGATION_BUCKET_FREQ
    _EXPECTED_SOURCE_BAR_COUNT = UnifiedMarketDataDB._EXPECTED_SOURCE_BAR_COUNT
    aggregate_bars = UnifiedMarketDataDB.aggregate_bars

    def get_latest(self, dataset: Dataset | str, symbol: str, *,
                   providers: Sequence[str] | None = None) -> pd.Series | None:
        spec = get_spec(dataset)
        ds = Dataset(dataset)
        clauses = [f'"{spec.symbol_col}" = %s']
        params: list[Any] = [symbol]
        if providers:
            clauses.append(f'"provider" IN ({", ".join("%s" for _ in providers)})')
            params.extend(providers)
        where = " AND ".join(clauses)
        with self._connection() as con, con.cursor() as cur:
            cur.execute(f'SELECT MAX("{spec.time_col}") FROM observations_{ds.value} WHERE {where}', params)
            latest_ns = cur.fetchone()[0]
        if latest_ns is None:
            return None
        stamp = pd.Timestamp(int(latest_ns), unit="ns", tz="UTC")
        rows = self.read(dataset, symbols=[symbol], providers=providers,
                         start=stamp, end=stamp + pd.Timedelta(nanoseconds=1))
        if rows.empty:
            return None
        return rows.sort_values(spec.time_col).iloc[-1]

    # -- Task queue -----------------------------------------------------------

    def enqueue_task(self, provider: str, dataset: str, symbol: str, start: datetime, end: datetime, *,
                     timeframe: str | None = None, priority: int = 100, max_attempts: int = 5) -> int:
        now = _ns(now_utc())
        start_ns, end_ns = _ns(start), _ns(end)
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "SELECT id FROM tasks WHERE provider = %s AND dataset = %s AND symbol = %s "
                "AND timeframe IS NOT DISTINCT FROM %s AND start_ts_ns = %s AND end_ts_ns = %s "
                "AND status IN ('pending', 'leased', 'deferred')",
                [provider, dataset, symbol, timeframe, start_ns, end_ns],
            )
            existing = cur.fetchone()
            if existing:
                return int(existing[0])
            cur.execute(
                "INSERT INTO tasks (provider, dataset, symbol, timeframe, start_ts_ns, end_ts_ns, "
                "priority, max_attempts, available_at_ns, created_at_ns, updated_at_ns) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                [provider, dataset, symbol, timeframe, start_ns, end_ns, priority, max_attempts, 0, now, now],
            )
            return int(cur.fetchone()[0])

    def release_expired_leases(self) -> int:
        now = _ns(now_utc())
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "UPDATE tasks SET status = 'pending', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "updated_at_ns = %s WHERE status = 'leased' AND lease_expires_at_ns < %s RETURNING id",
                [now, now],
            )
            return len(cur.fetchall())

    def claim_tasks(self, worker_id: str, *, lease_seconds: float, limit: int = 1,
                    providers: Sequence[str] | None = None) -> list[dict[str, Any]]:
        self.release_expired_leases()
        now = _ns(now_utc())
        with self._connection() as con:
            # FOR UPDATE SKIP LOCKED's lock only lasts for the transaction
            # that takes it -- under autocommit, it would be released the
            # instant the SELECT itself committed, before the UPDATE below
            # could rely on it, defeating the point of using it: two workers
            # (each now on their own pooled connection, which is what makes
            # this actually concurrent) claiming at once must not select the
            # same task id before either commits its UPDATE.
            con.autocommit = False
            try:
                with con.cursor() as cur:
                    clauses = ["t.status IN ('pending', 'deferred')", "t.available_at_ns <= %s",
                               "(c.cooldown_until_ns IS NULL OR c.cooldown_until_ns <= %s)"]
                    params: list[Any] = [now, now]
                    if providers:
                        clauses.append(f"t.provider IN ({', '.join('%s' for _ in providers)})")
                        params.extend(providers)
                    cur.execute(
                        f"SELECT t.id FROM tasks t LEFT JOIN provider_cooldowns c ON c.provider = t.provider "
                        f"WHERE {' AND '.join(clauses)} "
                        "ORDER BY t.priority ASC, t.created_at_ns ASC LIMIT %s FOR UPDATE OF t SKIP LOCKED",
                        params + [limit],
                    )
                    ids = cur.fetchall()
                    if not ids:
                        con.commit()
                        return []
                    id_list = [row[0] for row in ids]
                    placeholders = ", ".join("%s" for _ in id_list)
                    lease_expires = now + int(lease_seconds * 1_000_000_000)
                    cur.execute(
                        f"UPDATE tasks SET status = 'leased', lease_owner = %s, lease_expires_at_ns = %s, "
                        f"attempt_count = attempt_count + 1, updated_at_ns = %s WHERE id IN ({placeholders})",
                        [worker_id, lease_expires, now] + id_list,
                    )
                    cur.execute(f"SELECT * FROM tasks WHERE id IN ({placeholders})", id_list)
                    columns = [c.name for c in cur.description]
                    frame = pd.DataFrame(cur.fetchall(), columns=columns)
                con.commit()
                return UnifiedMarketDataDB._task_rows(frame)
            except Exception:
                con.rollback()
                raise
            finally:
                con.autocommit = True

    def complete_task(self, task_id: int) -> None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "UPDATE tasks SET status = 'done', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "updated_at_ns = %s WHERE id = %s",
                [_ns(now_utc()), task_id],
            )

    def fail_task(self, task_id: int, error: str, *, retry: bool = True) -> None:
        now = _ns(now_utc())
        with self._connection() as con, con.cursor() as cur:
            cur.execute("SELECT attempt_count, max_attempts FROM tasks WHERE id = %s", [task_id])
            row = cur.fetchone()
            if row is None:
                return
            attempt_count, max_attempts = row
            next_status = "pending" if (retry and attempt_count < max_attempts) else "failed"
            cur.execute(
                "UPDATE tasks SET status = %s, lease_owner = NULL, lease_expires_at_ns = NULL, "
                "last_error = %s, updated_at_ns = %s WHERE id = %s",
                [next_status, error, now, task_id],
            )

    def defer_task(self, task_id: int, available_at: datetime, *, reason: str | None = None) -> None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "UPDATE tasks SET status = 'deferred', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "available_at_ns = %s, last_error = %s, updated_at_ns = %s WHERE id = %s",
                [_ns(available_at), reason, _ns(now_utc()), task_id],
            )

    def list_tasks(self, *, provider: str | None = None, dataset: str | None = None,
                   status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        clauses, params = [], []
        for col, value in (("provider", provider), ("dataset", dataset), ("status", status)):
            if value is not None:
                clauses.append(f"{col} = %s")
                params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                f"SELECT * FROM tasks{where} ORDER BY priority ASC, created_at_ns ASC LIMIT %s",
                params + [limit],
            )
            columns = [c.name for c in cur.description]
            frame = pd.DataFrame(cur.fetchall(), columns=columns)
        return UnifiedMarketDataDB._task_rows(frame)

    # -- Provider cooldowns -----------------------------------------------------

    def set_provider_cooldown(self, provider: str, until: datetime, *, reason: str | None = None) -> None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "INSERT INTO provider_cooldowns (provider, cooldown_until_ns, reason, updated_at_ns) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (provider) DO UPDATE SET "
                "cooldown_until_ns = excluded.cooldown_until_ns, reason = excluded.reason, "
                "updated_at_ns = excluded.updated_at_ns",
                [provider, _ns(until), reason, _ns(now_utc())],
            )

    def get_provider_cooldown(self, provider: str) -> dict[str, Any] | None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "SELECT provider, cooldown_until_ns, reason FROM provider_cooldowns WHERE provider = %s",
                [provider],
            )
            row = cur.fetchone()
        if row is None:
            return None
        cooldown_until = pd.Timestamp(int(row[1]), unit="ns", tz="UTC")
        if cooldown_until <= now_utc():
            return None
        return {"provider": row[0], "cooldown_until": cooldown_until.isoformat(), "reason": row[2]}

    def clear_provider_cooldown(self, provider: str) -> None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute("DELETE FROM provider_cooldowns WHERE provider = %s", [provider])

    # -- Provider capacity reservations ------------------------------------------

    def set_provider_reservation(self, provider: str, reserved_per_minute: float, *,
                                 owner: str, ttl_seconds: float) -> None:
        now = _ns(now_utc())
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "INSERT INTO provider_reservations (provider, owner, reserved_per_minute, expires_at_ns, "
                "updated_at_ns) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (provider) DO UPDATE SET "
                "owner = excluded.owner, reserved_per_minute = excluded.reserved_per_minute, "
                "expires_at_ns = excluded.expires_at_ns, updated_at_ns = excluded.updated_at_ns",
                [provider, owner, reserved_per_minute, now + int(ttl_seconds * 1_000_000_000), now],
            )

    def get_provider_reservation(self, provider: str) -> dict[str, Any] | None:
        with self._connection() as con, con.cursor() as cur:
            cur.execute(
                "SELECT provider, owner, reserved_per_minute, expires_at_ns FROM provider_reservations "
                "WHERE provider = %s",
                [provider],
            )
            row = cur.fetchone()
        if row is None:
            return None
        if int(row[3]) <= _ns(now_utc()):
            return None
        return {"provider": row[0], "owner": row[1], "reserved_per_minute": float(row[2])}

    def monitoring_status(self, *, recent_failures_limit: int = 20) -> dict[str, Any]:
        now = _ns(now_utc())
        with self._connection() as con, con.cursor() as cur:
            cur.execute("SELECT provider, dataset, status, COUNT(*) FROM tasks GROUP BY provider, dataset, status")
            task_counts = cur.fetchall()
            cur.execute(
                "SELECT provider, cooldown_until_ns, reason FROM provider_cooldowns WHERE cooldown_until_ns > %s",
                [now],
            )
            cooldowns = cur.fetchall()
            cur.execute(
                "SELECT provider, owner, reserved_per_minute FROM provider_reservations WHERE expires_at_ns > %s",
                [now],
            )
            reservations = cur.fetchall()
            cur.execute(
                "SELECT dataset, provider, source, error, started_at_ns FROM ingestion_runs "
                "WHERE status = 'error' ORDER BY started_at_ns DESC LIMIT %s",
                [recent_failures_limit],
            )
            failures = cur.fetchall()
            cur.execute("SELECT pg_database_size(current_database())")
            db_bytes = int(cur.fetchone()[0])
        return {
            "database_bytes": db_bytes,
            "task_counts": [
                {"provider": p, "dataset": d, "status": s, "count": int(n)}
                for p, d, s, n in task_counts
            ],
            "pending_work": sum(int(n) for _, _, s, n in task_counts if s in ("pending", "deferred")),
            "provider_cooldowns": [
                {"provider": p, "cooldown_until": pd.Timestamp(int(u), unit="ns", tz="UTC").isoformat(),
                 "reason": r}
                for p, u, r in cooldowns
            ],
            "provider_reservations": [
                {"provider": p, "owner": o, "reserved_per_minute": float(r)} for p, o, r in reservations
            ],
            "recent_failures": [
                {"dataset": ds, "provider": p, "source": src, "error": err,
                 "started_at": pd.Timestamp(int(ts), unit="ns", tz="UTC").isoformat()}
                for ds, p, src, err, ts in failures
            ],
        }
