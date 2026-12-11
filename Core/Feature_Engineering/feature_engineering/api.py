"""Internal HTTP API. Feature API key is independent of database key."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST

from .cache import FeatureCache
from .config import Settings
from .engine import BAR_FEATURES, DEPENDENCIES, VERSION, FeatureEngine, FeatureRequest
from .source import MarketDataClient

logger = logging.getLogger("feature_engineering")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('{"time":"%(asctime)s","level":"%(levelname)s","message":%(message_json)s}'))
    logger.addHandler(handler)
logger.propagate = False
REQUESTS = Counter("feature_requests_total", "Feature API requests", ["outcome"])
LATENCY = Histogram("feature_compute_seconds", "Feature computation duration")


class JSONLogAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        kwargs.setdefault("extra", {})["message_json"] = json.dumps(str(msg))
        return msg, kwargs


log = JSONLogAdapter(logger, {})


class ComputeBody(BaseModel):
    symbols: list[str] = Field(min_length=1)
    as_of: datetime
    ingestion_snapshot: datetime
    features: list[str] | None = None
    market_symbol: str = "SPY"
    lookback_days: int = 900


class HistoryBody(ComputeBody):
    dates: list[datetime] = Field(min_length=1, max_length=31)


class SurfaceBody(BaseModel):
    symbol: str
    as_of: datetime
    ingestion_snapshot: datetime


def create_app(settings: Settings | None = None, reader=None) -> FastAPI:
    settings = settings or Settings.from_env()
    owned_reader = reader is None
    source = reader or MarketDataClient(settings.market_data_url, settings.market_data_api_key,
                                        max_rows=settings.max_rows)
    cache = FeatureCache(settings.cache_path)
    engine = FeatureEngine(source, cache, max_symbols=settings.max_symbols,
                           max_lookback_days=settings.max_lookback_days,
                           max_rows=settings.max_rows, freshness_days=settings.freshness_days)

    @asynccontextmanager
    async def lifespan(_):
        if not settings.feature_api_key or (owned_reader and not settings.market_data_api_key):
            raise RuntimeError("FEATURE_API_KEY and MARKET_DATA_DB_API_KEY are required")
        yield
        cache.close()
        if owned_reader:
            source.close()

    app = FastAPI(title="AlgoT Feature Engineering", version=VERSION, lifespan=lifespan)

    def authenticate(x_api_key: str | None = Header(default=None)):
        import hmac
        if not settings.feature_api_key or not x_api_key or not hmac.compare_digest(x_api_key, settings.feature_api_key):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        try:
            response = source.client.get("/health") if owned_reader else None
            if response is not None:
                response.raise_for_status()
            return {"status": "ok"}
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/catalogue", dependencies=[Depends(authenticate)])
    def catalogue():
        return {"definition_version": VERSION, "features": sorted(BAR_FEATURES),
                "dependencies": DEPENDENCIES,
                "daily_bar_availability": "following UTC midnight",
                "missing_policy": "null with reason; never imputed"}

    @app.post("/v1/features/compute", dependencies=[Depends(authenticate)])
    def compute(body: ComputeBody):
        start = time.perf_counter()
        try:
            request = FeatureRequest(tuple(body.symbols), body.as_of, body.ingestion_snapshot,
                                     tuple(body.features) if body.features is not None else tuple(sorted(BAR_FEATURES)),
                                     body.market_symbol, body.lookback_days)
            result = engine.compute(request)
            REQUESTS.labels("ok").inc()
            log.info("feature compute completed")
            return result
        except ValueError as exc:
            REQUESTS.labels("invalid").inc()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception:
            REQUESTS.labels("error").inc()
            log.exception("feature compute failed")
            raise
        finally:
            LATENCY.observe(time.perf_counter() - start)

    @app.post("/v1/features/history", dependencies=[Depends(authenticate)])
    def history(body: HistoryBody):
        try:
            request = FeatureRequest(tuple(body.symbols), body.as_of, body.ingestion_snapshot,
                                     tuple(body.features) if body.features is not None else tuple(sorted(BAR_FEATURES)),
                                     body.market_symbol, body.lookback_days)
            return {"snapshots": engine.history(request, body.dates)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/v1/options/observed-surface", dependencies=[Depends(authenticate)])
    def observed_surface(body: SurfaceBody):
        try:
            return engine.observed_iv_surface(body.symbol, body.as_of, body.ingestion_snapshot)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return app


app = create_app()
