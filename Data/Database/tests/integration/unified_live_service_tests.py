#!/usr/bin/env python3
"""Small live contract test for the Oracle unified Service and client policy."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone

base = os.environ["DB_URL"].rstrip("/")
key = os.environ["MARKET_DATA_DB_API_KEY"]
tag = os.environ.get("RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
symbol = f"ZZ-UNIFIED-{tag}"
provider = f"itest-unified-{tag}"


def call(method: str, path: str, body: dict | None = None, *, auth: bool = True) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
    )
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if auth:
        request.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def bar(close: float, event: str, ingested: str) -> dict:
    return {
        "symbol": symbol, "asset_class": "equity", "timeframe": "1Min",
        "timestamp": event, "open": close, "high": close, "low": close,
        "close": close, "volume": 1.0, "trade_count": 1, "vwap": close,
        "ingested_at": ingested,
    }


def write(record: dict) -> None:
    status, body = call("POST", "/v1/datasets/bars/write", {
        "provider": provider, "source": "backfill", "records": [record],
    })
    assert status == 200 and body["rows_written"] == 1, (status, body)


assert call("GET", "/health", auth=False)[1]["status"] == "ok"
assert call("GET", "/v1/storage/status", auth=False)[0] == 401
status, storage = call("GET", "/v1/storage/status")
assert status == 200 and storage["free_bytes"] > storage["minimum_free_bytes"]
status, migration = call("GET", "/v1/migration/status")
assert status == 200 and migration["matched"], (status, migration)
assert any(item["files"] > 0 for item in migration["datasets"])

event0 = "2020-01-06T14:30:00Z"
event1 = "2020-01-06T14:31:00Z"
write(bar(100.0, event0, "2020-01-07T00:00:00Z"))
write(bar(101.0, event0, "2020-01-08T00:00:00Z"))
write(bar(102.0, event1, "2020-01-08T00:00:00Z"))

filters = {"symbols": [symbol], "providers": [provider]}
status, raw = call("POST", "/v1/datasets/bars/read", {**filters, "dedup": None})
assert status == 200 and len(raw["rows"]) == 3, (status, raw)
status, current = call("POST", "/v1/datasets/bars/read", filters)
assert status == 200 and sorted(row["close"] for row in current["rows"]) == [101.0, 102.0]
status, past = call("POST", "/v1/datasets/bars/point-in-time", {
    **filters, "as_of": "2020-01-07T12:00:00Z",
})
assert status == 200 and [row["close"] for row in past["rows"]] == [100.0]
status, latest = call("GET", f"/v1/datasets/bars/latest/{symbol}")
assert status == 200 and latest["row"]["close"] == 102.0
status, gaps = call("GET", f"/v1/datasets/bars/integrity/gaps?symbol={symbol}&max_gap_seconds=30")
assert status == 200 and [item["gap_seconds"] for item in gaps["gaps"]] == [60.0]

print(f"PASS unified live API, PIT, integrity, storage, migration ledger and auth ({symbol})")
