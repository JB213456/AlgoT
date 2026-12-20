"""Parity checks for the Postgres backend (Phase 1 of the DuckDB -> Postgres
migration) against the same write/read/dedup/point-in-time behavior
test_unified.py already covers for the DuckDB backend. Needs a reachable
Postgres: set DATABASE_URL, e.g.
    postgresql://postgres:test@localhost:15432/market_data
Skipped entirely when that isn't set, same as tests/integration being the
documented in-cluster-only suite.
"""
import os
import threading
import uuid
from datetime import datetime, timezone

import pandas as pd
import psycopg2.errors
import pytest

from market_data_db.schema import Dataset
from market_data_db.postgres_backend import PostgresDBConfig, PostgresMarketDataDB

DATABASE_URL = os.environ.get("DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="DATABASE_URL not set")


def _bar(close: float, ts: str = "2024-01-02T14:30:00Z") -> dict:
    return {
        "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
        "timestamp": ts, "open": close, "high": close, "low": close,
        "close": close, "volume": 100.0, "trade_count": 10, "vwap": close,
    }


@pytest.fixture
def db():
    # Every test gets its own observations_* tables are shared (schema is
    # created once per dataset), so give each test a unique symbol instead
    # of a fresh database -- cheaper than spinning up a new one per test.
    with PostgresMarketDataDB(PostgresDBConfig(dsn=DATABASE_URL)) as database:
        yield database


def test_ping_succeeds_without_touching_the_connection_pool(db):
    # health()'s whole point in calling this instead of _connection() is
    # that it must stay reachable even when every pool connection is
    # checked out -- exhaust the pool first to prove ping() doesn't need it.
    held = [db._pool.getconn() for _ in range(db.config.maxconn)]
    try:
        db.ping()
    finally:
        for con in held:
            db._pool.putconn(con)


def test_write_is_idempotent_but_keeps_corrections(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    bar = {**_bar(100.0), "symbol": symbol}
    assert db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill") == 1
    # A retried/re-sent identical observation must not duplicate.
    assert db.write(Dataset.BARS, [dict(bar)], provider="alpaca", source="backfill") == 0
    # Two identical rows in the same batch collapse to one insert.
    assert db.write(Dataset.BARS, [dict(bar), dict(bar)], provider="alpaca", source="backfill") == 0
    # The same observation arriving from the other source (live ingestion
    # vs a backfill of the same day) is not a new row either.
    assert db.write(Dataset.BARS, [dict(bar)], provider="alpaca", source="live") == 0
    # A correction keeps the primary key but changes a value column, so it
    # is still inserted as a new row, not skipped.
    corrected = dict(bar, close=105.0)
    assert db.write(Dataset.BARS, [corrected], provider="alpaca", source="backfill") == 1
    assert db.read(Dataset.BARS, symbols=[symbol], dedup="exact")["close"].tolist() == [105.0]
    assert sorted(db.read(Dataset.BARS, symbols=[symbol], dedup=None)["close"].tolist()) == [100.0, 105.0]


def test_read_dedup_canonical_picks_latest_by_source_priority(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    bar = {**_bar(100.0), "symbol": symbol}
    db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill")
    db.write(Dataset.BARS, [dict(bar, close=102.0)], provider="other", source="live")
    # source_priority favors 'live' over 'backfill' for BARS.
    assert db.read(Dataset.BARS, symbols=[symbol])["close"].tolist() == [102.0]
    assert sorted(db.read(Dataset.BARS, symbols=[symbol], dedup="exact")["close"].tolist()) == [100.0, 102.0]


def test_point_in_time_excludes_rows_ingested_after_the_cutoff(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    bar = {**_bar(100.0), "symbol": symbol}
    db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill")
    cutoff = datetime.now(timezone.utc)
    db.write(Dataset.BARS, [dict(bar, close=101.0)], provider="other", source="live")
    assert db.point_in_time(Dataset.BARS, cutoff, symbols=[symbol])["close"].tolist() == [100.0]


def test_read_filters_by_timeframe(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    minute_bar = {**_bar(100.0, ts="2024-01-02T14:30:00Z"), "symbol": symbol}
    daily_bar = {**_bar(101.0, ts="2024-01-02T00:00:00Z"), "symbol": symbol, "timeframe": "1Day"}
    db.write(Dataset.BARS, [minute_bar, daily_bar], provider="alpaca", source="backfill")
    rows = db.read(Dataset.BARS, symbols=[symbol], timeframes=["1Day"], dedup=None)
    assert len(rows) == 1
    assert rows.iloc[0]["timeframe"] == "1Day"


def test_preserves_nanosecond_trade_timestamp(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    stamp = "2024-01-02T14:30:00.123456789Z"
    record = {
        "symbol": symbol, "asset_class": "equity", "timestamp": stamp,
        "price": 100.0, "size": 1.0, "exchange": "X",
        "trade_id": "one", "conditions": None, "tape": "C",
    }
    db.write(Dataset.TRADES, [record], provider="alpaca", source="live")
    row = db.read(Dataset.TRADES, symbols=[symbol]).iloc[0]
    assert row["timestamp"] == pd.Timestamp(stamp)


# -- Phase 2: row_count/coverage/dedup-purge/gaps/get_latest/task queue/
# provider cooldown+reservation/monitoring_status ---------------------------


def test_row_count_and_coverage(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    db.write(Dataset.BARS, [{**_bar(100.0), "symbol": symbol}], provider="alpaca", source="backfill")
    db.write(Dataset.BARS, [{**_bar(101.0), "symbol": symbol}], provider="other", source="live")
    assert db.row_count(Dataset.BARS, dedup=None) >= 2
    coverage = db.coverage(Dataset.BARS, symbol)
    assert int(coverage.row_count.sum()) == 2


def test_approx_row_count_is_a_nonnegative_int_and_survives_an_empty_table(db):
    # Not asserting a specific value -- pg_class.reltuples is a catalog
    # estimate, refreshed by autovacuum/analyze, not a live count -- only
    # that it returns something usable (and not an error) even right after
    # ANALYZE hasn't run yet on a freshly created table.
    assert isinstance(db.approx_row_count(Dataset.BARS), int)
    assert db.approx_row_count(Dataset.BARS) >= 0


def test_duplicates_and_remove_duplicate_observations(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    bar = {**_bar(100.0), "symbol": symbol}
    db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill")
    dup_count_before = db.row_count(Dataset.BARS, dedup=None)
    # Insert a second, byte-for-byte identical row directly -- write()'s own
    # idempotency check would just no-op it, same as test_unified.py's
    # equivalent dedup-purge test does for the DuckDB backend.
    spec_cols = list(db.read(Dataset.BARS, symbols=[symbol]).columns)
    placeholders = ", ".join(f'"{c}"' for c in spec_cols)
    with db._connection() as con, con.cursor() as cur:
        cur.execute(
            f'INSERT INTO observations_bars ({placeholders}) '
            f'SELECT {placeholders} FROM observations_bars WHERE symbol = %s LIMIT 1',
            [symbol],
        )
    assert db.row_count(Dataset.BARS, dedup=None) == dup_count_before + 1
    dup = db.duplicates(Dataset.BARS)
    assert dup["duplicate_keys"] >= 1
    removed = db.remove_duplicate_observations(Dataset.BARS, symbol=symbol)
    assert removed == 1
    assert db.row_count(Dataset.BARS, dedup=None) == dup_count_before


def test_delete_provider_observations_only_touches_that_provider(db):
    # A provider-scoped delete isn't symbol-scoped by design (see
    # delete_provider_observations' docstring: it's a whole-provider reset),
    # so use a unique provider name too, not just a unique symbol, to avoid
    # counting rows other tests on this shared database wrote under the
    # literal "alpaca"/"other" provider names.
    provider = f"alpaca{uuid.uuid4().hex[:8]}"
    other = f"other{uuid.uuid4().hex[:8]}"
    symbol = f"T{uuid.uuid4().hex[:8]}"
    db.write(Dataset.BARS, [{**_bar(100.0), "symbol": symbol}], provider=provider, source="backfill")
    db.write(Dataset.BARS, [{**_bar(101.0), "symbol": symbol}], provider=other, source="live")
    deleted = db.delete_provider_observations(Dataset.BARS, provider)
    assert deleted == 1
    remaining = db.read(Dataset.BARS, symbols=[symbol], dedup=None)
    assert remaining["provider"].tolist() == [other]


def test_recompute_coverage_matches_table_after_dedup(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    db.write(Dataset.BARS, [{**_bar(100.0), "symbol": symbol}], provider="alpaca", source="backfill")
    db.recompute_coverage(Dataset.BARS)
    coverage = db.coverage(Dataset.BARS, symbol)
    assert int(coverage.row_count.sum()) == 1


def test_gaps_reports_bars_separated_by_more_than_the_threshold(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    db.write(Dataset.BARS, [
        {**_bar(100.0, ts="2024-01-02T14:30:00Z"), "symbol": symbol},
        {**_bar(101.0, ts="2024-01-02T14:31:00Z"), "symbol": symbol},
        {**_bar(102.0, ts="2024-01-02T15:00:00Z"), "symbol": symbol},
    ], provider="alpaca", source="backfill")
    gaps = db.gaps(Dataset.BARS, symbol, max_gap_seconds=120)
    assert len(gaps) == 1
    assert gaps.iloc[0]["gap_seconds"] == pytest.approx(29 * 60)


def test_get_latest_returns_the_most_recent_row(db):
    symbol = f"T{uuid.uuid4().hex[:8]}"
    db.write(Dataset.BARS, [
        {**_bar(100.0, ts="2024-01-02T14:30:00Z"), "symbol": symbol},
        {**_bar(105.0, ts="2024-01-02T14:31:00Z"), "symbol": symbol},
    ], provider="alpaca", source="backfill")
    latest = db.get_latest(Dataset.BARS, symbol)
    assert latest["close"] == 105.0


def test_task_queue_enqueue_is_idempotent_and_claim_orders_by_priority(db):
    provider = f"p{uuid.uuid4().hex[:8]}"
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    low_id = db.enqueue_task(provider, "bars", "AAPL", start, end, timeframe="1Min", priority=100)
    again_id = db.enqueue_task(provider, "bars", "AAPL", start, end, timeframe="1Min", priority=100)
    assert low_id == again_id
    high_id = db.enqueue_task(provider, "bars", "MSFT", start, end, timeframe="1Min", priority=1)

    [claimed] = db.claim_tasks(f"worker-{uuid.uuid4().hex[:8]}", lease_seconds=60, limit=1,
                                providers=[provider])
    assert claimed["id"] == high_id
    assert claimed["status"] == "leased"

    remaining = db.claim_tasks(f"worker-{uuid.uuid4().hex[:8]}", lease_seconds=60, limit=5,
                               providers=[provider])
    assert [t["id"] for t in remaining] == [low_id]


def test_task_lifecycle_complete_fail_and_defer(db):
    provider = f"p{uuid.uuid4().hex[:8]}"
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)

    done_id = db.enqueue_task(provider, "bars", "AAPL", start, end, max_attempts=2)
    db.claim_tasks("w", lease_seconds=60, providers=[provider])
    db.complete_task(done_id)
    assert [t for t in db.list_tasks(status="done") if t["id"] == done_id]

    retry_id = db.enqueue_task(provider, "bars", "TSLA", start, end, max_attempts=2)
    db.claim_tasks("w", lease_seconds=60, providers=[provider])
    db.fail_task(retry_id, "transient error", retry=True)
    retried = [t for t in db.list_tasks(status="pending") if t["id"] == retry_id]
    assert retried and retried[0]["last_error"] == "transient error"

    deferred_id = db.enqueue_task(provider, "bars", "VOD", start, end)
    db.claim_tasks("w", lease_seconds=60, providers=[provider])
    future = datetime.now(timezone.utc) + pd.Timedelta(hours=1)
    db.defer_task(deferred_id, future, reason="daily quota exhausted")
    assert db.claim_tasks("w", lease_seconds=60, providers=[provider]) == []
    deferred = [t for t in db.list_tasks(status="deferred") if t["id"] == deferred_id]
    assert deferred[0]["last_error"] == "daily quota exhausted"


def test_expired_lease_is_reclaimable(db):
    provider = f"p{uuid.uuid4().hex[:8]}"
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    task_id = db.enqueue_task(provider, "bars", "AAPL", start, end)
    [claimed] = db.claim_tasks("crashed-worker", lease_seconds=-1, limit=1, providers=[provider])
    assert claimed["id"] == task_id
    [reclaimed] = db.claim_tasks("worker-2", lease_seconds=60, limit=1, providers=[provider])
    assert reclaimed["id"] == task_id
    assert reclaimed["lease_owner"] == "worker-2"


def test_provider_cooldown_blocks_claims_until_cleared(db):
    provider = f"p{uuid.uuid4().hex[:8]}"
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    task_id = db.enqueue_task(provider, "bars", "VOD", start, end)

    future = datetime.now(timezone.utc) + pd.Timedelta(hours=2)
    db.set_provider_cooldown(provider, future, reason="daily quota exhausted")
    assert db.get_provider_cooldown(provider)["reason"] == "daily quota exhausted"
    assert db.claim_tasks("w", lease_seconds=60, providers=[provider]) == []

    db.clear_provider_cooldown(provider)
    assert db.get_provider_cooldown(provider) is None
    [claimed] = db.claim_tasks("w", lease_seconds=60, providers=[provider])
    assert claimed["id"] == task_id


def test_provider_reservation_expires_after_ttl(db):
    provider = f"p{uuid.uuid4().hex[:8]}"
    assert db.get_provider_reservation(provider) is None
    db.set_provider_reservation(provider, 200.0, owner="live-ingestion", ttl_seconds=60)
    assert db.get_provider_reservation(provider) == {
        "provider": provider, "owner": "live-ingestion", "reserved_per_minute": 200.0,
    }
    db.set_provider_reservation(provider, 200.0, owner="live-ingestion", ttl_seconds=-1)
    assert db.get_provider_reservation(provider) is None


def test_write_handles_a_missing_nullable_date_field(db):
    # period_start_date is a nullable date32 column; pandas' .dt.date
    # leaves a missing value as NaT rather than None, which psycopg2 can't
    # bind against a DATE column -- regression test for that conversion.
    symbol = f"T{uuid.uuid4().hex[:8]}"
    record = {
        "symbol": symbol, "fiscal_year": 2024, "fiscal_period": "Q1",
        "eps_estimate": 1.0, "eps_actual": 1.1, "revenue_estimate": None,
        "revenue_actual": None, "estimate_type": None,
        "period_end_date": "2024-03-31", "period_start_date": None,
        "timestamp": "2024-04-15T00:00:00Z",
    }
    written = db.write(Dataset.EARNINGS, [record], provider="alpaca", source="backfill")
    assert written == 1
    row = db.read(Dataset.EARNINGS, symbols=[symbol]).iloc[0]
    assert row["period_start_date"] is None or pd.isna(row["period_start_date"])

    # A failed write (bad dataset) must leave the connection usable for the
    # next call -- regression test for the autocommit/rollback bug that
    # left a transaction open after an error.
    with pytest.raises(Exception):
        db.write(Dataset.EARNINGS, [{**record, "fiscal_year": "not-a-number"}],
                provider="alpaca", source="backfill")
    written_again = db.write(Dataset.EARNINGS, [{**record, "symbol": f"T{uuid.uuid4().hex[:8]}"}],
                             provider="alpaca", source="backfill")
    assert written_again == 1


def test_concurrent_requests_on_the_shared_connection_do_not_crash(db):
    # The single psycopg2 connection is shared across every FastAPI request
    # thread -- concurrent command dispatch on one libpq connection corrupts
    # its protocol state rather than queueing safely. Regression test for
    # the live crash (2026-12-17): concurrent read()/row_count() calls
    # wedged the connection and crash-looped the whole pod, including
    # /health. @_locked (postgres_backend.py) must serialize these.
    errors: list[BaseException] = []

    def hit_it() -> None:
        try:
            db.row_count(Dataset.BARS, dedup=None)
            db.read(Dataset.BARS, symbols=["AAPL"])
        except BaseException as exc:  # noqa: BLE001 -- captured for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=hit_it) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    # The connection must still be usable afterward.
    assert db.row_count(Dataset.BARS, dedup=None) >= 0


def test_concurrent_writes_from_different_threads_all_land(db):
    # Regression test for the live incident (2026-12-17): a single shared
    # connection serialized through a Python lock stopped the crash but
    # made concurrent writers queue behind each other, dropping live
    # ingestion records under real load within minutes. Each write() call
    # must check out its own pooled connection so concurrent writers get
    # genuinely separate Postgres sessions.
    # Postgres's SERIALIZABLE isolation (write()'s own dedup-check
    # transaction) can legitimately abort one side of a genuine conflict
    # between concurrent writers -- that's by design (the caller is meant
    # to retry; unified_app.py's write() route maps it to a 503 for
    # exactly that), not a bug. A retry here is the same contract real
    # callers get over HTTP.
    errors: list[BaseException] = []
    written: list[int] = []

    def write_one(i: int) -> None:
        symbol = f"T{uuid.uuid4().hex[:8]}"
        for _attempt in range(5):
            try:
                n = db.write(Dataset.BARS, [{**_bar(100.0 + i), "symbol": symbol}],
                            provider="alpaca", source="backfill")
                written.append(n)
                return
            except psycopg2.errors.SerializationFailure:
                continue
            except BaseException as exc:  # noqa: BLE001 -- captured for the assertion below
                errors.append(exc)
                return
        errors.append(RuntimeError(f"write {i} never succeeded after retries"))

    threads = [threading.Thread(target=write_one, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    assert written == [1] * 8


def test_monitoring_status_has_the_expected_shape(db):
    status = db.monitoring_status()
    assert set(status) == {
        "database_bytes", "task_counts", "pending_work",
        "provider_cooldowns", "provider_reservations", "recent_failures",
    }
    assert status["database_bytes"] > 0


def test_schema_init_does_not_wait_on_a_long_running_writer(db):
    """A restart must not queue behind an in-flight write transaction: a no-op
    CREATE INDEX IF NOT EXISTS takes a SHARE lock that conflicts with it
    (2026-12-20: unified-db failed its startup probe 9 times this way)."""
    con = psycopg2.connect(DATABASE_URL)
    try:
        cur = con.cursor()
        cur.execute("INSERT INTO observations_quotes (symbol, provider, source) VALUES ('LOCK', 'p', 's')")
        done = threading.Event()

        def start_second_instance():
            with PostgresMarketDataDB(PostgresDBConfig(dsn=DATABASE_URL)):
                done.set()

        threading.Thread(target=start_second_instance, daemon=True).start()
        assert done.wait(timeout=15), "schema init blocked behind an open write transaction"
    finally:
        con.rollback()
        con.close()
