import asyncio

import pytest

from ingestion_runtime import live_runner
from live_ingestion.config import Settings


def _settings(**overrides):
    base = dict(alpaca_api_key="k", alpaca_secret_key="s", symbols=("AAPL",),
                subscriptions=frozenset({"trades"}), rest_rate_limit_per_minute=150)
    base.update(overrides)
    return Settings(**base)


def test_build_sink_returns_none_without_url(monkeypatch):
    monkeypatch.delenv("MARKET_DATA_DB_URL", raising=False)
    assert live_runner._build_sink(_settings()) is None


def test_build_sink_returns_none_without_api_key(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_URL", "http://market-data-db-unified:8001")
    monkeypatch.delenv("MARKET_DATA_DB_API_KEY", raising=False)
    assert live_runner._build_sink(_settings()) is None


def test_build_sink_returns_configured_sink_with_reserved_rate(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_URL", "http://market-data-db-unified:8001")
    monkeypatch.setenv("MARKET_DATA_DB_API_KEY", "secret")
    sink = live_runner._build_sink(_settings(rest_rate_limit_per_minute=200))
    assert sink is not None
    assert sink.provider == "alpaca"
    assert sink.reserved_rate_per_minute == 200


class _FakeSink:
    def __init__(self):
        self.flush_calls = 0
        self.renew_calls: list[float] = []
        self.flush_raises = False

    async def flush(self):
        self.flush_calls += 1
        if self.flush_raises:
            raise RuntimeError("flush failed")
        return {}

    async def renew_reservation(self, ttl_seconds):
        self.renew_calls.append(ttl_seconds)


@pytest.mark.asyncio
async def test_heartbeat_and_flush_loop_ticks_until_stopped(tmp_path, monkeypatch):
    heartbeat_path = tmp_path / "heartbeat"
    monkeypatch.setattr(live_runner, "HEARTBEAT_PATH", heartbeat_path)
    monkeypatch.setattr(live_runner, "DB_FLUSH_INTERVAL_SECONDS", 0.01)
    sink = _FakeSink()
    stop = asyncio.Event()

    async def _stop_after_a_few_ticks():
        await asyncio.sleep(0.05)
        stop.set()

    asyncio.create_task(_stop_after_a_few_ticks())
    await live_runner._heartbeat_and_flush_loop(engine=None, sink=sink, stop=stop)

    assert sink.flush_calls >= 1
    assert sink.renew_calls and sink.renew_calls[0] == live_runner.RATE_RESERVATION_TTL_SECONDS
    assert heartbeat_path.exists()
    assert float(heartbeat_path.read_text())


@pytest.mark.asyncio
async def test_heartbeat_and_flush_loop_writes_heartbeat_even_without_a_sink(tmp_path, monkeypatch):
    heartbeat_path = tmp_path / "heartbeat"
    monkeypatch.setattr(live_runner, "HEARTBEAT_PATH", heartbeat_path)
    monkeypatch.setattr(live_runner, "DB_FLUSH_INTERVAL_SECONDS", 0.01)
    stop = asyncio.Event()

    async def _stop_after_one_tick():
        await asyncio.sleep(0.03)
        stop.set()

    asyncio.create_task(_stop_after_one_tick())
    await live_runner._heartbeat_and_flush_loop(engine=None, sink=None, stop=stop)

    assert heartbeat_path.exists()


@pytest.mark.asyncio
async def test_heartbeat_and_flush_loop_survives_a_failing_flush(tmp_path, monkeypatch):
    heartbeat_path = tmp_path / "heartbeat"
    monkeypatch.setattr(live_runner, "HEARTBEAT_PATH", heartbeat_path)
    monkeypatch.setattr(live_runner, "DB_FLUSH_INTERVAL_SECONDS", 0.01)
    sink = _FakeSink()
    sink.flush_raises = True
    stop = asyncio.Event()

    async def _stop_soon():
        await asyncio.sleep(0.03)
        stop.set()

    asyncio.create_task(_stop_soon())
    await live_runner._heartbeat_and_flush_loop(engine=None, sink=sink, stop=stop)  # must not raise

    assert sink.flush_calls >= 1
