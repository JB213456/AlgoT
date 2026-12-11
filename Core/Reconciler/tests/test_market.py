from datetime import datetime, timedelta, timezone
import httpx
import pytest
from reconciler.config import Settings
from reconciler.market import InsufficientData, MarketData

SETTINGS = Settings(
    market_data_url="http://m", market_data_api_key="mk",
    feature_url="http://f", feature_api_key="fk", min_history=3, max_data_age_days=5,
)
AS_OF = datetime(2026, 12, 1, tzinfo=timezone.utc)


def bars_rows(symbol, closes, start_day):
    rows = []
    for i, close in enumerate(closes):
        day = start_day + timedelta(days=i)
        rows.append({"symbol": symbol, "timeframe": "1Day", "timestamp": day.isoformat(), "close": close})
    return rows


def test_reference_maps_symbol_to_asset_class_defaulting_unknown():
    def respond(request):
        return httpx.Response(200, json={"rows": [{"symbol": "AAPL", "asset_class": "equity"}]})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    result = market.reference(["AAPL", "MSFT"])
    assert result == {"AAPL": "equity", "MSFT": "unknown"}


def test_returns_and_prices_computes_simple_daily_returns():
    start = AS_OF - timedelta(days=4)

    def respond(request):
        return httpx.Response(200, json={"rows": bars_rows("AAPL", [100.0, 101.0, 99.0, 102.0], start)})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    result = market.returns_and_prices(["AAPL"], AS_OF)
    assert result["AAPL"]["price"] == 102.0
    assert result["AAPL"]["returns"] == pytest.approx([0.01, -0.019802, 0.030303], abs=1e-5)


def test_returns_and_prices_filters_timeframe_server_side_not_client_side():
    # Regression: an earlier version asked the server for every row (no
    # timeframes filter, a 250001-row limit) and relied on filtering 1Day
    # rows out of that client-side -- for a wide-enough date range, the
    # unfiltered response (every 1Min bar too) OOMKilled the pod in
    # production. The request itself must narrow the server-side query.
    start = AS_OF - timedelta(days=4)
    captured = {}

    def respond(request):
        import json
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"rows": bars_rows("AAPL", [100.0, 101.0, 99.0, 102.0], start)})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    market.returns_and_prices(["AAPL"], AS_OF)
    assert captured["timeframes"] == ["1Day"]
    assert "limit" not in captured


def test_returns_and_prices_raises_on_insufficient_history():
    start = AS_OF - timedelta(days=10)

    def respond(request):
        return httpx.Response(200, json={"rows": bars_rows("AAPL", [100.0, 101.0], start)})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    with pytest.raises(InsufficientData, match="insufficient bars"):
        market.returns_and_prices(["AAPL"], AS_OF)


def test_returns_and_prices_raises_on_stale_bar():
    start = AS_OF - timedelta(days=30)

    def respond(request):
        return httpx.Response(200, json={"rows": bars_rows("AAPL", [100.0, 101.0, 99.0, 102.0], start)})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    with pytest.raises(InsufficientData, match="stale bar"):
        market.returns_and_prices(["AAPL"], AS_OF)


def test_beta_and_volume_raises_on_missing_or_stale_feature():
    def respond(request):
        return httpx.Response(200, json={"rows": [
            {"symbol": "AAPL", "stale": False, "values": {"beta_126": 1.1, "adv_20": 5_000_000.0}},
            {"symbol": "SPY", "stale": True, "values": {"beta_126": 1.0, "adv_20": 1.0}},
        ]})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    result = market.beta_and_volume(["AAPL"], AS_OF)
    assert result["AAPL"] == {"beta": 1.1, "volume": 5_000_000.0}
    with pytest.raises(InsufficientData, match="missing point-in-time"):
        market.beta_and_volume(["SPY"], AS_OF)


def test_spread_fraction_returns_none_on_no_valid_quotes():
    def respond(request):
        return httpx.Response(200, json={"rows": []})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    assert market.spread_fraction("AAPL", AS_OF) is None


def test_spread_fraction_computed_from_latest_quote():
    def respond(request):
        return httpx.Response(200, json={"rows": [
            {"timestamp": "2026-11-30T00:00:00Z", "bid_price": 99.0, "ask_price": 101.0},
            {"timestamp": "2026-12-01T00:00:00Z", "bid_price": 100.0, "ask_price": 102.0},
        ]})
    market = MarketData(SETTINGS, client=httpx.Client(transport=httpx.MockTransport(respond)))
    frac = market.spread_fraction("AAPL", AS_OF)
    assert frac == pytest.approx(2.0 / 101.0)
