"""Single-file DuckDB market data store.

Writes are idempotent: a row identical to one already stored (same primary key
and same value columns) is silently skipped rather than duplicated, so a retried
or re-run ingestion batch doesn't inflate storage. A correction or financial
restatement keeps the same primary key but changes a value column, so it is
still inserted as a new row -- read-time `dedup` ("exact"/"canonical") then
picks which version of a given key a query sees.
"""
from __future__ import annotations

import threading
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from .schema import Dataset, DatasetSpec, get_spec
from .timestamps import now_utc, parse_utc_series

RecordsLike = Sequence[Mapping[str, Any]] | pd.DataFrame | pa.Table


@dataclass
class UnifiedDBConfig:
    """Configuration for the unified DuckDB file."""

    path: Path = field(default_factory=lambda: Path("./unified-data/market_data.duckdb"))
    memory_limit: str = "512MB"
    threads: int = 2

    def __post_init__(self) -> None:
        self.path = Path(self.path).expanduser().resolve()


def _sql_type(field: pa.Field) -> str:
    kind = field.type
    if pa.types.is_string(kind):
        return "VARCHAR"
    if pa.types.is_float64(kind):
        return "DOUBLE"
    if pa.types.is_int64(kind):
        return "BIGINT"
    if pa.types.is_int32(kind):
        return "INTEGER"
    if pa.types.is_boolean(kind):
        return "BOOLEAN"
    if pa.types.is_date32(kind):
        return "DATE"
    if pa.types.is_timestamp(kind):
        # Epoch nanoseconds retain the precision of trades and quotes. DuckDB
        # TIMESTAMPTZ and Python datetime both round to microseconds.
        return "BIGINT"
    raise TypeError(f"unsupported field type: {field}")


def _ns(value: Any) -> int:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    return int(stamp.value)


def _prepared_table(spec: DatasetSpec, records: RecordsLike, provider: str, source: str) -> pa.Table:
    if isinstance(records, pa.Table):
        df = records.to_pandas()
    elif isinstance(records, pd.DataFrame):
        df = records.copy()
    else:
        df = pd.DataFrame(list(records))
    if df.empty:
        return pa.Table.from_pylist([], schema=spec.schema)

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
            df[col_field.name] = parse_utc_series(df[col_field.name])
        elif pa.types.is_date32(col_field.type):
            df[col_field.name] = parse_utc_series(df[col_field.name]).dt.date
    return pa.Table.from_pandas(df[[f.name for f in spec.schema]], schema=spec.schema, preserve_index=False)


def _storage_table(table: pa.Table, spec: DatasetSpec) -> pa.Table:
    arrays = []
    for col_field in spec.schema:
        col = table.column(col_field.name)
        if pa.types.is_timestamp(col_field.type):
            values = pc.cast(col, pa.int64())
            if col_field.type.unit == "us":
                values = pc.multiply(values, 1000)
            arrays.append(values)
        else:
            arrays.append(col)
    return pa.Table.from_arrays(arrays, names=spec.schema.names)


