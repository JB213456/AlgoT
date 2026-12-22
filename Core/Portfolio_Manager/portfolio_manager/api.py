"""Versioned internal API. Proposals go only to Risk Management."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import hmac
import json
import logging
import threading
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import Counter, Histogram, CONTENT_TYPE_LATEST, generate_latest
from pydantic import ValidationError
import httpx
from .config import Settings
from .contracts import (
    AccountSnapshot,
    AssetMetadata,
    ExecutionFill,
    OpportunityBatch,
    RebalanceRequest,
)
from .optimizer import InsufficientData, optimise
from .execution import ExecutionGateway
from .risk import RiskGateway
from .source import Sources
from .store import Conflict, Store


class JSONFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps(
            {
                "time": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "message": record.getMessage(),
            }
        )


log = logging.getLogger("portfolio_manager")
log.setLevel(logging.INFO)
log.propagate = False
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    log.addHandler(handler)
PROPOSALS = Counter(
    "portfolio_proposals_total", "Portfolio proposal results", ["status"]
)
RISK = Counter("portfolio_risk_delivery_total", "Risk delivery results", ["status"])
LATENCY = Histogram("portfolio_optimisation_seconds", "Portfolio optimisation latency")


def create_app(settings=None, sources=None, risk_gateway=None, execution_gateway=None):
    settings = settings or Settings.from_env()
    settings.validate()
    store = Store(settings.db_path)
    sources = sources or Sources(settings)
    risk = risk_gateway or (
        RiskGateway(settings.risk_url, settings.risk_api_key)
        if settings.risk_url
        else None
    )
    executor = execution_gateway or (
        ExecutionGateway(settings.execution_url, settings.execution_api_key, settings.execution_style)
        if settings.execution_url
        else None
    )
    stop = threading.Event()
    worker = None

    def deliver(proposal):
        if risk is None:
            return "pending_risk"
        try:
            decision = risk.submit(proposal)
            status = "pending_risk" if decision.status == "pending" else decision.status
            store.record_risk(
                proposal["proposal_id"],
                status,
                risk_response=decision.model_dump(mode="json"),
            )
            RISK.labels(decision.status).inc()
            if status == "approved" and executor:
                # now, not at the next outbox tick: the next account reconcile
                # supersedes every approved proposal not yet submitted
                try:
                    executor.dispatch_approved(store)
                except Exception:
                    log.exception("execution dispatch failed; the outbox retries")
            return status
        except (httpx.HTTPError, ValueError) as exc:
            store.record_risk(proposal["proposal_id"], "pending_risk", error=str(exc))
            RISK.labels("retry").inc()
            log.warning(
                "risk delivery deferred for %s: %s", proposal["proposal_id"], exc
            )
            return "pending_risk"

    def outbox_cycle():
        try:
            if risk:
                risk.dispatch_pending(store)
        except Exception:
            log.exception("risk outbox cycle failed")
        try:
            if executor:
                counts = executor.dispatch_approved(store)
                if any(counts.values()):
                    log.info("execution outbox: %s", counts)
        except Exception:
            log.exception("execution outbox cycle failed")

    def background():
        while not stop.is_set():
            outbox_cycle()
            stop.wait(settings.outbox_interval_seconds)

    @asynccontextmanager
    async def lifespan(_):
        nonlocal worker
        if not settings.api_key or not all(
            (
                settings.aggregator_url,
                settings.aggregator_api_key,
                settings.market_data_url,
                settings.market_data_api_key,
                settings.feature_url,
                settings.feature_api_key,
                settings.risk_url,
                settings.risk_api_key,
            )
        ):
            raise RuntimeError(
                "portfolio, aggregator, market, feature and risk endpoints/keys are required"
            )
        worker = threading.Thread(
            target=background, name="portfolio-risk-outbox", daemon=True
        )
        worker.start()
        yield
        stop.set()
        worker.join(timeout=20)
        store.close()
        sources.close()
        if risk:
            risk.close()

    app = FastAPI(title="AlgoT Portfolio Manager", version="1.0.0", lifespan=lifespan)
    app.state.store = store
    app.state.outbox_cycle = outbox_cycle
    app.state.deliver = deliver

    async def auth(x_api_key: str | None = Header(None)):
        if (
            not settings.api_key
            or not x_api_key
            or not hmac.compare_digest(x_api_key, settings.api_key)
        ):
            raise HTTPException(401, "unauthorized")

    @app.get("/health/live")
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        try:
            store.db.execute("SELECT 1").fetchone()
            if worker and not worker.is_alive():
                raise RuntimeError("outbox stopped")
        except Exception as exc:
            raise HTTPException(503, "state unavailable") from exc
        return {"status": "ok", "risk_configured": risk is not None}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/account/reconcile", dependencies=[Depends(auth)])
    async def reconcile(report: AccountSnapshot):
        if report.as_of > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise HTTPException(422, "future account report")
        try:
            return store.reconcile(report)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/v1/assets/metadata", dependencies=[Depends(auth)])
    async def metadata(body: AssetMetadata):
        if body.effective_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise HTTPException(422, "future metadata")
        try:
            created = store.put_metadata(body)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"symbol": body.symbol, "status": "created" if created else "duplicate"}

    @app.get("/v1/portfolio", dependencies=[Depends(auth)])
    async def portfolio():
        state = store.account()
        if state is None:
            raise HTTPException(404, "no account snapshot")
        result = {
            "contract_version": "1",
            "state": state,
            "reserved_cash": store.reserved_cash(),
            "available_cash": state["cash"] - store.reserved_cash(),
        }
        symbols = sorted(state["positions"])
        if symbols:
            try:
                market = sources.market(symbols, datetime.now(timezone.utc))
                values = {
                    s: p["quantity"] * market["prices"][s]
                    for s, p in state["positions"].items()
                }
                result["valuation"] = {
                    "status": "observed",
                    "equity": state["cash"] + sum(values.values()),
                    "position_values": values,
                    "unrealized_pnl": sum(
                        p["quantity"] * (market["prices"][s] - p["average_cost"])
                        for s, p in state["positions"].items()
                    ),
                    "realized_pnl": state["realized_pnl"],
                    "as_of": market["as_of"],
                }
                latest = store.allocation_history(limit=1)
                if latest and latest[0]["portfolio"].get("hedge_beta_reduction", 0) > 0:
                    observed_beta = (
                        sum(
                            p["quantity"] * market["prices"][s] * market["beta"][s]
                            for s, p in state["positions"].items()
                        )
                        / result["valuation"]["equity"]
                    )
                    plan = latest[0]["portfolio"]
                    result["hedge_monitor"] = {
                        "planned_beta_reduction": plan["hedge_beta_reduction"],
                        "planned_beta": plan["market_beta"],
                        "observed_beta": observed_beta,
                        "beta_drift": observed_beta - plan["market_beta"],
                        "as_of": market["as_of"],
                    }
            except (httpx.HTTPError, InsufficientData, ValueError, KeyError) as exc:
                result["valuation"] = {"status": "unavailable", "reason": str(exc)}
        else:
            result["valuation"] = {
                "status": "observed",
                "equity": state["cash"],
                "position_values": {},
                "unrealized_pnl": 0.0,
                "realized_pnl": state["realized_pnl"],
            }
        return result

    @app.post("/v1/rebalances", dependencies=[Depends(auth)])
    async def rebalance(request: RebalanceRequest):
        def no_trade(result):
            PROPOSALS.labels("no_trade").inc()
            try:
                return store.save_no_trade(request, result)
            except Conflict as exc:
                raise HTTPException(409, str(exc)) from exc

        now = datetime.now(timezone.utc)
        if request.as_of > now + timedelta(
            minutes=5
        ) or now - request.as_of > timedelta(hours=1):
            raise HTTPException(422, "rebalance timestamp must be current")
        if risk is None:
            raise HTTPException(503, "Risk Management is not configured")
        existing = store.get_request(request.request_id)
        if existing:
            if existing["payload"]["request"] != request.model_dump(mode="json"):
                raise HTTPException(409, "request_id reused with changed request")
            return existing
        if request.reason == "scheduled":
            latest = store.latest_allocation_at()
            if latest and request.as_of - datetime.fromisoformat(latest) < timedelta(
                hours=settings.rebalance_interval_hours
            ):
                return no_trade(
                    {"status": "no_trade", "reason": "scheduled interval not due"}
                )
        state = store.account()
        if state is None or datetime.fromisoformat(state["as_of"]) > request.as_of:
            raise HTTPException(409, "current account state required")
        if request.as_of - datetime.fromisoformat(state["as_of"]) > timedelta(
            days=settings.max_data_age_days
        ):
            raise HTTPException(409, "stale account snapshot")
        account = AccountSnapshot(
            report_id=state["report_id"],
            as_of=datetime.fromisoformat(state["as_of"]),
            cash=state["cash"],
            realized_pnl_total=state["realized_pnl"],
            positions=list(state["positions"].values()),
            **state["permissions"],
        )
        try:
            raw = sources.opportunities()
            batch = OpportunityBatch.model_validate(raw)
            symbols = sorted(
                {o.symbol for o in batch.opportunities} | set(state["positions"])
            )
            if not symbols:
                return no_trade(
                    {"status": "no_trade", "reason": "no opportunities or positions"}
                )
            try:
                market = sources.market(symbols, request.as_of)
            except InsufficientData as exc:
                # A symbol with an unadjusted split in the return window
                # would corrupt the covariance estimate for everyone --
                # drop just that symbol's opportunities and retry once,
                # rather than aborting the whole rebalance over one bad
                # symbol (observed live, 2026-12-15: NOW's split blocked
                # every opportunity, not only NOW's).
                bad = exc.symbols or set()
                if not bad or settings.hedge_symbol in bad:
                    raise
                batch.opportunities = [
                    o for o in batch.opportunities if o.symbol not in bad
                ]
                symbols = sorted(set(symbols) - bad)
                if not symbols:
                    return no_trade(
                        {"status": "no_trade", "reason": "no opportunities or positions"}
                    )
                market = sources.market(symbols, request.as_of)
            meta = store.metadata_as_of(
                symbols + [settings.hedge_symbol], request.as_of
            )
            with LATENCY.time():
                plan = optimise(
                    account,
                    batch,
                    market,
                    meta,
                    request,
                    settings,
                    store.reserved_cash(),
                )
        except (
            httpx.HTTPError,
            ValidationError,
            InsufficientData,
            ValueError,
            KeyError,
        ) as exc:
            PROPOSALS.labels("invalid").inc()
            raise HTTPException(422, str(exc)) from exc
        if plan["status"] != "proposed":
            return no_trade(plan)
        if (
            request.reason == "threshold"
            and max(
                (
                    abs(
                        t["weight"]
                        - next(
                            (
                                p["quantity"]
                                * market["prices"][t["symbol"]]
                                / plan["equity"]
                                for p in account.positions
                                if p.symbol == t["symbol"]
                            ),
                            0.0,
                        )
                    )
                    for t in plan["targets"]
                ),
                default=0.0,
            )
            < settings.rebalance_threshold
        ):
            return no_trade(
                {"status": "no_trade", "reason": "allocation drift below threshold"}
            )
        decision_input = {
            "request": request.model_dump(mode="json"),
            "account_report_id": state["report_id"],
            "account_version": state["version"],
            "plan": plan,
        }
        proposal_id = sha256(
            json.dumps(decision_input, sort_keys=True).encode()
        ).hexdigest()
        orders = []
        for trade in plan["trades"]:
            item = dict(trade)
            item["idempotency_id"] = sha256(
                (
                    proposal_id
                    + trade["symbol"]
                    + trade["side"]
                    + str(trade["quantity"])
                ).encode()
            ).hexdigest()
            orders.append(item)
        traded_symbols = {t["symbol"] for t in orders if t["signal_ids"]}
        expiries = [
            o.expires_at for o in batch.opportunities if o.symbol in traded_symbols
        ]
        expiry = (
            min(expiries)
            if expiries
            else request.as_of + timedelta(hours=settings.rebalance_interval_hours)
        )
        payload = {
            "contract_version": "1",
            "proposal_id": proposal_id,
            "created_at": request.as_of.isoformat(),
            "expires_at": expiry.isoformat(),
            "request": request.model_dump(mode="json"),
            "account_report_id": state["report_id"],
            "account_version": state["version"],
            "orders": orders,
            "portfolio": plan,
            "risk_required": True,
            "execution_authorized": False,
        }
        reserve = sum(
            t["quantity"] * t["reference_price"] + t["estimated_cost"]
            for t in orders
            if t["side"] == "buy"
        )
        try:
            proposal = store.save_proposal(
                proposal_id, request.request_id, request.as_of, payload, reserve
            )
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        status = deliver(proposal)
        PROPOSALS.labels(status).inc()
        return store.get_request(request.request_id)

    @app.get("/v1/proposals/{proposal_id}", dependencies=[Depends(auth)])
    async def proposal(proposal_id: str):
        row = store.db.execute(
            "SELECT request_id FROM proposals WHERE proposal_id=?", (proposal_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "unknown proposal")
        return store.get_request(row["request_id"])

    @app.post("/v1/executions", dependencies=[Depends(auth)])
    async def execution(fill: ExecutionFill):
        if fill.executed_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise HTTPException(422, "future execution report")
        try:
            return store.apply_fill(fill)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/v1/allocations/history", dependencies=[Depends(auth)])
    async def history():
        return {"contract_version": "1", "allocations": store.allocation_history()}

    return app


app = create_app()
