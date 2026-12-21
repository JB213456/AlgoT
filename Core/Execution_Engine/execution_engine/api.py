"""Authenticated paper execution API."""
from contextlib import asynccontextmanager
import hmac
import json
import logging
import threading
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field
from typing import Literal
from prometheus_client import Counter, Gauge, CONTENT_TYPE_LATEST, generate_latest
from .config import Settings
from .gateways import Alpaca, Risk, MarketData
from .service import ExecutionService
from .stream import run_stream

log = logging.getLogger("execution_engine")
logging.basicConfig(level=logging.INFO, format='%(message)s')
ORDERS = Counter("execution_orders_total", "Order submissions", ["result"])
FILLS = Gauge("execution_fills_pending_risk", "Persisted fills not acknowledged by Risk")
SUSPENDED = Gauge("execution_suspended", "New trading suspended")
FILL_LATENCY = Gauge("execution_mean_fill_latency_seconds", "Mean time from order record to fill")
PRICE_IMPROVEMENT = Gauge("execution_price_improvement_vs_limit_bps", "Fill improvement versus approved limit")
ARRIVAL_SLIPPAGE = Gauge("execution_executed_slippage_vs_arrival_mid_bps", "Executed fill slippage versus stored Alpaca arrival mid")
SHARE_FILL_RATE = Gauge("execution_share_fill_rate", "Executed shares divided by requested shares")
PARTIAL_ORDERS = Gauge("execution_partially_filled_orders", "Orders with partial fill history")


class Submit(BaseModel):
    model_config = {"extra": "forbid"}
    proposal_id: str = Field(min_length=1)
    client_order_id: str = Field(min_length=1)
    style: Literal["limit", "marketable_limit"] = "limit"


