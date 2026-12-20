"""Contract checks for the single-file database."""
import threading
import time
from datetime import datetime, timezone

import pandas as pd
import pytest

from market_data_db.schema import Dataset
from market_data_db.unified import UnifiedDBConfig, UnifiedMarketDataDB


def _bar(close: float, ts: str = "2024-01-02T14:30:00Z") -> dict:
    return {
        "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
        "timestamp": ts, "open": close, "high": close, "low": close,
        "close": close, "volume": 100.0, "trade_count": 10, "vwap": close,
    }


def test_read_filters_by_timeframe(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        minute_bar = _bar(100.0, ts="2024-01-02T14:30:00Z")
        daily_bar = {**_bar(101.0, ts="2024-01-02T00:00:00Z"), "timeframe": "1Day"}
        db.write(Dataset.BARS, [minute_bar, daily_bar], provider="alpaca", source="backfill")

        rows = db.read(Dataset.BARS, symbols=["AAPL"], timeframes=["1Day"], dedup=None)
        assert len(rows) == 1
        assert rows.iloc[0]["timeframe"] == "1Day"

        rows_all = db.read(Dataset.BARS, symbols=["AAPL"], dedup=None)
        assert len(rows_all) == 2


def test_concurrent_reads_do_not_block_each_other(tmp_path):
    """Reproduces the live-cluster contention finding from the 2026-12-11
    readiness audit: a slow row_count() on one thread must not delay a
    fast read() on another. Each read method now runs on its own DuckDB
    cursor instead of holding the shared write lock.
    """
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        bars = [_bar(100.0 + i, ts=f"2024-01-02T14:{i % 60:02d}:00Z") for i in range(500)]
        db.write(Dataset.BARS, bars, provider="alpaca", source="backfill")

        slow_done = threading.Event()
        fast_elapsed: list[float] = []

        def slow_row_count():
            # A deliberately expensive query that holds its cursor busy for
            # a while, standing in for the live bars row_count timeout.
            db._read_cursor().execute(
                "SELECT COUNT(*) FROM observations_bars a, observations_bars b, "
                "(SELECT * FROM range(300)) r"
            ).fetchone()
            slow_done.set()

        def fast_read():
            time.sleep(0.05)  # let the slow query start first
            t0 = time.monotonic()
            db.read(Dataset.BARS, symbols=["AAPL"], dedup=None)
            fast_elapsed.append(time.monotonic() - t0)

        slow_thread = threading.Thread(target=slow_row_count)
        fast_thread = threading.Thread(target=fast_read)
        slow_thread.start()
        fast_thread.start()
        fast_thread.join(timeout=10)
        slow_thread.join(timeout=30)

        assert fast_elapsed, "fast read never completed"
        assert fast_elapsed[0] < 1.0, (
            f"fast read took {fast_elapsed[0]:.2f}s -- it waited on the slow query's lock"
        )
        assert slow_done.is_set()


def test_read_rejects_timeframe_filter_on_dataset_without_that_column(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        with pytest.raises(ValueError, match="timeframe"):
            db.read(Dataset.REFERENCE, timeframes=["1Day"])


def test_unified_keeps_every_version_and_reopens(tmp_path):
    path = tmp_path / "new" / "market_data.duckdb"
    old_path = tmp_path / "old" / "metadata.sqlite"
    config = UnifiedDBConfig(path=path)
    with UnifiedMarketDataDB(config) as db:
        assert db.write(Dataset.BARS, [_bar(100.0)], provider="alpaca", source="backfill") == 1
        cutoff = datetime.now(timezone.utc)
        assert db.write(Dataset.BARS, [_bar(101.0)], provider="alpaca", source="backfill") == 1
        assert db.write(Dataset.BARS, [_bar(102.0)], provider="other", source="live") == 1
        assert db.row_count(Dataset.BARS, dedup=None) == 3
        assert db.row_count(Dataset.BARS, dedup="exact") == 2
        assert db.row_count(Dataset.BARS, dedup="canonical") == 1
        assert sorted(db.read(Dataset.BARS, symbols=["AAPL"], dedup="exact")["close"].tolist()) == [101.0, 102.0]
        assert db.read(Dataset.BARS, symbols=["AAPL"])["close"].tolist() == [102.0]
        assert db.point_in_time(Dataset.BARS, cutoff, symbols=["AAPL"])["close"].tolist() == [100.0]
        assert db.read(Dataset.BARS, start=datetime(2025, 1, 1, tzinfo=timezone.utc)).empty
        coverage = db.coverage(Dataset.BARS, "AAPL")
        assert int(coverage.row_count.sum()) == 3
    with UnifiedMarketDataDB(config) as db:
        assert db.row_count(Dataset.BARS, dedup=None) == 3
        assert db.get_latest(Dataset.BARS, "AAPL")["close"] == 102.0
    assert path.exists()
    assert not old_path.exists()


def test_unified_preserves_nanosecond_trade_timestamp(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        stamp = "2024-01-02T14:30:00.123456789Z"
        record = {
            "symbol": "AAPL", "asset_class": "equity", "timestamp": stamp,
            "price": 100.0, "size": 1.0, "exchange": "X",
            "trade_id": "one", "conditions": None, "tape": "C",
        }
        db.write(Dataset.TRADES, [record], provider="alpaca", source="live")
        row = db.read(Dataset.TRADES, symbols=["AAPL"]).iloc[0]
        assert row["timestamp"] == pd.Timestamp(stamp)


def test_write_is_idempotent_but_keeps_corrections(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        bar = _bar(100.0)
        assert db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill") == 1
        # Re-sending the exact same observation (a retried request, a re-run
        # backfill chunk) must not create a second row.
        assert db.write(Dataset.BARS, [dict(bar)], provider="alpaca", source="backfill") == 0
        assert db.row_count(Dataset.BARS, dedup=None) == 1
        # Two identical rows in the same batch collapse to one insert too.
        assert db.write(Dataset.BARS, [dict(bar), dict(bar)], provider="alpaca", source="backfill") == 0
        assert db.row_count(Dataset.BARS, dedup=None) == 1
        # The same observation from the other source (live vs backfill) too.
        assert db.write(Dataset.BARS, [dict(bar)], provider="alpaca", source="live") == 0
        assert db.row_count(Dataset.BARS, dedup=None) == 1
        # A correction keeps the same primary key but changes a value column,
        # so it must still be inserted as a new row, not skipped.
        corrected = dict(bar, close=105.0)
        assert db.write(Dataset.BARS, [corrected], provider="alpaca", source="backfill") == 1
        assert db.row_count(Dataset.BARS, dedup=None) == 2
        assert sorted(db.read(Dataset.BARS, symbols=["AAPL"], dedup="exact")["close"].tolist()) == [105.0]


def test_task_queue_enqueue_is_idempotent_and_claim_orders_by_priority(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)
        low_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end, timeframe="1Min", priority=100)
        again_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end, timeframe="1Min", priority=100)
        assert low_id == again_id
        high_id = db.enqueue_task("alpaca", "bars", "MSFT", start, end, timeframe="1Min", priority=1)

        [claimed] = db.claim_tasks("worker-1", lease_seconds=60, limit=1)
        assert claimed["id"] == high_id
        assert claimed["status"] == "leased"
        assert claimed["lease_owner"] == "worker-1"

        # The low-priority task is still queued; the high-priority one is
        # leased and not re-claimable by a second worker.
        remaining = db.claim_tasks("worker-2", lease_seconds=60, limit=5)
        assert [t["id"] for t in remaining] == [low_id]


def test_task_lifecycle_complete_fail_and_defer(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)

        done_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end, max_attempts=2)
        db.claim_tasks("w", lease_seconds=60)
        db.complete_task(done_id)
        assert db.list_tasks(status="done")[0]["id"] == done_id

        retry_id = db.enqueue_task("alpaca", "bars", "TSLA", start, end, max_attempts=2)
        db.claim_tasks("w", lease_seconds=60)
        db.fail_task(retry_id, "transient error", retry=True)
        retried = db.list_tasks(status="pending")
        assert retried and retried[0]["id"] == retry_id and retried[0]["last_error"] == "transient error"

        db.claim_tasks("w", lease_seconds=60)
        db.fail_task(retry_id, "still broken", retry=True)  # attempt_count now == max_attempts
        failed = db.list_tasks(status="failed")
        assert failed and failed[0]["id"] == retry_id

        deferred_id = db.enqueue_task("lse", "bars", "VOD", start, end)
        db.claim_tasks("w", lease_seconds=60, providers=["lse"])
        future = datetime.now(timezone.utc) + pd.Timedelta(hours=1)
        db.defer_task(deferred_id, future, reason="daily quota exhausted")
        # Not claimable before available_at even though it's back to queued.
        assert db.claim_tasks("w", lease_seconds=60, providers=["lse"]) == []
        deferred = db.list_tasks(status="deferred")
        assert deferred[0]["last_error"] == "daily quota exhausted"


def test_expired_lease_is_reclaimable(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)
        task_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end)
        [claimed] = db.claim_tasks("crashed-worker", lease_seconds=-1, limit=1)
        assert claimed["id"] == task_id
        # Lease already expired (negative duration): a new worker can claim it.
        [reclaimed] = db.claim_tasks("worker-2", lease_seconds=60, limit=1)
        assert reclaimed["id"] == task_id
        assert reclaimed["lease_owner"] == "worker-2"


