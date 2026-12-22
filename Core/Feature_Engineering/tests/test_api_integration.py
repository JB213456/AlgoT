from datetime import datetime, timezone
import httpx
import json

from feature_engineering.api import create_app
from feature_engineering.config import Settings
from feature_engineering.source import MarketDataClient
from feature_engineering.engine import FeatureEngine, FeatureRequest


def test_database_http_contract_and_internal_api(reader, tmp_path):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        assert request.headers["X-API-Key"] == "database-secret"
        body = json.loads(request.content)
        dataset = request.url.path.split("/")[3]
        rows = reader.read(dataset, symbols=body["symbols"],
                           start=datetime.fromisoformat(body["start"]) if body["start"] else None,
                           end=datetime.fromisoformat(body["end"]),
                           as_of=datetime.fromisoformat(body["as_of"]))
        return httpx.Response(200, json={"rows": json.loads(rows.to_json(orient="records", date_format="iso"))})

    source = MarketDataClient("http://market-data-db", "database-secret")
    source.client.close()
    source.client = httpx.Client(base_url="http://market-data-db", transport=httpx.MockTransport(handler),
                                 headers={"X-API-Key": "database-secret"})
    app = create_app(Settings(feature_api_key="feature-secret", cache_path=str(tmp_path / "cache.db")), source)
    assert {"/v1/catalogue", "/v1/features/compute", "/v1/features/history",
            "/v1/options/observed-surface", "/metrics"}.issubset(
        {route.path for route in app.routes})
    request = FeatureRequest(("ABC",), datetime(2026, 1, 17, tzinfo=timezone.utc),
                             datetime(2026, 1, 20, tzinfo=timezone.utc), ("return_1d",))
    result = FeatureEngine(source).compute(request)
    assert result["rows"][0]["values"]["return_1d"] is not None
    assert set(paths) == {"/v1/datasets/bars/point-in-time", "/v1/datasets/reference/point-in-time",
                          "/v1/datasets/corporate_actions/point-in-time"}