def create_app(settings=None, broker=None, risk=None, market=None):
    settings = settings or Settings.from_env()
    broker = broker or Alpaca(settings)
    risk = risk or Risk(settings)
    market = market or (MarketData(settings) if settings.market_data_url else None)
    service = ExecutionService(settings.db_path, broker, risk, settings.trading_enabled, settings.account_id, market, settings.max_slippage_bps)
    stop = threading.Event()
    worker = None
    emergency_worker = None

    def emergency_loop():
        while not stop.is_set():
            try:
                service.reconcile()
                service.emergency_cancellations()
            except Exception as exc:
                service.suspend("background reconciliation or risk state unavailable")
                log.warning(json.dumps({"event": "emergency_poll_failed", "reason": type(exc).__name__}))
            stop.wait(5)

    @asynccontextmanager
    async def lifespan(_):
        nonlocal worker, emergency_worker
        if isinstance(broker, Alpaca):
            worker = threading.Thread(target=run_stream, args=(settings, service, stop), daemon=True)
            worker.start()
            emergency_worker = threading.Thread(target=emergency_loop, daemon=True)
            emergency_worker.start()
        yield
        stop.set()
        if worker:
            worker.join(timeout=5)
        if emergency_worker:
            emergency_worker.join(timeout=5)
        service.db.close()

    app = FastAPI(title="AlgoT Execution Engine", version="0.1.0", lifespan=lifespan)
    app.state.execution = service

    def auth(key):
        if not key or not hmac.compare_digest(key, settings.inbound_key):
            raise HTTPException(401, "unauthorized")

    def operator_auth(key):
        if not key or not settings.operator_key or not hmac.compare_digest(key, settings.operator_key):
            raise HTTPException(401, "operator unauthorized")

    @app.get("/health/live")
    async def live(): return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        # No verify_audit here: it re-hashes the whole chain (seconds), which
        # blew the 1s probe; submit/reconcile/resume still verify and fail closed.
        try:
            service.db.execute("SELECT 1").fetchone()
            if worker and not worker.is_alive():
                raise ValueError("stream worker stopped")
            if emergency_worker and not emergency_worker.is_alive():
                raise ValueError("reconciliation worker stopped")
        except Exception as exc:
            raise HTTPException(503, "execution state unavailable") from exc
        return {"status": "ok", "trading_suspended": service.suspended()}

    @app.get("/metrics")
    async def metrics():
        SUSPENDED.set(int(service.suspended()))
        FILLS.set(service.db.execute("SELECT COUNT(*) FROM fills WHERE risk_reported=0").fetchone()[0])
        quality = service.quality()
        SHARE_FILL_RATE.set(quality["share_fill_rate"])
        PARTIAL_ORDERS.set(quality["partially_filled_orders"])
        if quality["mean_fill_latency_seconds"] is not None:
            FILL_LATENCY.set(quality["mean_fill_latency_seconds"])
            PRICE_IMPROVEMENT.set(quality["price_improvement_vs_approved_limit_bps"])
        if quality["executed_slippage_vs_arrival_mid_bps"] is not None:
            ARRIVAL_SLIPPAGE.set(quality["executed_slippage_vs_arrival_mid_bps"])
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/orders")
    async def submit(body: Submit, x_api_key: str | None = Header(None)):
        auth(x_api_key)
        try:
            result = service.submit(body.proposal_id, body.client_order_id, body.style)
            ORDERS.labels("accepted").inc()
            log.info(json.dumps({"event": "order_submission", "client_id": body.client_order_id, "state": result["state"]}))
            return result
        except Exception as exc:
            ORDERS.labels("rejected").inc()
            log.warning(json.dumps({"event": "order_rejected", "client_id": body.client_order_id, "reason": type(exc).__name__}))
            raise HTTPException(409, "order unavailable; inspect status and reconcile") from exc

    @app.get("/v1/orders/{client_id}")
    async def order(client_id: str, x_api_key: str | None = Header(None)):
        auth(x_api_key)
        result = service.status(client_id)
        if not result:
            raise HTTPException(404, "unknown order")
        return result

    @app.post("/v1/orders/{client_id}/cancel")
    async def cancel(client_id: str, x_api_key: str | None = Header(None)):
        auth(x_api_key)
        try:
            return service.cancel(client_id)
        except Exception as exc:
            raise HTTPException(409, "cancellation uncertain; reconcile") from exc

    @app.post("/v1/orders/{client_id}/replace")
    async def replace(client_id: str, body: Submit, x_api_key: str | None = Header(None)):
        auth(x_api_key)
        try:
            return service.replace(client_id, body.proposal_id, body.client_order_id, body.style)
        except Exception as exc:
            raise HTTPException(409, "replacement pending or denied; inspect both order IDs") from exc

    @app.post("/v1/reconcile")
    async def reconcile(x_api_key: str | None = Header(None)):
        auth(x_api_key)
        try:
            return service.reconcile()
        except Exception as exc:
            service.suspend("reconciliation unavailable")
            raise HTTPException(503, "reconciliation unavailable") from exc

    @app.get("/v1/account")
    async def account(x_api_key: str | None = Header(None)):
        auth(x_api_key)
        return broker.account()

    @app.get("/v1/positions")
    async def positions(x_api_key: str | None = Header(None)):
        auth(x_api_key)
        return broker.positions()

    @app.get("/v1/connectivity")
    async def connectivity(x_api_key: str | None = Header(None)):
        auth(x_api_key)
        try:
            account = broker.account()
            return {"connected": account.get("status") == "ACTIVE", "account_id": account.get("id")}
        except Exception as exc:
            raise HTTPException(503, "broker unavailable") from exc

    @app.get("/v1/quality")
    async def quality(x_api_key: str | None = Header(None)):
        auth(x_api_key)
        return service.quality()

    @app.post("/v1/controls/suspend")
    async def suspend(x_api_key: str | None = Header(None)):
        operator_auth(x_api_key)
        service.suspend("operator request")
        return {"suspended": True}

    @app.post("/v1/controls/resume")
    async def resume(x_api_key: str | None = Header(None)):
        operator_auth(x_api_key)
        try:
            service.resume()
        except Exception as exc:
            raise HTTPException(409, "resume denied") from exc
        return {"suspended": False}

    return app


