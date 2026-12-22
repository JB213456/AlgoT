import asyncio
from types import SimpleNamespace

import pytest

from live_ingestion.config import Settings
from live_ingestion.health import ConnectionHealth, ConnectionState
from live_ingestion.rest_poller import RestPoller


def _settings(**overrides):
    base = dict(alpaca_api_key="k", alpaca_secret_key="s", symbols=("AAPL",),
                subscriptions=frozenset({"trades"}),
                rest_poll_interval_seconds=0.01, rest_rate_limit_per_minute=10000)
    base.update(overrides)
    return Settings(**base)


class _FakeClient:
    def __init__(self, responses):
        self._responses = iter(responses)
        self.calls = 0

    def get_stock_snapshot(self, request):
        self.calls += 1
        response = next(self._responses)
        if isinstance(response, Exception):
            raise response
        return response


async def _callback_recorder():
    calls = []

    async def record(symbol, payload):
        calls.append((symbol, payload))
    return calls, record


@pytest.mark.asyncio
async def test_run_returns_immediately_and_marks_stopped_when_polling_disabled():
    settings = _settings(rest_poll_interval_seconds=0)
    health = ConnectionHealth(name="rest")
    on_trade_calls, on_trade = await _callback_recorder()
    poller = RestPoller(settings, health, on_trade, on_trade, on_trade, client=_FakeClient([]))
    await poller.run(asyncio.Event())
    assert health.state == ConnectionState.STOPPED
    assert on_trade_calls == []


@pytest.mark.asyncio
async def test_run_emits_trade_quote_and_bar_from_a_snapshot_then_stops():
    snapshot = SimpleNamespace(latest_trade="T1", latest_quote="Q1", minute_bar="B1")
    stop_event = asyncio.Event()

    class _StoppingClient(_FakeClient):
        def get_stock_snapshot(self, request):
            result = super().get_stock_snapshot(request)
            stop_event.set()
            return result

    client = _StoppingClient([{"AAPL": snapshot}])
    settings = _settings()
    health = ConnectionHealth(name="rest")
    trade_calls, on_trade = await _callback_recorder()
    quote_calls, on_quote = await _callback_recorder()
    bar_calls, on_bar = await _callback_recorder()
    poller = RestPoller(settings, health, on_trade, on_quote, on_bar, client=client)

    await poller.run(stop_event)

    assert trade_calls == [("AAPL", "T1")]
    assert quote_calls == [("AAPL", "Q1")]
    assert bar_calls == [("AAPL", "B1")]
    assert health.messages_received == 1


@pytest.mark.asyncio
async def test_emit_skips_callbacks_for_absent_snapshot_fields():
    snapshot = SimpleNamespace(latest_trade=None, latest_quote="Q1", minute_bar=None)
    settings = _settings()
    health = ConnectionHealth(name="rest")
    trade_calls, on_trade = await _callback_recorder()
    quote_calls, on_quote = await _callback_recorder()
    bar_calls, on_bar = await _callback_recorder()
    poller = RestPoller(settings, health, on_trade, on_quote, on_bar, client=_FakeClient([]))

    await poller._emit("AAPL", snapshot)

    assert trade_calls == []
    assert quote_calls == [("AAPL", "Q1")]
    assert bar_calls == []


@pytest.mark.asyncio
async def test_run_records_error_and_keeps_polling_instead_of_crashing():
    stop_event = asyncio.Event()

    class _FailThenStopClient(_FakeClient):
        def get_stock_snapshot(self, request):
            if self.calls == 0:
                self.calls += 1
                raise RuntimeError("transient failure")
            stop_event.set()
            return {}

    client = _FailThenStopClient([])
    settings = _settings()
    health = ConnectionHealth(name="rest")
    _, on_trade = await _callback_recorder()
    poller = RestPoller(settings, health, on_trade, on_trade, on_trade, client=client)

    await poller.run(stop_event)

    assert health.errors == 1
    assert health.last_error is not None and "transient failure" in health.last_error