def test_provider_cooldown_blocks_claims_until_it_expires(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)
        task_id = db.enqueue_task("lse", "bars", "VOD", start, end)

        future = datetime.now(timezone.utc) + pd.Timedelta(hours=2)
        db.set_provider_cooldown("lse", future, reason="daily quota exhausted")
        assert db.get_provider_cooldown("lse")["reason"] == "daily quota exhausted"
        # LSE is cooling down, but a different provider's task is unaffected.
        assert db.claim_tasks("w", lease_seconds=60, providers=["lse"]) == []
        other_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end)
        [claimed] = db.claim_tasks("w", lease_seconds=60)
        assert claimed["id"] == other_id

        db.clear_provider_cooldown("lse")
        assert db.get_provider_cooldown("lse") is None
        [claimed_lse] = db.claim_tasks("w", lease_seconds=60, providers=["lse"])
        assert claimed_lse["id"] == task_id


def test_provider_reservation_expires_after_ttl(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        assert db.get_provider_reservation("alpaca") is None
        db.set_provider_reservation("alpaca", 200.0, owner="live-ingestion", ttl_seconds=60)
        reservation = db.get_provider_reservation("alpaca")
        assert reservation == {"provider": "alpaca", "owner": "live-ingestion", "reserved_per_minute": 200.0}

        # A short/expired TTL means the reservation is no longer honored --
        # the crashed/unrenewed holder must not permanently starve backfill.
        db.set_provider_reservation("alpaca", 200.0, owner="live-ingestion", ttl_seconds=-1)
        assert db.get_provider_reservation("alpaca") is None


def test_monitoring_status_aggregates_tasks_cooldowns_and_failures(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, tzinfo=timezone.utc)
        done_id = db.enqueue_task("alpaca", "bars", "MSFT", start, end)
        [claimed] = db.claim_tasks("w", lease_seconds=60, limit=1)
        assert claimed["id"] == done_id
        db.complete_task(done_id)
        pending_id = db.enqueue_task("alpaca", "bars", "AAPL", start, end)

        db.set_provider_cooldown("lse", datetime.now(timezone.utc) + pd.Timedelta(hours=1), reason="quota")
        db.set_provider_reservation("alpaca", 200.0, owner="live-ingestion", ttl_seconds=60)

        with pytest.raises(ValueError):
            db.write(Dataset.BARS, [{"symbol": "AAPL"}], provider="alpaca", source="live")

        status = db.monitoring_status()
        assert status["database_bytes"] > 0
        task_status_by_id = {t["id"]: t["status"] for t in db.list_tasks()}
        assert task_status_by_id[pending_id] == "pending"
        assert task_status_by_id[done_id] == "done"
        assert status["pending_work"] == 1

        assert status["provider_cooldowns"][0]["provider"] == "lse"
        assert status["provider_reservations"][0] == {
            "provider": "alpaca", "owner": "live-ingestion", "reserved_per_minute": 200.0,
        }
        assert status["recent_failures"] and status["recent_failures"][0]["dataset"] == "bars"


def _minute_bars(day: str, n: int = 60, close_start: float = 100.0) -> list[dict]:
    base = pd.Timestamp(f"{day}T14:00:00Z")  # 09:00 America/New_York (EST), an hour boundary
    return [
        {
            "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
            "timestamp": (base + pd.Timedelta(minutes=i)).isoformat(),
            "open": close_start + i, "high": close_start + i + 0.5, "low": close_start + i - 0.5,
            "close": close_start + i + 0.25, "volume": 100.0, "trade_count": 5, "vwap": close_start + i,
        }
        for i in range(n)
    ]


def test_aggregate_bars_builds_hourly_from_minute_bars(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        bars = _minute_bars("2024-01-02", n=60)  # exactly one full hour, 60/60 complete
        db.write(Dataset.BARS, bars, provider="alpaca", source="backfill")

        written = db.aggregate_bars("AAPL", "1Min", "1Hour",
                                    datetime(2024, 1, 2, tzinfo=timezone.utc),
                                    datetime(2024, 1, 3, tzinfo=timezone.utc))
        assert written == 1
        rows = db.read(Dataset.BARS, symbols=["AAPL"], providers=["aggregated_from_1Min"], dedup=None)
        assert len(rows) == 1
        row = rows.iloc[0]
        assert row["source"] == "aggregated"
        assert row["open"] == bars[0]["open"]
        assert row["close"] == bars[-1]["close"]
        assert row["high"] == max(b["high"] for b in bars)
        assert row["low"] == min(b["low"] for b in bars)
        assert row["volume"] == sum(b["volume"] for b in bars)


def test_aggregate_bars_skips_incomplete_bucket(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        # Only 10 of the expected 60 one-minute bars for the hour -- well
        # under the default 50% completeness threshold.
        bars = _minute_bars("2024-01-02", n=10)
        db.write(Dataset.BARS, bars, provider="alpaca", source="backfill")
        written = db.aggregate_bars("AAPL", "1Min", "1Hour",
                                    datetime(2024, 1, 2, tzinfo=timezone.utc),
                                    datetime(2024, 1, 3, tzinfo=timezone.utc))
        assert written == 0


def test_aggregate_bars_never_outranks_a_real_provider_bar_at_read_time(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        bars = _minute_bars("2024-01-02", n=60, close_start=100.0)
        db.write(Dataset.BARS, bars, provider="alpaca", source="backfill")
        db.aggregate_bars("AAPL", "1Min", "1Hour",
                          datetime(2024, 1, 2, tzinfo=timezone.utc), datetime(2024, 1, 3, tzinfo=timezone.utc))

        real_hourly = {
            "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Hour",
            "timestamp": "2024-01-02T14:00:00Z", "open": 999.0, "high": 999.0, "low": 999.0,
            "close": 999.0, "volume": 1.0, "trade_count": 1, "vwap": 999.0,
        }
        db.write(Dataset.BARS, [real_hourly], provider="alpaca", source="backfill")

        # Canonical read (what every normal caller uses) must prefer the
        # real provider's bar over the aggregated one at the same key.
        result = db.read(Dataset.BARS, symbols=["AAPL"],
                         start=datetime(2024, 1, 2, tzinfo=timezone.utc), end=datetime(2024, 1, 3, tzinfo=timezone.utc))
        hourly_rows = result[result["timeframe"] == "1Hour"]
        assert len(hourly_rows) == 1
        assert hourly_rows.iloc[0]["close"] == 999.0


def test_aggregate_bars_rejects_unsupported_target(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        with pytest.raises(ValueError):
            db.aggregate_bars("AAPL", "1Min", "5Min", datetime(2024, 1, 1, tzinfo=timezone.utc),
                              datetime(2024, 1, 2, tzinfo=timezone.utc))


def test_remove_duplicate_observations_keeps_corrections_and_distinct_rows(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        # write() is idempotent by design now, so simulate the legacy
        # duplicate bloat it prevents going forward by inserting directly.
        bar = _bar(100.0)
        db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill")
        db._con.execute(
            "INSERT INTO observations_bars (symbol, asset_class, timeframe, timestamp, open, high, low, "
            'close, volume, trade_count, vwap, provider, source, ingested_at, raw) '
            "SELECT symbol, asset_class, timeframe, timestamp, open, high, low, close, volume, "
            "trade_count, vwap, provider, source, ingested_at, raw FROM observations_bars WHERE symbol = 'AAPL'"
        )
        assert db.row_count(Dataset.BARS, dedup=None) == 2

        # A correction (different close) at the same key must survive.
        corrected = dict(bar, close=105.0)
        db.write(Dataset.BARS, [corrected], provider="alpaca", source="backfill")
        assert db.row_count(Dataset.BARS, dedup=None) == 3

        # A distinct symbol/provider must also survive untouched.
        db.write(Dataset.BARS, [_bar(50.0, "2024-01-03T00:00:00Z")], provider="other", source="live")
        assert db.row_count(Dataset.BARS, dedup=None) == 4

        removed = db.remove_duplicate_observations(Dataset.BARS)
        assert removed == 1
        assert db.row_count(Dataset.BARS, dedup=None) == 3
        # Raw storage still has all three distinct rows (the correction and
        # the duplicate's original both survived, only the exact repeat of
        # the original was removed).
        remaining = db.read(Dataset.BARS, dedup=None)
        assert sorted(remaining["close"].tolist()) == [50.0, 100.0, 105.0]
        # A canonical read of the corrected key still resolves to the
        # correction, exactly as before the cleanup (the 50.0 bar is a
        # different timestamp, so it appears as its own canonical row).
        assert sorted(db.read(Dataset.BARS, symbols=["AAPL"])["close"].tolist()) == [50.0, 105.0]


def test_remove_duplicate_observations_scoped_to_one_symbol(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        aapl = _bar(100.0)
        msft = {**_bar(200.0), "symbol": "MSFT"}
        db.write(Dataset.BARS, [aapl, msft], provider="alpaca", source="backfill")
        for row in (aapl, msft):
            db._con.execute(
                "INSERT INTO observations_bars (symbol, asset_class, timeframe, timestamp, open, high, low, "
                'close, volume, trade_count, vwap, provider, source, ingested_at, raw) '
                "SELECT symbol, asset_class, timeframe, timestamp, open, high, low, close, volume, "
                "trade_count, vwap, provider, source, ingested_at, raw FROM observations_bars "
                "WHERE symbol = ?", [row["symbol"]],
            )
        assert db.row_count(Dataset.BARS, dedup=None) == 4

        removed = db.remove_duplicate_observations(Dataset.BARS, symbol="AAPL")
        assert removed == 1
        # MSFT's duplicate is untouched -- the symbol filter really scopes it.
        assert db.row_count(Dataset.BARS, dedup=None) == 3

        removed_msft = db.remove_duplicate_observations(Dataset.BARS, symbol="MSFT")
        assert removed_msft == 1
        assert db.row_count(Dataset.BARS, dedup=None) == 2


def test_remove_duplicate_observations_all_symbols_covers_every_symbol(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        aapl = _bar(100.0)
        msft = {**_bar(200.0), "symbol": "MSFT"}
        db.write(Dataset.BARS, [aapl, msft], provider="alpaca", source="backfill")
        for row in (aapl, msft):
            db._con.execute(
                "INSERT INTO observations_bars (symbol, asset_class, timeframe, timestamp, open, high, low, "
                'close, volume, trade_count, vwap, provider, source, ingested_at, raw) '
                "SELECT symbol, asset_class, timeframe, timestamp, open, high, low, close, volume, "
                "trade_count, vwap, provider, source, ingested_at, raw FROM observations_bars "
                "WHERE symbol = ?", [row["symbol"]],
            )
        assert db.row_count(Dataset.BARS, dedup=None) == 4

        removed = db.remove_duplicate_observations_all_symbols(Dataset.BARS)
        assert removed == 2
        assert db.row_count(Dataset.BARS, dedup=None) == 2


def test_recompute_coverage_matches_table_after_dedup(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        bar = _bar(100.0)
        db.write(Dataset.BARS, [bar], provider="alpaca", source="backfill")
        db._con.execute(
            "INSERT INTO observations_bars (symbol, asset_class, timeframe, timestamp, open, high, low, "
            'close, volume, trade_count, vwap, provider, source, ingested_at, raw) '
            "SELECT symbol, asset_class, timeframe, timestamp, open, high, low, close, volume, "
            "trade_count, vwap, provider, source, ingested_at, raw FROM observations_bars WHERE symbol = 'AAPL'"
        )
        # The raw insert above bypasses _update_coverage (only write() calls
        # it), so bump row_count by hand to reproduce the real staleness: the
        # pre-fix write() path called _update_coverage on every write,
        # duplicate or not, so coverage.row_count double-counted exactly
        # like this once a duplicate had been written.
        db._con.execute("UPDATE coverage SET row_count = row_count + 1 WHERE dataset = 'bars'")
        before = db.coverage(Dataset.BARS, "AAPL")
        assert int(before.row_count.sum()) == 2  # stale: counts the duplicate too

        db.remove_duplicate_observations(Dataset.BARS)
        rebuilt = db.recompute_coverage(Dataset.BARS)
        assert rebuilt == 1
        after = db.coverage(Dataset.BARS, "AAPL")
        assert int(after.row_count.sum()) == 1


def test_financial_statements_distinguishes_comparative_periods_in_one_filing(tmp_path):
    """One filing (same symbol/statement_type/fiscal_year/fiscal_period/
    line_item/provider/filed) reporting two periods' figures -- current
    year-end and the prior year's comparative -- must store both, keyed
    apart by period_end_date, not collapse into one row or dedupe one away.
    """
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        filed = "2011-02-25T00:00:00Z"
        current = {
            "symbol": "AMGN", "statement_type": "balance_sheet", "fiscal_year": 2010,
            "fiscal_period": "FY", "period_end_date": "2010-12-31", "period_start_date": None,
            "filed_date": "2011-02-25",
            "line_item": "AccountsPayableCurrent", "value": 716000000.0, "currency": "USD",
            "timestamp": filed,
        }
        prior = {**current, "period_end_date": "2009-12-31", "value": 574000000.0}
        db.write(Dataset.FINANCIAL_STATEMENTS, [current, prior], provider="sec_edgar", source="backfill")

        rows = db.read(Dataset.FINANCIAL_STATEMENTS, symbols=["AMGN"], dedup=None)
        assert len(rows) == 2
        by_period_end = dict(zip(rows["period_end_date"].astype(str), rows["value"]))
        assert by_period_end == {"2010-12-31": 716000000.0, "2009-12-31": 574000000.0}

        # Re-sending the exact same two rows must still be a no-op (idempotent
        # writes must not have regressed just because the key grew wider).
        assert db.write(Dataset.FINANCIAL_STATEMENTS, [current, prior],
                        provider="sec_edgar", source="backfill") == 0


def test_financial_statements_distinguishes_quarter_from_year_sharing_an_end_date(tmp_path):
    """A quarterly duration figure and the full fiscal year's figure can
    share the same period_end_date (the quarter that closes the year) --
    only period_start_date (not part of the AMGN-style fix alone)
    distinguishes them.
    """
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        base = {
            "symbol": "COST", "statement_type": "income_statement", "fiscal_year": 2018,
            "fiscal_period": "FY", "period_end_date": "2017-09-03", "filed_date": "2018-10-26",
            "line_item": "CostOfGoodsAndServicesSold", "currency": "USD",
            "timestamp": "2018-10-26T00:00:00Z",
        }
        quarter = {**base, "period_start_date": "2017-07-01", "value": 36697000000.0}
        year = {**base, "period_start_date": "2016-08-28", "value": 111882000000.0}
        db.write(Dataset.FINANCIAL_STATEMENTS, [quarter, year], provider="sec_edgar", source="backfill")

        rows = db.read(Dataset.FINANCIAL_STATEMENTS, symbols=["COST"], dedup=None)
        assert len(rows) == 2
        assert (rows["period_end_date"].astype(str) == "2017-09-03").all()
        by_period_start = dict(zip(rows["period_start_date"].astype(str), rows["value"]))
        assert by_period_start == {"2017-07-01": 36697000000.0, "2016-08-28": 111882000000.0}


def test_delete_provider_observations_only_touches_that_provider(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        db.write(Dataset.BARS, [_bar(100.0)], provider="sec_edgar_xbrl/companyfacts", source="backfill")
        db.write(Dataset.BARS, [_bar(200.0, "2024-01-03T00:00:00Z")], provider="alpaca", source="backfill")
        assert db.row_count(Dataset.BARS, dedup=None) == 2

        removed = db.delete_provider_observations(Dataset.BARS, "sec_edgar_xbrl/companyfacts")
        assert removed == 1
        remaining = db.read(Dataset.BARS, dedup=None)
        assert remaining["provider"].tolist() == ["alpaca"]


def test_invalid_write_does_not_change_observations(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "new.duckdb")) as db:
        with pytest.raises(ValueError, match="missing required column"):
            db.write(Dataset.BARS, [{"symbol": "AAPL"}], provider="alpaca", source="live")
        assert db.row_count(Dataset.BARS, dedup=None) == 0
        assert db._con.execute("SELECT status FROM ingestion_runs").fetchone()[0] == "error"


def test_backup_restores_all_versions(tmp_path):
    config = UnifiedDBConfig(path=tmp_path / "live.duckdb")
    snapshot = tmp_path / "backup.duckdb"
    with UnifiedMarketDataDB(config) as db:
        db.write(Dataset.BARS, [_bar(100.0)], provider="alpaca", source="backfill")
        cutoff = datetime.now(timezone.utc)
        db.write(Dataset.BARS, [_bar(101.0)], provider="alpaca", source="backfill")
        db.backup(snapshot)
    with UnifiedMarketDataDB(UnifiedDBConfig(path=snapshot)) as restored:
        assert restored.row_count(Dataset.BARS, dedup=None) == 2
        assert restored.point_in_time(Dataset.BARS, cutoff, symbols=["AAPL"])["close"].tolist() == [100.0]
        assert restored.read(Dataset.BARS, symbols=["AAPL"])["close"].tolist() == [101.0]


