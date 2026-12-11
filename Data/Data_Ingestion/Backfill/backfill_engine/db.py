"""SQLite-backed checkpoint store for the historical backfill.

This holds ONLY checkpoint/progress state (what date ranges have already
been fetched), never the observations themselves -- those are written
exclusively to the shared `market_data_db` service (see market_db_client.py),
which is this platform's single source of record. Earlier versions of this
module also kept a full second copy of every backfilled row locally, which
made this file grow unboundedly for no benefit (the remote database already
has it, and nothing read the local copy back except this file's own
checkpoint tables); that raw storage and its upsert_* functions were removed.

A `coverage` table tracks, per (provider, feed, dataset, symbol, resolution),
the contiguous [min_ts, max_ts] window already downloaded; `coverage_ranges`
keeps the actual set of fetched sub-ranges so a gap in the middle of an
otherwise-successful run stays visible to gap detection.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage (
    provider TEXT NOT NULL,
    feed TEXT NOT NULL,
    dataset TEXT NOT NULL,
    symbol TEXT NOT NULL,
    resolution TEXT NOT NULL,
    min_ts TEXT,
    max_ts TEXT,
    rows_fetched INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    PRIMARY KEY (provider, feed, dataset, symbol, resolution)
);

CREATE TABLE IF NOT EXISTS coverage_ranges (
    provider TEXT NOT NULL,
    feed TEXT NOT NULL,
    dataset TEXT NOT NULL,
    symbol TEXT NOT NULL,
    resolution TEXT NOT NULL,
    start_ts TEXT NOT NULL,
    end_ts TEXT NOT NULL,
    PRIMARY KEY (provider, feed, dataset, symbol, resolution, start_ts, end_ts)
);

CREATE INDEX IF NOT EXISTS coverage_ranges_key
    ON coverage_ranges (provider, feed, dataset, symbol, resolution);

CREATE TABLE IF NOT EXISTS backfill_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    feed TEXT NOT NULL,
    dataset TEXT NOT NULL,
    symbol TEXT NOT NULL,
    resolution TEXT NOT NULL,
    requested_start TEXT,
    requested_end TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    last_cursor TEXT,
    error TEXT,
    updated_at TEXT NOT NULL
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def get_coverage(conn: sqlite3.Connection, provider: str, feed: str, dataset: str, symbol: str,
                  resolution: str) -> Optional[tuple[str, str]]:
    cur = conn.execute(
        "SELECT min_ts, max_ts FROM coverage WHERE provider=? AND feed=? AND dataset=? AND symbol=? AND resolution=?",
        (provider, feed, dataset, symbol, resolution),
    )
    row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    return (row[0], row[1])


def update_coverage(conn: sqlite3.Connection, provider: str, feed: str, dataset: str, symbol: str,
                     resolution: str, min_ts: str, max_ts: str, rows_fetched: int, run_at: str) -> None:
    existing = get_coverage(conn, provider, feed, dataset, symbol, resolution)
    if existing is not None:
        min_ts = min(min_ts, existing[0])
        max_ts = max(max_ts, existing[1])
    conn.execute(
        """
        INSERT INTO coverage (provider, feed, dataset, symbol, resolution, min_ts, max_ts, rows_fetched, last_run_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider, feed, dataset, symbol, resolution)
        DO UPDATE SET min_ts=excluded.min_ts, max_ts=excluded.max_ts,
                      rows_fetched=coverage.rows_fetched + excluded.rows_fetched,
                      last_run_at=excluded.last_run_at
        """,
        (provider, feed, dataset, symbol, resolution, min_ts, max_ts, rows_fetched, run_at),
    )
    conn.commit()


def get_covered_ranges(conn: sqlite3.Connection, provider: str, feed: str, dataset: str, symbol: str,
                        resolution: str) -> list[tuple[str, str]]:
    cur = conn.execute(
        "SELECT start_ts, end_ts FROM coverage_ranges "
        "WHERE provider=? AND feed=? AND dataset=? AND symbol=? AND resolution=?",
        (provider, feed, dataset, symbol, resolution),
    )
    return [(row[0], row[1]) for row in cur.fetchall()]


def _coalesce_ranges(ranges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Merge overlapping/touching ranges. Lexicographic comparison on ISO-ish
    timestamp strings matches chronological order, same assumption the rest
    of this module already relies on (e.g. update_coverage's min()/max())."""
    ordered = sorted(ranges)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            if end > last_end:
                merged[-1] = (last_start, end)
        else:
            merged.append((start, end))
    return merged


def record_covered_range(conn: sqlite3.Connection, provider: str, feed: str, dataset: str, symbol: str,
                          resolution: str, start_ts: str, end_ts: str, rows_fetched: int, run_at: str) -> None:
    """Record one successfully-fetched [start_ts, end_ts] window as covered.

    Unlike update_coverage's single envelope, this keeps the actual set of
    covered sub-ranges, so a gap left by one failed chunk in the middle of an
    otherwise-successful run is still visible to future gap detection instead
    of being silently swallowed into a wider "fully covered" envelope. Call
    this once per chunk/segment that completed without error, even when it
    fetched zero rows (an empty range is still a confirmed, re-fetch-free
    range) -- the caller decides what counts as "completed".
    """
    existing = get_covered_ranges(conn, provider, feed, dataset, symbol, resolution)
    merged = _coalesce_ranges(existing + [(start_ts, end_ts)])
    conn.execute(
        "DELETE FROM coverage_ranges WHERE provider=? AND feed=? AND dataset=? AND symbol=? AND resolution=?",
        (provider, feed, dataset, symbol, resolution),
    )
    conn.executemany(
        "INSERT INTO coverage_ranges (provider, feed, dataset, symbol, resolution, start_ts, end_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(provider, feed, dataset, symbol, resolution, s, e) for s, e in merged],
    )
    update_coverage(conn, provider, feed, dataset, symbol, resolution, merged[0][0], merged[-1][1],
                     rows_fetched, run_at)


def coverage_report(conn: sqlite3.Connection, symbol: Optional[str] = None) -> list[dict]:
    sql = "SELECT provider, feed, dataset, symbol, resolution, min_ts, max_ts, rows_fetched, last_run_at FROM coverage"
    params: tuple = ()
    if symbol:
        # Also surface option-contract coverage rows (symbol stored as the
        # contract, e.g. "AAPL  261125C00270000") nested under the underlying.
        sql += " WHERE symbol = ? OR symbol LIKE ?"
        params = (symbol, f"{symbol}%")
    sql += " ORDER BY symbol, dataset, provider, feed, resolution"
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]
