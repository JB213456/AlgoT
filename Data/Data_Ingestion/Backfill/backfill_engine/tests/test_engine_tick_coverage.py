"""Trades/quotes backfill must not re-fetch days it already wrote: write()
never deduplicates, so before this every rerun or Job retry of a tick window
appended a second full copy (2026-12-18 quotes incident, see CLAUDE.md)."""
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backfill_engine.config import Settings
from backfill_engine.engine import BackfillEngine, _uncovered_days

TODAY = datetime(2026, 12, 19, tzinfo=timezone.utc)


def test_uncovered_days_single_day_is_not_empty():
    assert _uncovered_days([], "2026-12-18", "2026-12-18", TODAY) == ([("2026-12-18", "2026-12-18")], "2026-12-18")


def test_uncovered_days_skips_covered_and_splits_runs():
    covered = [("2026-12-15", "2026-12-16")]
    runs, _ = _uncovered_days(covered, "2026-12-14", "2026-12-18", TODAY)
    assert runs == [("2026-12-14", "2026-12-14"), ("2026-12-17", "2026-12-18")]


def test_uncovered_days_fully_covered():
    assert _uncovered_days([("2026-12-01", "2026-12-31")], "2026-12-14", "2026-12-18", TODAY)[0] == []


class _FakeProvider:
    def __init__(self):
        self.calls = []

    async def fetch_quotes(self, symbol, start, end):
        self.calls.append((start, end))
        yield [object(), object()]

    fetch_trades = fetch_quotes


@pytest.fixture
def engine():
    with tempfile.TemporaryDirectory() as tmp:
        eng = BackfillEngine(Settings(db_path=str(Path(tmp) / "test.sqlite3")))
        eng.market_db_client = None
        try:
            yield eng
        finally:
            eng.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("dataset", ["trades", "quotes"])
async def test_rerun_skips_already_fetched_days(engine, dataset):
    provider = _FakeProvider()
    engine.providers["alpaca"] = provider
    method = getattr(engine, f"backfill_{dataset}")

    first = await method("alpaca", "SPY", "2026-11-02", "2026-11-04")
    assert first.rows == 2 and provider.calls == [("2026-11-02", "2026-11-04")]

    second = await method("alpaca", "SPY", "2026-11-01", "2026-11-05")
    assert second.rows == 4
    assert provider.calls[1:] == [("2026-11-01", "2026-11-01"), ("2026-11-05", "2026-11-05")]

    provider.calls.clear()
    assert (await method("alpaca", "SPY", "2026-11-01", "2026-11-05")).rows == 0
    assert provider.calls == []


@pytest.mark.asyncio
async def test_today_is_fetched_but_never_recorded(engine):
    provider = _FakeProvider()
    engine.providers["alpaca"] = provider
    today = datetime.now(timezone.utc).date().isoformat()
    await engine.backfill_quotes("alpaca", "SPY", today, today)
    await engine.backfill_quotes("alpaca", "SPY", today, today)
    assert provider.calls == [(today, today), (today, today)]
