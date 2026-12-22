"""Reconciler: the one role nothing else in this codebase plays. Every
poll cycle it pulls real broker truth from Alpaca, pushes it into Portfolio
Manager (POST /v1/account/reconcile) so its book matches the broker, builds
a risk Snapshot from live market data, and pushes both the Snapshot and
heartbeats into Risk Management (PUT /v1/state, POST /v1/heartbeat) --
without this, Risk Management can never leave STATE_UNAVAILABLE and can
never approve a real proposal."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import threading
import uuid

from fastapi import FastAPI
from prometheus_client import Counter, CONTENT_TYPE_LATEST, generate_latest
from fastapi import Response
import httpx

from .aggregator_client import AggregatorClient
from .alpaca import Alpaca
from .config import Settings
from .market import InsufficientData, MarketData
from .portfolio_client import PortfolioClient
from .risk_client import RiskClient
from .service import State, attach_strategy_tags, build_account_snapshot, build_instrument, build_risk_snapshot

log = logging.getLogger("reconciler")
log.setLevel(logging.INFO)
if not log.handlers:
    log.addHandler(logging.StreamHandler())

CYCLES = Counter("reconciler_cycles_total", "Reconciler cycle results", ["status"])


def run_cycle(alpaca, market, portfolio, risk, state, aggregator=None):
    as_of = datetime.now(timezone.utc)
    report_id = str(uuid.uuid4())
    account = alpaca.account()
    positions = alpaca.positions()
    open_orders = alpaca.open_orders()
    _, strategy_by_symbol = portfolio.current_state()
    tagged = attach_strategy_tags(positions, strategy_by_symbol)

    portfolio.reconcile(build_account_snapshot(account, tagged, report_id, as_of))
    version, strategy_by_symbol = portfolio.current_state()

    opportunity_symbols = set()
    if aggregator is not None:
        try:
            opportunity_symbols = set(aggregator.opportunity_symbols())
        except httpx.HTTPError as exc:
            # A brand-new position still can't be approved this cycle, but
            # a currently-held one can still be reconciled/traded -- don't
            # fail the whole cycle over this optional, additive lookup.
            log.warning("could not fetch opportunity symbols: %s", exc)
    held_symbols = sorted({p["symbol"] for p in tagged})
    symbols = sorted(set(held_symbols) | opportunity_symbols)

    try:
        nbbo = alpaca.nbbo_spreads(symbols)
    except httpx.HTTPError as exc:
        log.warning("delayed SIP quotes unavailable, using the IEX quotes table for spreads: %s", exc)
        nbbo = {}

    def _build(symbols):
        instruments = []
        if symbols:
            reference = market.reference(symbols)
            returns_prices = market.returns_and_prices(symbols, as_of)
            beta_volume = market.beta_and_volume(symbols, as_of)
            for symbol in symbols:
                instruments.append(build_instrument(
                    symbol=symbol,
                    price=returns_prices[symbol]["price"],
                    as_of=as_of,
                    asset_class=reference[symbol],
                    sector=symbol,  # shortcut: no sector data source exists; see README.
                    volume=beta_volume[symbol]["volume"],
                    spread_fraction=nbbo[symbol] if symbol in nbbo else market.spread_fraction(symbol, as_of),
                    beta=beta_volume[symbol]["beta"],
                    returns=returns_prices[symbol]["returns"],
                ))
        return instruments

    try:
        instruments = _build(symbols)
    except (InsufficientData, httpx.HTTPError) as exc:
        # An opportunity symbol with missing/incomplete market data (e.g.
        # no cached beta/volume feature yet) must not take down a cycle
        # that would otherwise succeed for symbols already held, nor
        # silently drop every OTHER opportunity symbol's instrument data
        # along with the one bad symbol's (observed live, 2026-12-15:
        # batched beta/volume calls raise for the whole batch over a
        # single missing symbol) -- retry each opportunity symbol
        # individually, alongside held positions, keeping only the ones
        # that build cleanly.
        if symbols == held_symbols:
            raise
        log.warning("could not build instruments for the full opportunity batch, retrying symbols individually: %s", exc)
        instruments = _build(held_symbols)
        covered = set(held_symbols)
        for symbol in sorted(opportunity_symbols):
            try:
                instruments.extend(
                    i for i in _build(held_symbols + [symbol]) if i["symbol"] not in covered
                )
                covered.add(symbol)
            except (InsufficientData, httpx.HTTPError) as symbol_exc:
                log.warning("skipping opportunity symbol %s: %s", symbol, symbol_exc)

    risk.put_state(build_risk_snapshot(account, tagged, open_orders, instruments, state, report_id, as_of, version))
    risk.heartbeat("broker-reconciler")
    risk.heartbeat("market-data-db")


def create_app(settings=None, alpaca=None, market=None, portfolio=None, risk=None, aggregator=None):
    settings = settings or Settings.from_env()
    settings.validate()
    alpaca = alpaca or Alpaca(settings)
    market = market or MarketData(settings)
    portfolio = portfolio or PortfolioClient(settings)
    risk = risk or RiskClient(settings)
    if aggregator is None and settings.aggregator_url:
        aggregator = AggregatorClient(settings)
    state = State()
    stop = threading.Event()
    last_success: dict[str, datetime | None] = {"at": None}
    worker = None

    def background():
        while not stop.is_set():
            try:
                run_cycle(alpaca, market, portfolio, risk, state, aggregator)
                last_success["at"] = datetime.now(timezone.utc)
                CYCLES.labels("success").inc()
            except (httpx.HTTPError, InsufficientData, KeyError, ValueError) as exc:
                log.warning("reconciler cycle failed: %s", exc)
                CYCLES.labels("failure").inc()
            except Exception:
                log.exception("reconciler cycle failed unexpectedly")
                CYCLES.labels("failure").inc()
            stop.wait(settings.poll_seconds)

    @asynccontextmanager
    async def lifespan(_):
        nonlocal worker
        worker = threading.Thread(target=background, name="reconciler-loop", daemon=True)
        worker.start()
        yield
        stop.set()
        worker.join(timeout=20)
        alpaca.close()
        market.close()
        portfolio.close()
        risk.close()
        if aggregator is not None:
            aggregator.close()

    app = FastAPI(title="AlgoT Reconciler", version="1.0.0", lifespan=lifespan)

    @app.get("/health/live")
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready():
        at = last_success["at"]
        if at is None or (datetime.now(timezone.utc) - at).total_seconds() > settings.poll_seconds * 3:
            return Response(status_code=503)
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
