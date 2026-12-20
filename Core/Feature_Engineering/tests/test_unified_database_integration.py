"""Real DuckDB read semantics through the service's HTTP client contract."""
from datetime import datetime, timedelta, timezone
import json

import httpx

from market_data_db.schema import Dataset
from market_data_db.unified import UnifiedDBConfig, UnifiedMarketDataDB
from feature_engineering import FeatureEngine, FeatureRequest, MarketDataClient


def test_real_unified_db_snapshot_and_feature_client(tmp_path):
    with UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "market.duckdb")) as db:
        first = datetime(2025, 1, 1, tzinfo=timezone.utc)
        for symbol, multiplier in (("ABC", 1.0), ("SPY", 0.8)):
            bars = []
            for i in range(135):
                price = 100 + multiplier * i + (i % 7) * 0.1
                bars.append({"symbol": symbol, "asset_class": "equity", "timeframe": "1Day",
                             "timestamp": (first + timedelta(days=i)).isoformat(),
                             "open": price, "high": price * 1.01, "low": price * .99,
                             "close": price, "volume": 100000.0, "trade_count": 10, "vwap": price})
            db.write(Dataset.BARS, bars, provider="test", source="backfill")
        db.write(Dataset.REFERENCE, [{"symbol": "ABC", "asset_class": "equity",
                                      "timestamp": first.isoformat(), "active": True,
                                      "exchange": "X", "name": "ABC", "currency": "USD",
                                      "backfill_group": "standard", "preferred_provider": None,
                                      "coverage_start": None, "sector": None}],
                 provider="test", source="backfill")
        snapshot = datetime.now(timezone.utc)

        def handler(request):
            assert request.headers["X-API-Key"] == "db-test-key"
            body = json.loads(request.content)
            dataset = request.url.path.split("/")[3]
            frame = db.read(dataset, symbols=body["symbols"],
                            start=datetime.fromisoformat(body["start"]) if body["start"] else None,
                            end=datetime.fromisoformat(body["end"]),
                            as_of=datetime.fromisoformat(body["as_of"]),
                            dedup=body["dedup"], limit=body["limit"])
            return httpx.Response(200, json={"rows": json.loads(frame.to_json(orient="records", date_format="iso"))})

        source = MarketDataClient("http://unified-db", "db-test-key")
        source.client.close()
        source.client = httpx.Client(base_url="http://unified-db", transport=httpx.MockTransport(handler),
                                     headers={"X-API-Key": "db-test-key"})
        as_of = first + timedelta(days=135)
        row = FeatureEngine(source).compute(FeatureRequest(("ABC",), as_of, snapshot,
            ("return_1d", "beta_126", "realized_vol_20")))["rows"][0]
        assert row["values"]["return_1d"] is not None
        assert row["values"]["beta_126"] is not None
        assert row["values"]["realized_vol_20"] is not None
        assert row["stale"] is False
        source.close()
