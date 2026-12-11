import httpx
import asyncio
import json
from datetime import datetime, timedelta, timezone
import pytest
from execution_engine.api import create_app
import execution_engine.api as api_module
from execution_engine.config import Settings
from execution_engine.gateways import Alpaca, GatewayError, MarketData, Risk as RiskGateway
from execution_engine.service import ExecutionService
from test_engine import Broker, Risk


def settings(tmp_path):
    return Settings("b" * 32, "s" * 32, "r" * 32, "i" * 32, "http://algot-risk-management.algot-core.svc:8080", str(tmp_path / "orders.sqlite"), trading_enabled=True, account_id="paper-1", operator_key="o" * 32)


@pytest.mark.anyio
async def test_api_auth_and_paper_limit(tmp_path):
    broker, risk = Broker(), Risk()
    app = create_app(settings(tmp_path), broker, risk)
    app.state.execution.resume()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        assert (await client.post("/v1/orders", json={"proposal_id": "p", "client_order_id": "order-1"})).status_code == 401
        assert (await client.post("/v1/orders", headers={"X-API-Key": "i" * 32}, json={"proposal_id": "p", "client_order_id": "order-1", "qty": 999})).status_code == 422
        response = await client.post("/v1/orders", headers={"X-API-Key": "i" * 32}, json={"proposal_id": "p", "client_order_id": "order-1"})
        assert response.status_code == 200
        assert broker.sent[0]["type"] == "limit"
        assert (await client.get("/v1/quality", headers={"X-API-Key": "i" * 32})).json()["orders"] == 1
        assert (await client.post("/v1/controls/resume", headers={"X-API-Key": "i" * 32})).status_code == 401
        assert (await client.post("/v1/controls/suspend", headers={"X-API-Key": "o" * 32})).status_code == 200


def test_real_length_broker_key_accepted(monkeypatch):
    # Alpaca issues short, fixed-format key IDs (~20-26 chars) that we have
    # no control over -- only the secrets we generate ourselves must be
    # >=32 chars and pairwise distinct.
    for name, value in {"EXECUTION_MODE": "paper", "EXECUTION_LIVE_ENABLED": "false", "ALPACA_TRADING_KEY": "PK" + "b" * 18, "ALPACA_TRADING_SECRET": "s" * 32, "RISK_EXECUTION_KEY": "r" * 32, "EXECUTION_API_KEY": "i" * 32, "EXECUTION_OPERATOR_KEY": "o" * 32, "RISK_URL": "http://algot-risk-management.algot-core.svc:8080"}.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert settings.broker_key == "PK" + "b" * 18


def test_empty_broker_key_still_rejected(monkeypatch):
    for name, value in {"EXECUTION_MODE": "paper", "EXECUTION_LIVE_ENABLED": "false", "ALPACA_TRADING_KEY": "", "ALPACA_TRADING_SECRET": "s" * 32, "RISK_EXECUTION_KEY": "r" * 32, "EXECUTION_API_KEY": "i" * 32, "EXECUTION_OPERATOR_KEY": "o" * 32, "RISK_URL": "http://algot-risk-management.algot-core.svc:8080"}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="five distinct injected credentials"):
        Settings.from_env()


def test_live_configuration_rejected(monkeypatch):
    monkeypatch.setenv("EXECUTION_MODE", "live")
    with pytest.raises(ValueError, match="live trading"):
        Settings.from_env()


def test_live_endpoint_and_shared_market_credential_rejected(monkeypatch):
    for name, value in {"EXECUTION_MODE": "paper", "EXECUTION_LIVE_ENABLED": "false", "ALPACA_TRADING_KEY": "b" * 32, "ALPACA_TRADING_SECRET": "s" * 32, "RISK_EXECUTION_KEY": "r" * 32, "EXECUTION_API_KEY": "i" * 32, "EXECUTION_OPERATOR_KEY": "o" * 32, "RISK_URL": "http://algot-risk-management.algot-core.svc:8080", "ALPACA_TRADING_URL": "https://api.alpaca.markets", "MARKET_DATA_URL": "http://market-data-db-unified.algot-data.svc:8001", "MARKET_DATA_API_KEY": "b" * 32}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="paper trading endpoint"):
        Settings.from_env()
    monkeypatch.setenv("ALPACA_TRADING_URL", "https://paper-api.alpaca.markets")
    with pytest.raises(ValueError, match="dedicated market data credential"):
        Settings.from_env()


def test_broker_rate_limit_is_explicit(tmp_path):
    def respond(request):
        return httpx.Response(429, json={"message": "too many requests"})
    broker = Alpaca(settings(tmp_path), transport=httpx.MockTransport(respond))
    with pytest.raises(GatewayError, match="rate limit"):
        broker.account()


