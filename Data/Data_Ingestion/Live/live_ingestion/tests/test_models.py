from datetime import datetime, timezone

from live_ingestion.models import Bar, EventType, MarketDataEvent, Quote, Source, Trade


def _ts():
    return datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_trade_dedup_key_uses_trade_id_when_present():
    a = Trade(symbol="AAPL", timestamp=_ts(), price=100.0, size=10, trade_id=1)
    b = Trade(symbol="AAPL", timestamp=_ts(), price=999.0, size=999, trade_id=1)  # different values, same id
    assert a.dedup_key() == b.dedup_key()


def test_trade_dedup_key_falls_back_to_price_size_timestamp_without_trade_id():
    a = Trade(symbol="AAPL", timestamp=_ts(), price=100.0, size=10)
    b = Trade(symbol="AAPL", timestamp=_ts(), price=100.0, size=10)
    c = Trade(symbol="AAPL", timestamp=_ts(), price=101.0, size=10)
    assert a.dedup_key() == b.dedup_key()
    assert a.dedup_key() != c.dedup_key()


def test_quote_dedup_key_distinguishes_different_sides():
    a = Quote(symbol="AAPL", timestamp=_ts(), bid_price=100.0, bid_size=1, ask_price=100.1, ask_size=1)
    b = Quote(symbol="AAPL", timestamp=_ts(), bid_price=100.0, bid_size=1, ask_price=100.2, ask_size=1)
    assert a.dedup_key() != b.dedup_key()


def test_bar_dedup_key_distinguishes_plain_updated_and_daily_bars():
    plain = Bar(symbol="AAPL", timestamp=_ts(), open=1, high=2, low=0.5, close=1.5, volume=100)
    updated = Bar(symbol="AAPL", timestamp=_ts(), open=1, high=2, low=0.5, close=1.5, volume=100, updated=True)
    daily = Bar(symbol="AAPL", timestamp=_ts(), open=1, high=2, low=0.5, close=1.5, volume=100, daily=True)
    keys = {plain.dedup_key(), updated.dedup_key(), daily.dedup_key()}
    # Same symbol/timestamp/OHLCV, but three different bar "kinds" -- these
    # must never collide, or an updated bar would be dropped as a duplicate
    # of the original bar it's correcting.
    assert len(keys) == 3
    assert plain.dedup_key()[0] == "bar"
    assert updated.dedup_key()[0] == "updated_bar"
    assert daily.dedup_key()[0] == "daily_bar"


def test_bar_dedup_key_daily_takes_precedence_over_updated():
    both = Bar(symbol="AAPL", timestamp=_ts(), open=1, high=2, low=0.5, close=1.5, volume=100,
              updated=True, daily=True)
    assert both.dedup_key()[0] == "daily_bar"


def test_market_data_event_defaults_to_websocket_source():
    event = MarketDataEvent(type=EventType.TRADE, symbol="AAPL", timestamp=_ts(), payload=None,
                            received_at=_ts())
    assert event.source == Source.WEBSOCKET


def test_event_type_and_source_values():
    assert EventType.TRADE == "trade"
    assert EventType.DAILY_BAR == "daily_bar"
    assert Source.WEBSOCKET == "websocket"
    assert Source.REST == "rest"
