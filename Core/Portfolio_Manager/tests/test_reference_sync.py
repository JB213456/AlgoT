import json
from datetime import datetime, timezone

import httpx
import pytest

from portfolio_manager.reference_sync import sync_metadata

NOW = datetime.now(timezone.utc)


def test_sync_posts_only_rows_with_sector_and_asset_class():
    rows = [
        {
            "symbol": "AAPL",
            "asset_class": "equity",
            "sector": "Technology",
            "timestamp": "2026-01-01T00:00:00Z",
        },
        {
            "symbol": "VIX",
            "asset_class": "index",
            "sector": None,
            "timestamp": "2026-01-01T00:00:00Z",
        },
    ]
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/datasets/reference/point-in-time":
            return httpx.Response(200, json={"rows": rows})
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "created"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = sync_metadata(
        "http://market-data", "md-key", "http://portfolio", "pm-key",
        as_of=NOW, client=client,
    )
    assert result == {"posted": 1, "skipped": 1}
    assert posted == [
        {
            "contract_version": "1",
            "symbol": "AAPL",
            "effective_at": "2026-01-01T00:00:00Z",
            "asset_class": "equity",
            "sector": "Technology",
            "factors": {},
            "source": "reference_sync",
        }
    ]


def test_sync_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        sync_metadata(
            "http://market-data", "md-key", "http://portfolio", "pm-key",
            as_of=NOW, client=client,
        )
