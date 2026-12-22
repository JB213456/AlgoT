"""Authenticated role separated API; only the execution role can consume approvals."""
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
import threading
import hmac
import json
import logging
import os
from fastapi import FastAPI, Header, HTTPException, Response, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge, CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from .contracts import Limits, Snapshot, Proposal, Fill, Control
from .service import RiskService
from .models import metrics

log = logging.getLogger("risk_management")
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(message)s'))
    log.addHandler(handler)
log.setLevel(logging.INFO)
DECISIONS = Counter("risk_decisions_total", "Risk decisions", ["status"])
FAILURES = Counter("risk_failures_total", "Risk failures", ["reason"])
ACTIVE = Gauge("risk_active_approvals", "Active risk approvals")


class HeartbeatRequest(BaseModel):
    service: str


class ReleaseRequest(BaseModel):
    approval_id: str
    broker_report_id: str
    reason: str = Field(min_length=1)


class CancelAck(BaseModel):
    request_id: str = Field(min_length=1)


class CancelRequest(BaseModel):
    reason: str = Field(min_length=1)


class ConsumeRequest(BaseModel):
    approval_id: str
    token: str
    order_id: str
    exact_order: list = Field(min_length=7, max_length=7)


def create_app(limits=None, db_path=None, keys=None, signing_key=None):
    if limits is None:
        path = os.environ.get("RISK_POLICY_PATH")
        if not path:
            raise RuntimeError("RISK_POLICY_PATH required")
        with open(path, encoding="utf8") as stream:
            limits = Limits.model_validate(json.load(stream))
    if keys is None:
        keys = {role: os.environ.get(f"RISK_{role.upper()}_KEY", "") for role in ("portfolio", "reconciler", "execution", "operator")}
    if any(len(value) < 32 for value in keys.values()) or len(set(keys.values())) != 4:
        raise RuntimeError("four distinct role keys of at least 32 characters required")
    signing_key = signing_key or os.environ.get("RISK_SIGNING_KEY", "")
    service = RiskService(db_path or os.environ.get("RISK_DB_PATH", "/data/risk.sqlite3"), limits, signing_key)
    stop = threading.Event()
    worker = None

    def monitoring_loop():
        while not stop.is_set():
            try:
                service.monitor_once()
            except Exception:
                log.exception("risk monitor failed")
            stop.wait(5)

    @asynccontextmanager
    async def lifespan(_):
        nonlocal worker
        worker = threading.Thread(target=monitoring_loop, name="risk-monitor", daemon=True)
        worker.start()
        yield
        stop.set()
        worker.join(timeout=10)
        service.close()

    app = FastAPI(title="AlgoT Risk Management", version="1.0.0", lifespan=lifespan)
    app.state.risk = service

    @app.exception_handler(RequestValidationError)
    async def invalid_state_handler(request: Request, exc: RequestValidationError):
        # Server-side only (never in the 422 response body below, which stays
        # generic on purpose) -- added 2026-12-15 because this handler had no
        # way to tell which Snapshot/Fill invariant actually failed each
        # cycle, only that one did (INVALID_STATE_UPDATE), which isn't
        # enough to fix the real bug behind Reconciler's recurring 422s.
        log.warning("validation error on %s: %s", request.url.path, exc.errors())
        supplied = request.headers.get("X-API-Key", "")
        if supplied:
            reason = None
            if request.url.path == "/v1/state" and hmac.compare_digest(supplied, keys["reconciler"]):
                reason = "INVALID_STATE_UPDATE"
            if request.url.path == "/v1/executions" and hmac.compare_digest(supplied, keys["execution"]):
                reason = "INVALID_EXECUTION_REPORT"
            if reason:
                try:
                    service.trip(reason)
                except Exception:
                    log.exception("failed to trip risk switch after invalid update")
        return JSONResponse(status_code=422, content={"detail": "invalid request"})

    def auth(role, key):
        if not key or not hmac.compare_digest(key, keys[role]):
            raise HTTPException(401, "unauthorized")

    @app.get("/health/live")
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        try:
            service.db.execute("SELECT 1").fetchone()
            service.verify_audit()
            if not service.monitor_once()["healthy"]:
                raise ValueError("risk inputs stale")
            _, snapshot = service.state()
            now = datetime.now(timezone.utc)
            if now - snapshot.as_of > timedelta(seconds=limits.max_account_age_seconds):
                raise ValueError("stale account")
            if any(now - i.as_of > timedelta(seconds=limits.max_market_age_seconds) for i in snapshot.instruments):
                raise ValueError("stale market")
            if worker and not worker.is_alive():
                raise ValueError("risk monitor stopped")
        except Exception as exc:
            raise HTTPException(503, "risk state unavailable") from exc
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics_endpoint():
        ACTIVE.set(service.db.execute("SELECT COUNT(*) FROM approvals WHERE status='active'").fetchone()[0])
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.put("/v1/state")
    async def state(snapshot: Snapshot, x_api_key: str | None = Header(None)):
        auth("reconciler", x_api_key)
        try:
            return service.set_state(snapshot)
        except Exception as exc:
            FAILURES.labels("state").inc()
            try:
                service.trip("INVALID_STATE_UPDATE")
            except Exception:
                log.exception("failed to trip risk switch after state failure")
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/proposals")
    async def proposals(proposal: Proposal, x_api_key: str | None = Header(None), idempotency_key: str | None = Header(None)):
        auth("portfolio", x_api_key)
        if idempotency_key != proposal.proposal_id:
            raise HTTPException(400, "idempotency key mismatch")
        try:
            result = service.decide(proposal)
            DECISIONS.labels(result["status"]).inc()
            log.info(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "event": "risk_decision", "proposal_id": proposal.proposal_id, "decision_id": result["decision_id"], "status": result["status"], "reasons": result["reasons"]}))
            return result
        except Exception as exc:
            FAILURES.labels("proposal").inc()
            raise HTTPException(503, "risk decision unavailable") from exc

    @app.get("/v1/approvals/{proposal_id}")
    async def approval(proposal_id: str, x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        try:
            return service.get_approval(proposal_id)
        except Exception as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/v1/approvals/consume")
    async def consume(body: ConsumeRequest, x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        try:
            return service.consume(body.approval_id, body.token, body.order_id, body.exact_order)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/executions")
    async def execution(fill: Fill, x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        try:
            return service.fill(fill)
        except Exception as exc:
            service.trip("INVALID_EXECUTION_REPORT")
            raise HTTPException(409, str(exc)) from exc

    @app.get("/v1/executions/{fill_id}")
    async def execution_status(fill_id: str, x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        try:
            return service.get_fill(fill_id)
        except Exception as exc:
            raise HTTPException(404, "execution unavailable") from exc

    @app.post("/v1/heartbeat")
    async def heartbeat(body: HeartbeatRequest, x_api_key: str | None = Header(None)):
        auth("reconciler", x_api_key)
        try:
            return service.heartbeat(body.service)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/emergency/cancel-request")
    async def cancel_request(body: CancelRequest, x_api_key: str | None = Header(None)):
        auth("operator", x_api_key)
        return service.request_cancellation(body.reason)

    @app.get("/v1/emergency/cancel-requests")
    async def cancel_requests(x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        return {"requests": service.cancellation_requests()}

    @app.post("/v1/emergency/cancel-ack")
    async def cancel_ack(body: CancelAck, x_api_key: str | None = Header(None)):
        auth("execution", x_api_key)
        try:
            return service.acknowledge_cancellation(body.request_id)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/approvals/release")
    async def release(body: ReleaseRequest, x_api_key: str | None = Header(None)):
        auth("operator", x_api_key)
        try:
            return service.release_consumed(body.approval_id, body.broker_report_id, body.reason)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/emergency/reduction-mode")
    async def reduction_mode(body: CancelRequest, x_api_key: str | None = Header(None)):
        auth("operator", x_api_key)
        try:
            return service.enable_reduction_mode(body.reason)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/controls")
    async def control(body: Control, x_api_key: str | None = Header(None)):
        auth("operator", x_api_key)
        try:
            return service.control(body)
        except Exception as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/v1/risk-state")
    async def risk_state(x_api_key: str | None = Header(None)):
        auth("operator", x_api_key)
        version, snapshot = service.state()
        instruments = {i.symbol: i for i in snapshot.instruments}
        liquidation_days = {p.symbol: abs(p.quantity) / (instruments[p.symbol].daily_volume * limits.max_participation_fraction) for p in snapshot.positions}
        return {"version": version, "report_id": snapshot.report_id, "metrics": metrics(snapshot), "liquidation_days": liquidation_days, "controls": [dict(row) for row in service.db.execute("SELECT * FROM controls")], "decisions": [dict(row) for row in service.db.execute("SELECT seq,at,kind,hash FROM decisions ORDER BY seq DESC LIMIT 100")]}

    return app


# Uvicorn imports the app only after explicit policy and credentials are present.
app = create_app() if os.environ.get("RISK_POLICY_PATH") else None
