"""HTTP contract checks for the task queue / provider cooldown endpoints."""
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


def test_requires_api_key(client):
    client.headers.pop("X-API-Key")
    response = client.post("/v1/tasks", json={
        "provider": "alpaca", "dataset": "bars", "symbol": "AAPL",
        "start": "2024-01-01T00:00:00Z", "end": "2024-01-02T00:00:00Z",
    })
    assert response.status_code == 401
