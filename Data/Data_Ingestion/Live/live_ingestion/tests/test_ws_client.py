import asyncio

import pytest

import live_ingestion.ws_client as ws_client_module
from live_ingestion.config import Settings
from live_ingestion.health import ConnectionHealth, ConnectionState
from live_ingestion.ws_client import AlpacaWebSocketClient


class _FakeStream:
    """Stands in for alpaca-py's StockDataStream: records subscriptions and
    lets tests drive _start_ws/_run_forever/stop without a real connection.
    """

    def __init__(self, api_key, secret_key, feed=None, data_timeout=None):
        self.api_key = api_key
        self.subscribed: dict[str, tuple] = {}
        self.stopped = False
        self.run_forever_result: Exception | None = None

        async def _start_ws():
            pass
        self._start_ws = _start_ws

        async def _run_forever():
            if self.run_forever_result is not None:
                raise self.run_forever_result

        self._run_forever = _run_forever

        self.dispatched: list = []

        async def _dispatch(msg):
            self.dispatched.append(msg)

        self._dispatch = _dispatch

    def _record(self, name, handler, *symbols):
        self.subscribed[name] = (handler, symbols)

    def subscribe_trades(self, handler, *symbols):
        self._record("trades", handler, *symbols)

    def subscribe_quotes(self, handler, *symbols):
        self._record("quotes", handler, *symbols)

    def subscribe_bars(self, handler, *symbols):
        self._record("bars", handler, *symbols)

    def subscribe_updated_bars(self, handler, *symbols):
        self._record("updated_bars", handler, *symbols)

    def subscribe_daily_bars(self, handler, *symbols):
        self._record("daily_bars", handler, *symbols)

    def subscribe_trading_statuses(self, handler, *symbols):
        self._record("statuses", handler, *symbols)

    def stop(self):
        self.stopped = True


@pytest.fixture(autouse=True)
def fake_stream(monkeypatch):
    monkeypatch.setattr(ws_client_module, "StockDataStream", _FakeStream)


def _settings(**overrides):
    base = dict(alpaca_api_key="k", alpaca_secret_key="s", symbols=("AAPL", "MSFT"),
                subscriptions=frozenset({"trades", "quotes"}))
    base.update(overrides)
    return Settings(**base)


async def _noop(data):
    pass


def _client(settings, health):
    return AlpacaWebSocketClient(settings, health, _noop, _noop, _noop, _noop, _noop, _noop)


def test_only_configured_subscriptions_are_wired():
    settings = _settings(subscriptions=frozenset({"trades"}))
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)
    assert set(client._stream.subscribed) == {"trades"}
    assert client._stream.subscribed["trades"][1] == ("AAPL", "MSFT")


@pytest.mark.asyncio
async def test_wrapped_handler_marks_message_and_calls_the_real_handler():
    received = []

    async def on_trade(data):
        received.append(data)

    settings = _settings(subscriptions=frozenset({"trades"}))
    health = ConnectionHealth(name="ws")
    client = AlpacaWebSocketClient(settings, health, on_trade, _noop, _noop, _noop, _noop, _noop)
    wrapped, _symbols = client._stream.subscribed["trades"]

    await wrapped("trade-data")

    assert received == ["trade-data"]
    assert health.messages_received == 1


@pytest.mark.asyncio
async def test_wrapped_handler_swallows_exceptions_instead_of_crashing_the_stream():
    async def failing_handler(data):
        raise ValueError("boom")

    settings = _settings(subscriptions=frozenset({"trades"}))
    health = ConnectionHealth(name="ws")
    client = AlpacaWebSocketClient(settings, health, failing_handler, _noop, _noop, _noop, _noop, _noop)
    wrapped, _ = client._stream.subscribed["trades"]

    await wrapped("trade-data")  # must not raise

    assert health.messages_received == 1


@pytest.mark.asyncio
async def test_start_ws_wrapper_marks_connected():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)
    assert health.state != ConnectionState.CONNECTED

    await client._stream._start_ws()

    assert health.state == ConnectionState.CONNECTED


@pytest.mark.asyncio
async def test_run_marks_connecting_then_delegates_to_run_forever():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    await client.run()  # fake _run_forever returns cleanly

    assert health.state == ConnectionState.CONNECTING


@pytest.mark.asyncio
async def test_run_marks_stopped_and_reraises_on_cancellation():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)
    client._stream.run_forever_result = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await client.run()
    assert health.state == ConnectionState.STOPPED


@pytest.mark.asyncio
async def test_run_marks_error_and_reraises_on_fatal_exception():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)
    client._stream.run_forever_result = RuntimeError("fatal auth error")

    with pytest.raises(RuntimeError):
        await client.run()
    assert health.state == ConnectionState.ERROR
    assert health.errors == 1


@pytest.mark.asyncio
async def test_close_stops_the_stream_and_marks_stopped():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    await client.close()

    assert client._stream.stopped is True
    assert health.state == ConnectionState.STOPPED


def test_symbols_beyond_ws_max_are_not_subscribed():
    symbols = tuple(f"SYM{i}" for i in range(5))
    settings = _settings(symbols=symbols, subscriptions=frozenset({"trades"}), ws_max_symbols=3)
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    assert client._stream.subscribed["trades"][1] == ("SYM0", "SYM1", "SYM2")


@pytest.mark.asyncio
async def test_dispatch_wrapper_marks_health_error_on_control_channel_error():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    await client._stream._dispatch({"T": "error", "msg": "symbol limit exceeded", "code": 405})

    assert health.state == ConnectionState.ERROR
    assert "symbol limit exceeded" in health.last_error
    assert client._stream.dispatched == [{"T": "error", "msg": "symbol limit exceeded", "code": 405}]


@pytest.mark.asyncio
async def test_dispatch_wrapper_still_forwards_non_error_messages():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    await client._stream._dispatch({"T": "subscription", "trades": ["AAPL"]})

    assert health.state != ConnectionState.ERROR
    assert client._stream.dispatched == [{"T": "subscription", "trades": ["AAPL"]}]


@pytest.mark.asyncio
async def test_close_marks_stopped_even_if_stream_stop_raises():
    settings = _settings()
    health = ConnectionHealth(name="ws")
    client = _client(settings, health)

    def _raise():
        raise RuntimeError("already closed")
    client._stream.stop = _raise

    await client.close()  # must not raise

    assert health.state == ConnectionState.STOPPED


@pytest.mark.parametrize("subs, expected", [
    ({"bars"}, 30),                       # 1 slot per symbol
    ({"trades"}, 10),                     # trades cost 3: Alpaca adds corrections + cancelErrors
    ({"trades", "quotes", "bars"}, 6),    # 5 slots per symbol
])
def test_websocket_cap_follows_the_free_tier_slot_budget(subs, expected):
    symbols = tuple(f"SYM{i}" for i in range(40))
    settings = _settings(symbols=symbols, subscriptions=frozenset(subs), ws_max_symbols=30)
    assert settings.ws_symbol_cap == expected
    client = _client(settings, ConnectionHealth(name="ws"))
    channel = sorted(subs)[0]
    assert len(client._stream.subscribed[channel][1]) == expected