class UnifiedMarketDataDB:
    """One DuckDB file containing all market observations and operational metadata.

    Use one process per file. The existing HTTP service has one worker; this
    prototype intentionally does not replace that service or its live data.
    """

    def __init__(self, config: UnifiedDBConfig | None = None):
        self.config = config or UnifiedDBConfig()
        self.config.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = duckdb.connect(str(self.config.path))
        self._con.execute(f"SET memory_limit='{self.config.memory_limit}'")
        self._con.execute(f"SET threads={int(self.config.threads)}")
        self._init_schema()

    def _read_cursor(self):
        """A fresh DuckDB cursor for one read-only query.

        DuckDB cursors on the same connection run concurrently without
        blocking each other (verified: a long read on one cursor does not
        delay a short read on another), so read-only methods use this
        instead of self._lock. Writes still serialize on self._lock --
        that lock protects write atomicity/idempotency, not just DuckDB's
        single-connection thread-safety, so it stays as-is for writers.
        """
        return self._con.cursor()

    def _init_schema(self) -> None:
        self._con.execute("CREATE SEQUENCE IF NOT EXISTS observation_id START 1")
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS ingestion_runs (
                id BIGINT PRIMARY KEY DEFAULT nextval('observation_id'),
                dataset VARCHAR NOT NULL, provider VARCHAR NOT NULL,
                source VARCHAR NOT NULL, rows_written BIGINT NOT NULL,
                status VARCHAR NOT NULL, error VARCHAR,
                started_at_ns BIGINT NOT NULL, completed_at_ns BIGINT NOT NULL
            )
        """)
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS coverage (
                dataset VARCHAR NOT NULL, provider VARCHAR NOT NULL,
                source VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
                min_ts_ns BIGINT NOT NULL, max_ts_ns BIGINT NOT NULL,
                row_count BIGINT NOT NULL, last_updated_ns BIGINT NOT NULL,
                PRIMARY KEY (dataset, provider, source, symbol)
            )
        """)
        self._con.execute("""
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
        self._con.execute("ALTER TABLE migrated_files ADD COLUMN IF NOT EXISTS modified_at_ns BIGINT DEFAULT 0")
        self._con.execute("CREATE SEQUENCE IF NOT EXISTS task_id START 1")
        self._con.execute("""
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
        self._con.execute(
            "CREATE INDEX IF NOT EXISTS tasks_claim ON tasks (status, provider, priority, available_at_ns)"
        )
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS provider_cooldowns (
                provider VARCHAR PRIMARY KEY,
                cooldown_until_ns BIGINT NOT NULL,
                reason VARCHAR,
                updated_at_ns BIGINT NOT NULL
            )
        """)
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS provider_reservations (
                provider VARCHAR PRIMARY KEY,
                owner VARCHAR NOT NULL,
                reserved_per_minute DOUBLE NOT NULL,
                expires_at_ns BIGINT NOT NULL,
                updated_at_ns BIGINT NOT NULL
            )
        """)
        for ds in Dataset:
            spec = get_spec(ds)
            fields = ", ".join(f'"{f.name}" {_sql_type(f)}' for f in spec.schema)
            table = f"observations_{ds.value}"
            self._con.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                "_observation_id BIGINT PRIMARY KEY DEFAULT nextval('observation_id'), "
                "_origin_rank INTEGER NOT NULL DEFAULT 3, "
                "_migration_file VARCHAR, "
                f"{fields})"
            )
            self._con.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS _origin_rank INTEGER DEFAULT 3")
            self._con.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS _migration_file VARCHAR")
            # A dataset's schema in schema.py can gain a new nullable field
            # (e.g. REFERENCE's backfill_group) after a table already exists
            # on disk; CREATE TABLE IF NOT EXISTS alone would silently skip
            # it, so every field is also migrated in individually.
            for f in spec.schema:
                self._con.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS "{f.name}" {_sql_type(f)}')
            if spec.symbol_col:
                self._con.execute(
                    f'CREATE INDEX IF NOT EXISTS {table}_symbol_time '
                    f'ON {table} ("{spec.symbol_col}", "{spec.time_col}")'
                )

    def write(self, dataset: Dataset | str, records: RecordsLike, *, provider: str, source: str) -> int:
        ds = Dataset(dataset)
        spec = get_spec(ds)
        started = _ns(now_utc())
        # Schema validation and the pandas/pyarrow conversion are pure CPU work
        # on this call's own arguments -- done outside the lock so concurrent
        # writers (FastAPI runs sync endpoints in a thread pool) can prep their
        # batches in parallel and only serialize on the actual DuckDB commands.
        try:
            batch = _prepared_table(spec, records, provider, source)
            stored = _storage_table(batch, spec)
        except Exception as exc:
            with self._lock:
                self._record_run(ds, provider, source, 0, "error", str(exc), started)
            raise
        with self._lock:
            in_transaction = False
            try:
                self._con.execute("BEGIN TRANSACTION")
                in_transaction = True
                rows_written = 0
                if batch.num_rows:
                    self._con.register("_unified_batch", stored)
                    try:
                        names = ", ".join(f'"{n}"' for n in spec.schema.names)
                        to_insert = self._con.sql(
                            f"SELECT DISTINCT {names} FROM _unified_batch s "
                            f"WHERE NOT EXISTS ({self._duplicate_predicate(ds, spec)})"
                        ).to_arrow_table()
                    finally:
                        self._con.unregister("_unified_batch")
                    rows_written = to_insert.num_rows
                    if rows_written:
                        self._con.register("_to_insert", to_insert)
                        try:
                            self._con.execute(
                                f"INSERT INTO observations_{ds.value} ({names}) "
                                f"SELECT {names} FROM _to_insert"
                            )
                        finally:
                            self._con.unregister("_to_insert")
                        if spec.symbol_col:
                            self._update_coverage(ds, spec, to_insert, provider, source)
                self._record_run(ds, provider, source, rows_written, "ok", None, started)
                self._con.execute("COMMIT")
                in_transaction = False
                return rows_written
            except Exception as exc:
                if in_transaction:
                    self._con.execute("ROLLBACK")
                self._record_run(ds, provider, source, 0, "error", str(exc), started)
                raise

    def _duplicate_predicate(self, ds: Dataset, spec: DatasetSpec) -> str:
        """EXISTS subquery text matching a batch row 's' against an already-stored
        row 't' that is identical in every way that matters: same primary key AND
        same value columns. ingested_at and raw are excluded -- a re-send of the
        same observation naturally gets a fresh ingested_at, and raw is the
        unprocessed payload, not a value. A correction or restatement keeps the
        same primary key but changes a value column, so it still compares unequal
        here and is inserted as a new row, same as today.
        """
        pk_cols = set(spec.primary_key)
        value_cols = [n for n in spec.schema.names if n not in pk_cols and n not in ("ingested_at", "raw")]
        # IS NOT DISTINCT FROM throughout, not plain '=': a nullable primary-key
        # column (e.g. financial_statements/earnings' period_end_date) would
        # otherwise never match between two NULLs ('NULL = NULL' is NULL, not
        # TRUE, in SQL), silently defeating idempotency for exactly the rows
        # that most need it -- a provider that can't supply period_end at all.
        pk_match = " AND ".join(f't."{c}" IS NOT DISTINCT FROM s."{c}"' for c in spec.primary_key)
        value_match = " AND ".join(f't."{c}" IS NOT DISTINCT FROM s."{c}"' for c in value_cols)
        predicate = pk_match if not value_cols else f"{pk_match} AND {value_match}"
        return f"SELECT 1 FROM observations_{ds.value} t WHERE {predicate}"

    def _record_run(self, ds: Dataset, provider: str, source: str, rows: int,
                    status: str, error: str | None, started: int) -> None:
        self._con.execute(
            "INSERT INTO ingestion_runs (dataset, provider, source, rows_written, status, error, "
            "started_at_ns, completed_at_ns) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [ds.value, provider, source, rows, status, error, started, _ns(now_utc())],
        )

    def _update_coverage(self, ds: Dataset, spec: DatasetSpec, stored: pa.Table,
                         provider: str, source: str) -> None:
        symbol_name = spec.symbol_col
        assert symbol_name is not None
        frame = stored.select([symbol_name, spec.time_col]).to_pandas()
        for symbol, rows in frame.groupby(symbol_name):
            minimum = int(rows[spec.time_col].min())
            maximum = int(rows[spec.time_col].max())
            self._con.execute("""
                INSERT INTO coverage VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (dataset, provider, source, symbol) DO UPDATE SET
                    min_ts_ns = LEAST(coverage.min_ts_ns, excluded.min_ts_ns),
                    max_ts_ns = GREATEST(coverage.max_ts_ns, excluded.max_ts_ns),
                    row_count = coverage.row_count + excluded.row_count,
                    last_updated_ns = excluded.last_updated_ns
            """, [ds.value, provider, source, str(symbol), minimum, maximum, len(rows), _ns(now_utc())])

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
            clauses.append(f'"{spec.symbol_col}" IN ({", ".join("?" for _ in symbols)})')
            params.extend(symbols)
        for values, field_name in ((providers, "provider"), (sources, "source")):
            if values:
                clauses.append(f'"{field_name}" IN ({", ".join("?" for _ in values)})')
                params.extend(values)
        if timeframes:
            if "timeframe" not in spec.schema.names:
                raise ValueError(f"{ds.value} has no timeframe column")
            clauses.append(f'"timeframe" IN ({", ".join("?" for _ in timeframes)})')
            params.extend(timeframes)
        if start is not None:
            clauses.append(f'"{spec.time_col}" >= ?')
            params.append(_ns(start))
        if end is not None:
            clauses.append(f'"{spec.time_col}" < ?')
            params.append(_ns(end))
        if as_of is not None:
            clauses.append('"ingested_at" <= ?')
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
            sql = (f"SELECT {fields} FROM {table}{where} "
                   f"QUALIFY ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY {order}) = 1")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        result = self._read_cursor().execute(sql, params).fetchdf()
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
            sql = f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(keys)} FROM {table})"
        else:
            raise ValueError(f"unknown dedup mode: {dedup}")
        return int(self._read_cursor().execute(sql).fetchone()[0])

    def coverage(self, dataset: Dataset | str | None = None,
                 symbol: str | None = None) -> pd.DataFrame:
        clauses, params = [], []
        if dataset is not None:
            clauses.append("dataset = ?")
            params.append(Dataset(dataset).value)
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(symbol)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        frame = self._read_cursor().execute(f"SELECT * FROM coverage{where}", params).fetchdf()
        for col in ("min_ts_ns", "max_ts_ns", "last_updated_ns"):
            frame[col[:-3]] = pd.to_datetime(frame.pop(col), unit="ns", utc=True)
        return frame

    def migration_status(self) -> list[dict[str, Any]]:
        """Compare committed source-file rows with rows in each target table."""
        cur = self._read_cursor()
        ledger = {dataset: (int(files), int(rows)) for dataset, files, rows in
                  cur.execute("SELECT dataset, COUNT(*), COALESCE(SUM(row_count), 0) "
                             "FROM migrated_files GROUP BY dataset").fetchall()}
        results = []
        for ds in Dataset:
            migrated_rows = int(cur.execute(
                f"SELECT COUNT(*) FROM observations_{ds.value} "
                "WHERE _migration_file IS NOT NULL"
            ).fetchone()[0])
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
        cur = self._read_cursor()
        totals = cur.execute(
            f"SELECT COUNT(*), COALESCE(SUM(n), 0) FROM ({sql})"
        ).fetchone()
        sample = cur.execute(sql + " LIMIT ?", [sample_limit]).fetchdf()
        return {"duplicate_keys": int(totals[0]), "duplicate_rows": int(totals[1]),
                "sample": sample.to_dict(orient="records")}

    def remove_duplicate_observations(self, dataset: Dataset | str, symbol: str | None = None) -> int:
        """Permanently delete exact duplicate rows (identical across every
        stored column, not just the primary key) from a dataset table,
        keeping the lowest _observation_id of each group.

        Deliberately narrower than write()'s write-time idempotency check:
        this only ever removes a row that is a byte-for-byte repeat of
        another, including ingested_at, so it can never be mistaken for
        deleting one half of a legitimate correction/restatement (which
        differs in a value column) or two otherwise-identical re-ingestions
        that happened to get different ingested_at stamps -- either of
        those must survive this cleanup unchanged. This exists to clean up
        bloat accumulated by re-run/retried batches before write()'s
        idempotency check existed; new writes no longer create these.

        `symbol`, when given, scopes the GROUP BY to one symbol's rows via a
        WHERE filter evaluated before grouping -- bounds memory to that
        symbol's subset instead of materializing a GROUP BY over the whole
        table at once, which OOM'd DuckDB's configured memory_limit on a
        multi-million-row dataset (quotes) in practice. See
        remove_duplicate_observations_all_symbols for the whole-dataset,
        memory-safe version that loops over this per symbol.
        """
        ds = Dataset(dataset)
        spec = get_spec(ds)
        table = f"observations_{ds.value}"
        cols = ", ".join(f'"{n}"' for n in spec.schema.names)
        scope = ""
        params: list[Any] = []
        if symbol is not None:
            if spec.symbol_col is None:
                raise ValueError(f"{ds.value} has no symbol column")
            scope = f'"{spec.symbol_col}" = ? AND '
            params = [symbol]
        with self._lock:
            deleted = self._con.execute(
                f"DELETE FROM {table} WHERE {scope}_observation_id NOT IN "
                f"(SELECT MIN(_observation_id) FROM {table} WHERE {scope}TRUE GROUP BY {cols}) "
                "RETURNING _observation_id",
                params + params,
            ).fetchall()
        return len(deleted)

    def remove_duplicate_observations_all_symbols(self, dataset: Dataset | str) -> int:
        """Memory-safe whole-dataset duplicate cleanup: processes one symbol
        at a time (see remove_duplicate_observations) instead of GROUPing BY
        over every row in the table in a single query. Also releases the
        write lock between symbols, so a long cleanup run doesn't starve
        concurrent backfill/live writers for its whole duration.
        """
        ds = Dataset(dataset)
        spec = get_spec(ds)
        if spec.symbol_col is None:
            return self.remove_duplicate_observations(ds)
        with self._lock:
            symbols = [row[0] for row in self._con.execute(
                f'SELECT DISTINCT "{spec.symbol_col}" FROM observations_{ds.value}'
            ).fetchall()]
        total = 0
        for symbol in symbols:
            total += self.remove_duplicate_observations(ds, symbol=symbol)
        return total

    def delete_provider_observations(self, dataset: Dataset | str, provider: str) -> int:
        """Delete every row for one provider in a dataset -- a full reset,
        not a dedup pass. For when a provider's past ingestion is known to
        be wrong in a way no narrower repair can fix (e.g. SEC EDGAR's
        financial_statements/earnings rows written before period_end_date
        existed are now ambiguous: two different values share the same key,
        and nothing in storage says which was ever meant to be which), so
        the only correct recovery is to clear that provider's rows and
        re-run its backfill against the fixed write path. Other providers'
        rows in the same dataset are untouched.
        """
        ds = Dataset(dataset)
        table = f"observations_{ds.value}"
        with self._lock:
            deleted = self._con.execute(
                f'DELETE FROM {table} WHERE provider = ? RETURNING _observation_id',
                [provider],
            ).fetchall()
        return len(deleted)

    def recompute_coverage(self, dataset: Dataset | str) -> int:
        """Rebuild this dataset's `coverage` rows directly from its
        observations table, replacing the incrementally-accumulated values.

        Needed after remove_duplicate_observations: coverage.row_count was
        incremented once per write, including the now-removed duplicates,
        so only a from-scratch recompute makes it accurate again.
        """
        ds = Dataset(dataset)
        spec = get_spec(ds)
        if spec.symbol_col is None:
            return 0
        table = f"observations_{ds.value}"
        with self._lock:
            self._con.execute("DELETE FROM coverage WHERE dataset = ?", [ds.value])
            rows = self._con.execute(f"""
                INSERT INTO coverage (dataset, provider, source, symbol,
                                     min_ts_ns, max_ts_ns, row_count, last_updated_ns)
                SELECT ?, provider, source, "{spec.symbol_col}",
                       MIN("{spec.time_col}"), MAX("{spec.time_col}"), COUNT(*), ?
                FROM {table}
                GROUP BY provider, source, "{spec.symbol_col}"
                RETURNING 1
            """, [ds.value, _ns(now_utc())]).fetchall()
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
                WHERE "{spec.symbol_col}" = ?
            ), pairs AS (
                SELECT ts AS prev_ns, LEAD(ts) OVER (ORDER BY ts) AS next_ns
                FROM ordered
            )
            SELECT prev_ns, next_ns, (next_ns - prev_ns) / 1000000000.0 AS gap_seconds
            FROM pairs
            WHERE next_ns IS NOT NULL AND next_ns - prev_ns > ?
            ORDER BY prev_ns
        """
        frame = self._read_cursor().execute(sql, [symbol, int(max_gap_seconds * 1_000_000_000)]).fetchdf()
        for name in ("prev_ns", "next_ns"):
            frame[name.replace("_ns", "_ts")] = pd.to_datetime(frame.pop(name), unit="ns", utc=True)
        return frame[["prev_ts", "next_ts", "gap_seconds"]]

    # -- Bar aggregation (req 6) ----------------------------------------------
    # Deriving e.g. 1Hour/1Day bars from already-fetched 1Min bars avoids a
    # second round of provider requests for the same underlying price history
    # at a coarser resolution. Only two targets are supported for now --
    # 1Hour and 1Day -- since those are what backfill's own standard group
    # requests separately today (see Data_Ingestion/.../groups/standard.py).

    _AGGREGATION_BUCKET_FREQ = {"1Hour": "h", "1Day": "D"}
    # A full regular session's bar count at the SOURCE resolution, used as the
    # completeness denominator. No real exchange-calendar dependency yet (see
    # the method docstring) -- this is a fixed NYSE-regular-session estimate,
    # not a live calendar lookup, so a holiday-shortened session is simply
    # under-covered and skipped rather than mis-aggregated.
    _EXPECTED_SOURCE_BAR_COUNT = {
        ("1Min", "1Hour"): 60, ("5Min", "1Hour"): 12, ("15Min", "1Hour"): 4,
        ("1Min", "1Day"): 390, ("5Min", "1Day"): 78, ("15Min", "1Day"): 26, ("1Hour", "1Day"): 7,
    }

    def aggregate_bars(self, symbol: str, from_timeframe: str, to_timeframe: str,
                       start: datetime, end: datetime, *, session_timezone: str = "America/New_York",
                       min_completeness: float = 0.5) -> int:
        """Derive `to_timeframe` bars from already-stored `from_timeframe` bars
        for one symbol over [start, end), instead of fetching that resolution
        from a provider.

        Written with provider=f"aggregated_from_{from_timeframe}" and
        source="aggregated" so an aggregated bar is never confused with an
        authentic provider feed (req 6's "feed consistency"): canonical
        read-time dedup (schema.py's BARS source_priority) always prefers a
        real provider's own bar at the same symbol/timeframe/timestamp over
        an aggregated one -- "aggregated" isn't in source_priority, so it
        sorts last -- meaning these only fill in where the real provider has
        no data at that resolution, never silently override it.

        A bucket is skipped (not aggregated) when its source bar count is
        below `min_completeness` of a full regular session (see
        _EXPECTED_SOURCE_BAR_COUNT) -- req 6's "data completeness" check.
        `vwap` here is a volume-weighted average of the source bars' close
        prices, an approximation (true VWAP needs trade-level data, not
        bars) -- good enough for feature use, not interchangeable with a
        provider's own tick-level vwap.
        """
        if to_timeframe not in self._AGGREGATION_BUCKET_FREQ:
            raise ValueError(f"unsupported aggregation target: {to_timeframe!r}")
        expected = self._EXPECTED_SOURCE_BAR_COUNT.get((from_timeframe, to_timeframe))
        if expected is None:
            raise ValueError(f"no aggregation path from {from_timeframe!r} to {to_timeframe!r}")

        source = self.read(Dataset.BARS, symbols=[symbol], start=start, end=end, dedup="canonical",
                           columns=["asset_class", "timeframe", "timestamp", "open", "high", "low",
                                    "close", "volume", "trade_count", "vwap"])
        source = source[source["timeframe"] == from_timeframe]
        if source.empty:
            return 0

        local_ts = source["timestamp"].dt.tz_convert(session_timezone)
        bucket = local_ts.dt.floor(self._AGGREGATION_BUCKET_FREQ[to_timeframe])
        asset_class = source["asset_class"].iloc[0]

        rows: list[dict[str, Any]] = []
        for bucket_ts, group in source.assign(_bucket=bucket).groupby("_bucket"):
            if len(group) < expected * min_completeness:
                continue
            ordered = group.sort_values("timestamp")
            volume = float(ordered["volume"].sum())
            trade_count = ordered["trade_count"]
            rows.append({
                "symbol": symbol, "asset_class": asset_class, "timeframe": to_timeframe,
                "timestamp": bucket_ts.tz_convert("UTC"),
                "open": float(ordered["open"].iloc[0]), "high": float(ordered["high"].max()),
                "low": float(ordered["low"].min()), "close": float(ordered["close"].iloc[-1]),
                "volume": volume,
                "trade_count": int(trade_count.sum()) if trade_count.notna().any() else None,
                "vwap": float((ordered["close"] * ordered["volume"]).sum() / volume) if volume else None,
            })
        if not rows:
            return 0
        return self.write(Dataset.BARS, rows, provider=f"aggregated_from_{from_timeframe}", source="aggregated")

    def get_latest(self, dataset: Dataset | str, symbol: str, *,
                   providers: Sequence[str] | None = None) -> pd.Series | None:
        spec = get_spec(dataset)
        ds = Dataset(dataset)
        clauses = [f'"{spec.symbol_col}" = ?']
        params: list[Any] = [symbol]
        if providers:
            clauses.append(f'"provider" IN ({", ".join("?" for _ in providers)})')
            params.extend(providers)
        where = " AND ".join(clauses)
        latest_ns = self._read_cursor().execute(
            f'SELECT MAX("{spec.time_col}") FROM observations_{ds.value} WHERE {where}',
            params,
        ).fetchone()[0]
        if latest_ns is None:
            return None
        # Only deduplicate rows at the newest event timestamp. This avoids
        # materialising a symbol's entire history for a latest-row request.
        stamp = pd.Timestamp(int(latest_ns), unit="ns", tz="UTC")
        rows = self.read(dataset, symbols=[symbol], providers=providers,
                         start=stamp, end=stamp + pd.Timedelta(nanoseconds=1))
        if rows.empty:
            return None
        return rows.sort_values(spec.time_col).iloc[-1]

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def backup(self, destination: Path) -> Path:
        """Checkpoint and copy a consistent snapshot while writes are blocked.

        The destination must be outside the live DB path. A temporary file is
        validated and atomically renamed, so a failed copy cannot look complete.
        """
        destination = Path(destination).expanduser().resolve()
        if destination == self.config.path:
            raise ValueError("backup destination must differ from the live database")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise FileExistsError(destination)
        temporary = destination.with_name(destination.name + ".partial")
        if temporary.exists():
            raise FileExistsError(temporary)
        with self._lock:
            try:
                self._con.execute("CHECKPOINT")
                shutil.copyfile(self.config.path, temporary)
                with temporary.open("rb") as copied:
                    os.fsync(copied.fileno())
                # Opening the copy catches an unreadable or incomplete file
                # before it becomes a named backup.
                check = duckdb.connect(str(temporary), read_only=True)
                try:
                    check.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone()
                    check.execute("SELECT COUNT(*) FROM migrated_files").fetchone()
                finally:
                    check.close()
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        return destination

    # -- Task queue ---------------------------------------------------------
    # Persistent ingestion task queue: one row per (provider, dataset, symbol,
    # timeframe, date range) unit of work. Backfill and live ingestion Jobs
    # claim tasks instead of iterating a hardcoded symbol list in-process, so
    # progress, retries, deferrals (e.g. a provider cooldown, see below) and
    # worker-crash recovery (an expired lease becomes claimable again) are all
    # visible here rather than only in a Job's own short-lived memory.

    def enqueue_task(self, provider: str, dataset: str, symbol: str, start: datetime, end: datetime, *,
                     timeframe: str | None = None, priority: int = 100, max_attempts: int = 5) -> int:
        """Insert a task, or return the id of an equivalent one already queued
        (same provider/dataset/symbol/timeframe/range and not yet finished).
        Idempotent so re-running a group/CLI script doesn't pile up duplicates.
        """
        now = _ns(now_utc())
        start_ns, end_ns = _ns(start), _ns(end)
        with self._lock:
            existing = self._con.execute(
                "SELECT id FROM tasks WHERE provider = ? AND dataset = ? AND symbol = ? "
                "AND timeframe IS NOT DISTINCT FROM ? AND start_ts_ns = ? AND end_ts_ns = ? "
                "AND status IN ('pending', 'leased', 'deferred')",
                [provider, dataset, symbol, timeframe, start_ns, end_ns],
            ).fetchone()
            if existing:
                return int(existing[0])
            row = self._con.execute(
                "INSERT INTO tasks (provider, dataset, symbol, timeframe, start_ts_ns, end_ts_ns, "
                "priority, max_attempts, available_at_ns, created_at_ns, updated_at_ns) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                [provider, dataset, symbol, timeframe, start_ns, end_ns, priority, max_attempts, 0, now, now],
            ).fetchone()
            return int(row[0])

    def release_expired_leases(self) -> int:
        """Return leased-but-stale tasks (worker crashed/killed without
        completing or failing them) to 'pending' so another worker can claim
        them. Safe to call on every claim and/or on a periodic sweep.
        """
        now = _ns(now_utc())
        with self._lock:
            rows = self._con.execute(
                "UPDATE tasks SET status = 'pending', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "updated_at_ns = ? WHERE status = 'leased' AND lease_expires_at_ns < ? RETURNING id",
                [now, now],
            ).fetchall()
            return len(rows)

    def claim_tasks(self, worker_id: str, *, lease_seconds: float, limit: int = 1,
                    providers: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """Atomically lease up to `limit` eligible tasks to `worker_id`.

        Eligible: status pending/deferred, due (available_at_ns <= now -- a
        deferral or a retry backoff can push this into the future), and for a
        provider not currently in cooldown (see set_provider_cooldown). Ordered
        by priority ascending (lower runs first) then age, so e.g. live-vs-
        backfill or Alpaca-vs-LSE priority policy is just a priority number the
        enqueuing caller picks (see req 4/13 -- this method only enforces order).
        """
        self.release_expired_leases()
        now = _ns(now_utc())
        with self._lock:
            clauses = ["t.status IN ('pending', 'deferred')", "t.available_at_ns <= ?",
                       "(c.cooldown_until_ns IS NULL OR c.cooldown_until_ns <= ?)"]
            params: list[Any] = [now, now]
            if providers:
                clauses.append(f"t.provider IN ({', '.join('?' for _ in providers)})")
                params.extend(providers)
            ids = self._con.execute(
                f"SELECT t.id FROM tasks t LEFT JOIN provider_cooldowns c ON c.provider = t.provider "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY t.priority ASC, t.created_at_ns ASC LIMIT ?",
                params + [limit],
            ).fetchall()
            if not ids:
                return []
            id_list = [row[0] for row in ids]
            placeholders = ", ".join("?" for _ in id_list)
            lease_expires = now + int(lease_seconds * 1_000_000_000)
            self._con.execute(
                f"UPDATE tasks SET status = 'leased', lease_owner = ?, lease_expires_at_ns = ?, "
                f"attempt_count = attempt_count + 1, updated_at_ns = ? WHERE id IN ({placeholders})",
                [worker_id, lease_expires, now] + id_list,
            )
            frame = self._con.execute(f"SELECT * FROM tasks WHERE id IN ({placeholders})", id_list).fetchdf()
        return self._task_rows(frame)

    def complete_task(self, task_id: int) -> None:
        with self._lock:
            self._con.execute(
                "UPDATE tasks SET status = 'done', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "updated_at_ns = ? WHERE id = ?",
                [_ns(now_utc()), task_id],
            )

    def fail_task(self, task_id: int, error: str, *, retry: bool = True) -> None:
        """Mark a claimed task's attempt as failed. If `retry` and attempts
        remain, it goes back to 'pending' for another worker to pick up;
        otherwise it's terminal ('failed') and stops being claimed.
        """
        now = _ns(now_utc())
        with self._lock:
            row = self._con.execute(
                "SELECT attempt_count, max_attempts FROM tasks WHERE id = ?", [task_id]
            ).fetchone()
            if row is None:
                return
            attempt_count, max_attempts = row
            next_status = "pending" if (retry and attempt_count < max_attempts) else "failed"
            self._con.execute(
                "UPDATE tasks SET status = ?, lease_owner = NULL, lease_expires_at_ns = NULL, "
                "last_error = ?, updated_at_ns = ? WHERE id = ?",
                [next_status, error, now, task_id],
            )

    def defer_task(self, task_id: int, available_at: datetime, *, reason: str | None = None) -> None:
        """Checkpoint a claimed task's progress elsewhere first, then call
        this to put it back in the queue, not claimable again until
        `available_at` (e.g. a provider's actual quota-reset time). Unlike
        fail_task, this does not consume a retry attempt -- deferral is
        expected, not an error.
        """
        with self._lock:
            self._con.execute(
                "UPDATE tasks SET status = 'deferred', lease_owner = NULL, lease_expires_at_ns = NULL, "
                "available_at_ns = ?, last_error = ?, updated_at_ns = ? WHERE id = ?",
                [_ns(available_at), reason, _ns(now_utc()), task_id],
            )

    def list_tasks(self, *, provider: str | None = None, dataset: str | None = None,
                   status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        clauses, params = [], []
        for col, value in (("provider", provider), ("dataset", dataset), ("status", status)):
            if value is not None:
                clauses.append(f"{col} = ?")
                params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        frame = self._read_cursor().execute(
            f"SELECT * FROM tasks{where} ORDER BY priority ASC, created_at_ns ASC LIMIT ?",
            params + [limit],
        ).fetchdf()
        return self._task_rows(frame)

    @staticmethod
    def _task_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
        if frame.empty:
            return []
        out = frame.to_dict(orient="records")
        for row in out:
            for key in ("start_ts_ns", "end_ts_ns", "available_at_ns", "lease_expires_at_ns",
                       "created_at_ns", "updated_at_ns"):
                if row.get(key) is not None:
                    row[key.replace("_ns", "")] = pd.Timestamp(int(row[key]), unit="ns", tz="UTC").isoformat()
        return out

    # -- Provider cooldowns ---------------------------------------------------
    # Persistent, not in-process: a provider's daily-quota exhaustion must
    # survive the worker that discovered it exiting, and be visible to every
    # other worker (live and backfill, any provider group's Job) immediately,
    # not just the process that hit the limit. This replaces blocking
    # in-process retry/sleep loops for quota exhaustion specifically (ordinary
    # transient errors still use retry.py's short backoff).

    def set_provider_cooldown(self, provider: str, until: datetime, *, reason: str | None = None) -> None:
        with self._lock:
            self._con.execute(
                "INSERT INTO provider_cooldowns (provider, cooldown_until_ns, reason, updated_at_ns) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (provider) DO UPDATE SET "
                "cooldown_until_ns = excluded.cooldown_until_ns, reason = excluded.reason, "
                "updated_at_ns = excluded.updated_at_ns",
                [provider, _ns(until), reason, _ns(now_utc())],
            )

    def get_provider_cooldown(self, provider: str) -> dict[str, Any] | None:
        row = self._read_cursor().execute(
            "SELECT provider, cooldown_until_ns, reason FROM provider_cooldowns WHERE provider = ?",
            [provider],
        ).fetchone()
        if row is None:
            return None
        cooldown_until = pd.Timestamp(int(row[1]), unit="ns", tz="UTC")
        if cooldown_until <= now_utc():
            return None
        return {"provider": row[0], "cooldown_until": cooldown_until.isoformat(), "reason": row[2]}

    def clear_provider_cooldown(self, provider: str) -> None:
        with self._lock:
            self._con.execute("DELETE FROM provider_cooldowns WHERE provider = ?", [provider])

    # -- Provider capacity reservations ---------------------------------------
    # A higher-priority consumer of a provider's account-wide rate limit (live
    # ingestion, see req 13: it must be prioritized over historical backfill)
    # claims a slice of that limit here; a lower-priority consumer (backfill)
    # reads it to shrink its own request rate by that much instead of both
    # independently assuming they own the whole limit. Lease-like TTL: if the
    # reservation holder stops renewing (crashed, redeployed), it expires and
    # the full limit becomes available again automatically.

    def set_provider_reservation(self, provider: str, reserved_per_minute: float, *,
                                 owner: str, ttl_seconds: float) -> None:
        now = _ns(now_utc())
        with self._lock:
            self._con.execute(
                "INSERT INTO provider_reservations (provider, owner, reserved_per_minute, expires_at_ns, "
                "updated_at_ns) VALUES (?, ?, ?, ?, ?) ON CONFLICT (provider) DO UPDATE SET "
                "owner = excluded.owner, reserved_per_minute = excluded.reserved_per_minute, "
                "expires_at_ns = excluded.expires_at_ns, updated_at_ns = excluded.updated_at_ns",
                [provider, owner, reserved_per_minute, now + int(ttl_seconds * 1_000_000_000), now],
            )

    def get_provider_reservation(self, provider: str) -> dict[str, Any] | None:
        row = self._read_cursor().execute(
            "SELECT provider, owner, reserved_per_minute, expires_at_ns FROM provider_reservations "
            "WHERE provider = ?",
            [provider],
        ).fetchone()
        if row is None:
            return None
        if int(row[3]) <= _ns(now_utc()):
            return None
        return {"provider": row[0], "owner": row[1], "reserved_per_minute": float(row[2])}

    # -- Monitoring (req 12) --------------------------------------------------
    # One call that pulls together everything an operator/dashboard needs to
    # see at a glance: provider quotas (cooldowns/reservations), task queue
    # progress (a proxy for "how much backfill work is left"), recent write
    # failures, and the database file's on-disk size (growth trend is for the
    # caller to track over repeated calls -- this reports only a point value).

    def monitoring_status(self, *, recent_failures_limit: int = 20) -> dict[str, Any]:
        now = _ns(now_utc())
        cur = self._read_cursor()
        task_counts = cur.execute(
            "SELECT provider, dataset, status, COUNT(*) FROM tasks GROUP BY provider, dataset, status"
        ).fetchall()
        cooldowns = cur.execute(
            "SELECT provider, cooldown_until_ns, reason FROM provider_cooldowns WHERE cooldown_until_ns > ?",
            [now],
        ).fetchall()
        reservations = cur.execute(
            "SELECT provider, owner, reserved_per_minute FROM provider_reservations WHERE expires_at_ns > ?",
            [now],
        ).fetchall()
        failures = cur.execute(
            "SELECT dataset, provider, source, error, started_at_ns FROM ingestion_runs "
            "WHERE status = 'error' ORDER BY started_at_ns DESC LIMIT ?",
            [recent_failures_limit],
        ).fetchall()
        db_bytes = self.config.path.stat().st_size if self.config.path.exists() else 0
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

    def __enter__(self) -> "UnifiedMarketDataDB":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