def test_read_rate_limit_retries_once_but_submit_never_retries(tmp_path):
    calls = []
    def respond(request):
        calls.append(request.method)
        if request.method == "GET" and calls.count("GET") == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if request.method == "POST":
            return httpx.Response(429)
        return httpx.Response(200, json={"status": "ACTIVE"})
    broker = Alpaca(settings(tmp_path), transport=httpx.MockTransport(respond))
    assert broker.account()["status"] == "ACTIVE"
    with pytest.raises(GatewayError):
        broker.submit({"client_order_id": "x"})
    assert calls == ["GET", "GET", "POST"]


def test_http_adapters_consume_exact_risk_tuple_before_alpaca_post(tmp_path):
    events = []
    broker_order = None
    exact = ["order-1", "AAPL", "buy", 2, 100, "alpha", {"alpha": 1}]
    def broker_response(request):
        nonlocal broker_order
        path = request.url.path
        if path == "/v2/account":
            return httpx.Response(200, json={"id": "paper-1", "status": "ACTIVE", "cash": "10000", "buying_power": "10000"})
        if path == "/v2/positions":
            return httpx.Response(200, json=[])
        if path == "/v2/orders" and request.method == "GET":
            return httpx.Response(200, json=[broker_order] if broker_order else [])
        if path == "/v2/assets/AAPL":
            return httpx.Response(200, json={"class": "us_equity", "tradable": True, "status": "active"})
        if path == "/v2/orders:by_client_order_id":
            return httpx.Response(200, json=broker_order) if broker_order else httpx.Response(404)
        if path == "/v2/orders" and request.method == "POST":
            assert events[-1] == "risk_consumed"
            body = json.loads(request.content)
            assert body == {"symbol": "AAPL", "side": "buy", "qty": "2", "type": "limit", "time_in_force": "day", "limit_price": "100", "client_order_id": "order-1"}
            events.append("broker_post")
            broker_order = {**body, "id": "broker-1", "status": "accepted", "filled_qty": "0"}
            return httpx.Response(200, json=broker_order)
        raise AssertionError((request.method, path))
    def risk_response(request):
        if request.url.path == "/v1/approvals/proposal-1":
            return httpx.Response(200, json={"contract_version": "1", "proposal_id": "proposal-1", "status": "approved", "decision_id": "approval-1", "approval": {"token": "signed", "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(), "execution_policy": "limit_only", "orders": [exact]}})
        if request.url.path == "/v1/approvals/consume":
            assert json.loads(request.content)["exact_order"] == exact
            events.append("risk_consumed")
            return httpx.Response(200, json={"status": "consumed", "approval_id": "approval-1", "order_id": "order-1"})
        raise AssertionError(request.url.path)
    config = settings(tmp_path)
    broker = Alpaca(config, transport=httpx.MockTransport(broker_response))
    risk = RiskGateway(config, transport=httpx.MockTransport(risk_response))
    service = ExecutionService(config.db_path, broker, risk, True, "paper-1")
    service.resume()
    assert service.submit("proposal-1", "order-1")["state"] == "accepted"
    assert events == ["risk_consumed", "broker_post"]


def test_market_database_uses_separate_read_key(tmp_path):
    config = settings(tmp_path)
    config = Settings(**{**config.__dict__, "market_data_url": "http://market-data-db-unified.algot-data.svc:8001", "market_data_key": "m" * 32})
    def respond(request):
        assert request.headers["X-API-Key"] == "m" * 32
        assert "APCA-API-KEY-ID" not in request.headers
        assert request.url.path == "/v1/datasets/quotes/latest/AAPL"
        return httpx.Response(200, json={"row": {"symbol": "AAPL"}})
    market = MarketData(config, transport=httpx.MockTransport(respond))
    assert market.quote("AAPL") == {"symbol": "AAPL"}


@pytest.mark.anyio
async def test_background_risk_state_failure_suspends_new_orders(tmp_path, monkeypatch):
    broker, risk = Broker(), Risk()
    monkeypatch.setattr(api_module, "Alpaca", Broker)
    monkeypatch.setattr(api_module, "run_stream", lambda _settings, _service, stop: stop.wait())
    app = create_app(settings(tmp_path), broker, risk)
    app.state.execution.resume()
    def unavailable():
        raise TimeoutError("risk emergency state unavailable")
    risk.cancel_requests = unavailable
    async with app.router.lifespan_context(app):
        for _ in range(50):
            if app.state.execution.suspended():
                break
            await asyncio.sleep(0.01)
        assert app.state.execution.suspended()
        assert broker.sent == []
