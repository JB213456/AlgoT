"""Exercise the tracked ingestion wire format against an isolated database."""
from datetime import datetime, timezone
from types import SimpleNamespace

from market_data_db import UnifiedDBConfig, UnifiedMarketDataDB
from market_data_db.schema import Dataset
from ingestion_runtime.live_db_client import _trade_to_record


def test_live_trade_contract_and_idempotent_read(tmp_path):
    payload = SimpleNamespace(
        symbol="AAPL", timestamp=datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc),
        price=190.5, size=100, exchange="V", trade_id=12345,
        conditions=("@",), tape="C",
    )
    record = _trade_to_record(payload)
    db = UnifiedMarketDataDB(UnifiedDBConfig(path=tmp_path / "market_data.duckdb"))
    try:
        db.write(Dataset.TRADES, [record], provider="alpaca", source="live")
        db.write(Dataset.TRADES, [record], provider="alpaca", source="live")
        rows = db.read(Dataset.TRADES, symbols=["AAPL"], dedup="exact")
        assert len(rows) == 1
        assert rows.iloc[0]["price"] == 190.5
    finally:
        db.close()
