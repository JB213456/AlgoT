import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import respx
from httpx import Response

from backfill_engine.config import Settings
from backfill_engine.engine import BackfillEngine
from backfill_engine.market_db_client import MarketDBClient
from backfill_engine.rate_limit import TokenBucket
from backfill_engine.retry import RetryAfterTooLong


@pytest.fixture
def engine():
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(db_path=str(Path(tmp) / "test.sqlite3"))
        eng = BackfillEngine(settings)
        eng.market_db_client = MarketDBClient("http://market-data-db-unified:8001", "secret")
        try:
            yield eng
        finally:
            eng.conn.close()


@pytest.mark.asyncio
async def test_enter_cooldown_persists_to_market_db_and_caches_locally(engine):
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        route = mock.post("/v1/providers/lse/cooldown").mock(return_value=Response(200, json={}))
        await engine._enter_cooldown("lse", retry_after_seconds=3600, reason="daily quota exhausted")
        assert route.called
        # Cached in-process, so a second check this run doesn't round-trip.
        assert await engine._is_cooling_down("lse") is True
    assert "lse" in engine._cooldowns


@pytest.mark.asyncio
async def test_is_cooling_down_checks_remote_when_not_cached(engine):
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/lse/cooldown").mock(
            return_value=Response(200, json={"cooldown": {"provider": "lse", "cooldown_until": until,
                                                            "reason": "daily quota exhausted"}}))
        assert await engine._is_cooling_down("lse") is True


@pytest.mark.asyncio
async def test_is_cooling_down_false_once_expired(engine):
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/lse/cooldown").mock(
            return_value=Response(200, json={"cooldown": None}))
        assert await engine._is_cooling_down("lse") is False

    # Also false when a previously-cached cooldown has since expired.
    engine._cooldowns["lse"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/lse/cooldown").mock(return_value=Response(200, json={"cooldown": None}))
        assert await engine._is_cooling_down("lse") is False
    assert "lse" not in engine._cooldowns


@pytest.mark.asyncio
async def test_sync_shared_capacity_shrinks_bucket_by_reservation(engine):
    class _FakeProvider:
        def __init__(self):
            self._bucket = TokenBucket(rate_per_minute=200)

    engine.providers["alpaca"] = _FakeProvider()
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/alpaca/reservation").mock(return_value=Response(200, json={
            "reservation": {"provider": "alpaca", "owner": "live-ingestion", "reserved_per_minute": 150.0},
        }))
        await engine._sync_shared_capacity("alpaca")
    assert engine.providers["alpaca"]._bucket.capacity == 50.0


@pytest.mark.asyncio
async def test_sync_shared_capacity_restores_full_rate_without_reservation(engine):
    class _FakeProvider:
        def __init__(self):
            self._bucket = TokenBucket(rate_per_minute=200)

    engine.providers["alpaca"] = _FakeProvider()
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/alpaca/reservation").mock(return_value=Response(200, json={"reservation": None}))
        await engine._sync_shared_capacity("alpaca")
    assert engine.providers["alpaca"]._bucket.capacity == 200.0


@pytest.mark.asyncio
async def test_run_skips_providers_that_are_cooling_down(engine):
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    engine.providers["lse"] = object()  # present but should never be touched
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        mock.get("/v1/providers/lse/cooldown").mock(
            return_value=Response(200, json={"cooldown": {"provider": "lse", "cooldown_until": future,
                                                            "reason": "daily quota exhausted"}}))
        stats = await engine.run("AAPL", providers=["lse"], datasets=["bars"], start="2024-01-01",
                                 end="2024-01-02")
    assert stats == []


@pytest.mark.asyncio
async def test_corporate_actions_enters_cooldown_on_retry_after_too_long(engine):
    """Regression for a production finding: a provider's own Retry-After
    (observed: ~8 hours from LSE) must become a persisted cooldown, not an
    in-process wait, for every dataset method that can hit it -- not just
    bars.
    """
    class _FakeProvider:
        async def fetch_corporate_actions(self, symbol, start, end):
            raise RetryAfterTooLong("lse: status 429 asked for 28800s", retry_after_seconds=28800.0)
            yield  # pragma: no cover - makes this an async generator

    engine.providers["lse"] = _FakeProvider()
    with respx.mock(base_url="http://market-data-db-unified:8001") as mock:
        route = mock.post("/v1/providers/lse/cooldown").mock(return_value=Response(200, json={}))
        stat = await engine.backfill_corporate_actions("lse", "VOD", "2024-01-01", "2024-01-02")
    assert route.called
    assert "lse" in engine._cooldowns
    assert stat.error is not None and "28800" in stat.error
