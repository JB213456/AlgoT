"""HTTP contract checks for the task queue / provider cooldown endpoints."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_API_KEYS", "test-key")
    monkeypatch.setenv("UNIFIED_DB_PATH", str(tmp_path / "market_data.duckdb"))
    from server.unified_app import app
    with TestClient(app) as c:
        c.headers.update({"X-API-Key": "test-key"})
        yield c


def test_health_responds_ok_while_the_db_lock_is_held_by_another_request(client):
    from server.unified_app import get_db
    db = get_db()
    assert db._lock.acquire(timeout=1.0)
    try:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
    finally:
        db._lock.release()


def test_enqueue_is_idempotent_and_claim_respects_priority(client):
    body = {"provider": "alpaca", "dataset": "bars", "symbol": "AAPL",
            "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z", "timeframe": "1Min"}
    first = client.post("/v1/tasks", json=body).json()["id"]
    again = client.post("/v1/tasks", json=body).json()["id"]
    assert first == again

    high = client.post("/v1/tasks", json={**body, "symbol": "MSFT", "priority": 1}).json()["id"]
    claimed = client.post("/v1/tasks/claim", json={"worker_id": "w1", "lease_seconds": 60}).json()["tasks"]
    assert len(claimed) == 1 and claimed[0]["id"] == high


def test_fail_without_retry_is_terminal(client):
    body = {"provider": "lse", "dataset": "bars", "symbol": "VOD",
            "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z"}
    task_id = client.post("/v1/tasks", json=body).json()["id"]
    client.post("/v1/tasks/claim", json={"worker_id": "w1", "lease_seconds": 60})
    client.post(f"/v1/tasks/{task_id}/fail", json={"error": "unrecoverable", "retry": False})
    tasks = client.get("/v1/tasks", params={"status": "failed"}).json()["tasks"]
    assert tasks and tasks[0]["id"] == task_id


def test_provider_cooldown_round_trip_blocks_claims(client):
    body = {"provider": "lse", "dataset": "bars", "symbol": "VOD",
            "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z"}
    client.post("/v1/tasks", json=body)

    until = "2099-01-01T00:00:00Z"
    client.post("/v1/providers/lse/cooldown", json={"until": until, "reason": "daily quota exhausted"})
    cooldown = client.get("/v1/providers/lse/cooldown").json()["cooldown"]
    assert cooldown["reason"] == "daily quota exhausted"

    claimed = client.post("/v1/tasks/claim",
                          json={"worker_id": "w1", "lease_seconds": 60, "providers": ["lse"]}).json()["tasks"]
    assert claimed == []

    client.delete("/v1/providers/lse/cooldown")
    assert client.get("/v1/providers/lse/cooldown").json()["cooldown"] is None
    claimed = client.post("/v1/tasks/claim",
                          json={"worker_id": "w1", "lease_seconds": 60, "providers": ["lse"]}).json()["tasks"]
    assert len(claimed) == 1


def test_provider_reservation_round_trip_and_expiry(client):
    assert client.get("/v1/providers/alpaca/reservation").json()["reservation"] is None
    client.post("/v1/providers/alpaca/reservation",
                json={"owner": "live-ingestion", "reserved_per_minute": 200, "ttl_seconds": 60})
    reservation = client.get("/v1/providers/alpaca/reservation").json()["reservation"]
    assert reservation == {"provider": "alpaca", "owner": "live-ingestion", "reserved_per_minute": 200.0}

    client.post("/v1/providers/alpaca/reservation",
                json={"owner": "live-ingestion", "reserved_per_minute": 200, "ttl_seconds": -1})
    assert client.get("/v1/providers/alpaca/reservation").json()["reservation"] is None


def test_monitoring_status_endpoint_reports_task_and_cooldown_state(client):
    client.post("/v1/tasks", json={
        "provider": "alpaca", "dataset": "bars", "symbol": "AAPL",
        "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z",
    })
    client.post("/v1/providers/lse/cooldown", json={"until": "2099-01-01T00:00:00Z", "reason": "quota"})
    status = client.get("/v1/monitoring/status").json()
    assert status["pending_work"] == 1
    assert status["provider_cooldowns"][0]["provider"] == "lse"
    assert "database_bytes" in status


def test_point_in_time_endpoint_filters_by_timeframe(client):
    bars = [
        {"symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
         "timestamp": "2024-01-02T14:30:00Z", "open": 100.0, "high": 100.5, "low": 99.5,
         "close": 100.25, "volume": 10.0, "trade_count": 1, "vwap": 100.0},
        {"symbol": "AAPL", "asset_class": "equity", "timeframe": "1Day",
         "timestamp": "2024-01-02T00:00:00Z", "open": 99.0, "high": 101.0, "low": 98.5,
         "close": 100.0, "volume": 1000.0, "trade_count": 50, "vwap": 99.8},
    ]
    client.post("/v1/datasets/bars/write", json={"provider": "alpaca", "source": "backfill", "records": bars})

    response = client.post("/v1/datasets/bars/point-in-time", json={
        "symbols": ["AAPL"], "timeframes": ["1Day"], "as_of": "2099-01-01T00:00:00Z", "dedup": None,
    })
    rows = response.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["timeframe"] == "1Day"


def test_aggregate_bars_endpoint_derives_hourly_bars(client):
    base = "2024-01-02T14:00:00Z"
    bars = [
        {"symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
         "timestamp": (datetime.fromisoformat(base) + timedelta(minutes=i)).isoformat(),
         "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.25, "volume": 10.0,
         "trade_count": 1, "vwap": 100.0}
        for i in range(60)
    ]
    client.post("/v1/datasets/bars/write", json={"provider": "alpaca", "source": "backfill", "records": bars})

    response = client.post("/v1/datasets/bars/aggregate", json={
        "symbol": "AAPL", "from_timeframe": "1Min", "to_timeframe": "1Hour",
        "start": "2024-01-02T00:00:00Z", "end": "2024-01-03T00:00:00Z",
    })
    assert response.json() == {"rows_written": 1}


def test_aggregate_bars_endpoint_rejects_unsupported_target(client):
    response = client.post("/v1/datasets/bars/aggregate", json={
        "symbol": "AAPL", "from_timeframe": "1Min", "to_timeframe": "5Min",
        "start": "2024-01-02T00:00:00Z", "end": "2024-01-03T00:00:00Z",
    })
    assert response.status_code == 400


def test_deduplicate_endpoint_is_a_noop_on_already_clean_data(client):
    """The HTTP contract, on data write() already kept clean (idempotent
    writes mean a repeated write never creates a duplicate here) -- the
    real duplicate-removal behavior itself is covered directly against
    UnifiedMarketDataDB in test_unified.py, which can seed a raw duplicate
    row the HTTP write path no longer allows.
    """
    bar = {
        "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
        "timestamp": "2024-01-02T14:30:00Z", "open": 1, "high": 2, "low": 0.5,
        "close": 1.5, "volume": 100.0, "trade_count": 10, "vwap": 1.5,
    }
    client.post("/v1/datasets/bars/write", json={"provider": "alpaca", "source": "backfill", "records": [bar]})
    client.post("/v1/datasets/bars/write", json={"provider": "alpaca", "source": "backfill", "records": [bar]})

    result = client.post("/v1/datasets/bars/integrity/deduplicate").json()
    assert result == {"dataset": "bars", "rows_removed": 0, "coverage_rows_rebuilt": 1}


def test_purge_provider_endpoint_removes_only_that_providers_rows(client):
    bar = {
        "symbol": "AAPL", "asset_class": "equity", "timeframe": "1Min",
        "timestamp": "2024-01-02T14:30:00Z", "open": 1, "high": 2, "low": 0.5,
        "close": 1.5, "volume": 100.0, "trade_count": 10, "vwap": 1.5,
    }
    client.post("/v1/datasets/bars/write", json={"provider": "sec_edgar_xbrl/companyfacts",
                                                  "source": "backfill", "records": [bar]})
    client.post("/v1/datasets/bars/write", json={"provider": "alpaca", "source": "backfill",
                                                  "records": [{**bar, "timestamp": "2024-01-03T00:00:00Z"}]})

    result = client.post("/v1/datasets/bars/integrity/purge-provider",
                         params={"provider": "sec_edgar_xbrl/companyfacts"}).json()
    assert result == {"dataset": "bars", "provider": "sec_edgar_xbrl/companyfacts",
                       "rows_removed": 1, "coverage_rows_rebuilt": 1}
    remaining = client.post("/v1/datasets/bars/read", json={"dedup": None}).json()["rows"]
    assert [r["provider"] for r in remaining] == ["alpaca"]


def test_requires_api_key(client):
    client.headers.pop("X-API-Key")
    response = client.post("/v1/tasks", json={
        "provider": "alpaca", "dataset": "bars", "symbol": "AAPL",
        "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z",
    })
    assert response.status_code == 401
