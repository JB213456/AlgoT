"""Internal API with explicit v1 write and read boundaries."""
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
import hmac
import json
import logging
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from pydantic import BaseModel
from .config import Settings
from .contracts import SignalV1, LegacySignal, OutcomeV1, MarketContextV1, STRATEGIES
from .engine import Engine
from .store import Store
from .worker import Worker

class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({'time': datetime.now(timezone.utc).isoformat(), 'level': record.levelname,
                           'message': record.getMessage()})

logger = logging.getLogger('signal_aggregator')
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)

INGEST = Counter('aggregator_signals_total', 'Signal ingestion results', ['result'])
RANK = Histogram('aggregator_rank_seconds', 'Ranking latency')

class Availability(BaseModel):
    available: bool

def create_app(settings=None):
    settings = settings or Settings.from_env()
    store = Store(settings.db_path)
    engine = Engine(store, settings)
    worker = Worker(settings)
    @asynccontextmanager
    async def lifespan(_):
        if not settings.api_key:
            raise RuntimeError('AGGREGATOR_API_KEY required')
        if settings.market_data_url and not settings.market_data_api_key:
            raise RuntimeError('MARKET_DATA_DB_API_KEY required when market reader is configured')
        if settings.portfolio_manager_url and not settings.portfolio_manager_api_key:
            raise RuntimeError('PORTFOLIO_MANAGER_API_KEY required when portfolio manager trigger is configured')
        worker.start()
        yield
        worker.close()
        store.close()
    app = FastAPI(title='AlgoT Signal Aggregator', version='1.0.0', lifespan=lifespan)
    app.state.store = store
    async def auth(x_api_key: str | None = Header(None)):
        if not settings.api_key or not x_api_key or not hmac.compare_digest(x_api_key, settings.api_key):
            raise HTTPException(401, 'unauthorized')
    def ingest(signal):
        now = datetime.now(timezone.utc)
        if signal.emitted_at > now + timedelta(minutes=5) or now-signal.emitted_at > timedelta(hours=settings.max_signal_age_hours) or signal.expires_at <= now:
            INGEST.labels('stale').inc()
            raise HTTPException(422, 'stale or expired signal')
        if settings.allowed_symbols and signal.symbol not in settings.allowed_symbols:
            INGEST.labels('invalid_symbol').inc()
            raise HTTPException(422, 'symbol outside configured universe')
        if not store.available(signal.strategy):
            INGEST.labels('unavailable').inc()
            raise HTTPException(409, 'strategy unavailable')
        try:
            inserted = store.add(signal)
        except ValueError as exc:
            INGEST.labels('conflict').inc()
            raise HTTPException(409, str(exc)) from exc
        if inserted:
            store.mark_signal_arrived(now)
        INGEST.labels('created' if inserted else 'duplicate').inc()
        logger.info('signal %s %s', signal.signal_id, 'created' if inserted else 'duplicate')
        return {'signal_id': signal.signal_id, 'status': 'created' if inserted else 'duplicate'}
    @app.get('/health/live')
    async def live(): return {'status':'ok'}
    @app.get('/health/ready')
    async def ready():
        try:
            store.db.execute('SELECT 1').fetchone()
            if worker.thread and not worker.thread.is_alive():
                raise RuntimeError('worker stopped')
        except Exception as exc:
            raise HTTPException(503, 'state unavailable') from exc
        return {'status':'ok'}
    @app.get('/metrics')
    async def metrics(): return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
    @app.post('/v1/signals', dependencies=[Depends(auth)])
    async def post_signal(signal: SignalV1): return ingest(signal)
    @app.post('/v1/signals/legacy', dependencies=[Depends(auth)])
    async def post_legacy(signal: LegacySignal): return ingest(signal.to_v1())
    @app.post('/v1/market-context', dependencies=[Depends(auth)])
    async def market_context(context: MarketContextV1):
        if context.observed_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise HTTPException(422, 'future market context')
        store.set_market_context(context)
        return {'symbol':context.symbol, 'status':'stored'}
    @app.post('/v1/outcomes', dependencies=[Depends(auth)])
    async def post_outcome(outcome: OutcomeV1):
        if outcome.observed_at > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise HTTPException(422, 'future outcome')
        try:
            inserted = store.add_outcome(outcome)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {'signal_id': outcome.signal_id, 'status':'created' if inserted else 'duplicate'}
    @app.put('/v1/strategies/{strategy}/availability', dependencies=[Depends(auth)])
    async def availability(strategy: str, body: Availability):
        if strategy not in STRATEGIES:
            raise HTTPException(404, 'unknown strategy')
        store.set_available(strategy, body.available)
        return {'strategy':strategy, 'available':body.available}
    @app.get('/v1/opportunities', dependencies=[Depends(auth)])
    async def opportunities():
        with RANK.time():
            return engine.evaluate()
    @app.get('/v1/evaluation', dependencies=[Depends(auth)])
    async def evaluation(): return engine.evaluation()
    return app

app = create_app()
