from datetime import datetime, timezone

import pandas as pd
import pytest
import respx
from httpx import Response

from feature_engineering.source import MarketDataClient


def test_rejects_non_http_url():
    with pytest.raises(ValueError, match="HTTP"):
        MarketDataClient("not-a-url", "key")


def test_accepts_http_and_https_urls():
    MarketDataClient("http://db:8001", "key").close()
    MarketDataClient("https://db:8001", "key").close()


def test_read_rejects_unsupported_dataset():
    client = MarketDataClient("http://db:8001", "key")
    try:
        with pytest.raises(ValueError, match="unsupported dataset"):
            client.read("not_a_real_dataset", symbols=["AAPL"], start=None,
                       end=datetime.now(timezone.utc), as_of=datetime.now(timezone.utc))
    finally:
        client.close()


def test_read_posts_point_in_time_request_with_expected_shape():
    client = MarketDataClient("http://db:8001", "key")
    try:
        with respx.mock(base_url="http://db:8001") as mock:
            route = mock.post("/v1/datasets/bars/point-in-time").mock(return_value=Response(200, json={"rows": [
                {"symbol": "AAPL", "timestamp": "2024-01-01T00:00:00Z", "ingested_at": "2024-01-01T00:00:00Z",
                 "close": 100.0},
            ]}))
            as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
            end = datetime(2024, 1, 2, tzinfo=timezone.utc)
            frame = client.read("bars", symbols=["AAPL"], start=None, end=end, as_of=as_of)

            body = route.calls.last.request.content
            assert b'"dedup":"canonical"' in body
            assert b'"start":null' in body
    finally:
        client.close()

    assert len(frame) == 1
    assert frame["close"].iloc[0] == 100.0
    # timestamp/ingested_at columns are parsed to real UTC datetimes, not
    # left as strings -- callers rely on this for date-range filtering.
    assert pd.api.types.is_datetime64_any_dtype(frame["timestamp"])
    assert pd.api.types.is_datetime64_any_dtype(frame["ingested_at"])


def test_read_filters_bars_to_1day_server_side_not_client_side():
    # Regression: an earlier version asked the server for every timeframe
    # and relied on engine.py filtering "1Day" rows out of that after the
    # fact -- for a wide lookback window, the unfiltered response (every
    # 1Min bar live ingestion writes continuously too) OOMKilled this pod
    # in production. The request itself must narrow the server-side query.
    client = MarketDataClient("http://db:8001", "key")
    try:
        with respx.mock(base_url="http://db:8001") as mock:
            route = mock.post("/v1/datasets/bars/point-in-time").mock(
                return_value=Response(200, json={"rows": []}))
            client.read("bars", symbols=["AAPL"], start=None,
                       end=datetime.now(timezone.utc), as_of=datetime.now(timezone.utc))
            assert b'"timeframes":["1Day"]' in route.calls.last.request.content
    finally:
        client.close()


def test_read_does_not_filter_timeframes_for_non_bar_datasets():
    client = MarketDataClient("http://db:8001", "key")
    try:
        with respx.mock(base_url="http://db:8001") as mock:
            route = mock.post("/v1/datasets/quotes/point-in-time").mock(
                return_value=Response(200, json={"rows": []}))
            client.read("quotes", symbols=["AAPL"], start=None,
                       end=datetime.now(timezone.utc), as_of=datetime.now(timezone.utc))
            assert b"timeframes" not in route.calls.last.request.content
    finally:
        client.close()


def test_read_raises_when_response_exceeds_max_rows():
    client = MarketDataClient("http://db:8001", "key", max_rows=2)
    try:
        with respx.mock(base_url="http://db:8001") as mock:
            rows = [{"symbol": "AAPL", "timestamp": "2024-01-01T00:00:00Z", "close": 1.0}] * 3
            mock.post("/v1/datasets/bars/point-in-time").mock(return_value=Response(200, json={"rows": rows}))
            with pytest.raises(ValueError, match="row limit"):
                client.read("bars", symbols=["AAPL"], start=None,
                           end=datetime.now(timezone.utc), as_of=datetime.now(timezone.utc))
    finally:
        client.close()


def test_read_sends_api_key_header():
    client = MarketDataClient("http://db:8001", "the-key")
    try:
        with respx.mock(base_url="http://db:8001") as mock:
            route = mock.post("/v1/datasets/bars/point-in-time").mock(return_value=Response(200, json={"rows": []}))
            client.read("bars", symbols=["AAPL"], start=None,
                       end=datetime.now(timezone.utc), as_of=datetime.now(timezone.utc))
            assert route.calls.last.request.headers["X-API-Key"] == "the-key"
    finally:
        client.close()
