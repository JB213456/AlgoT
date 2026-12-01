from datetime import datetime, timezone
import numpy as np
import pandas as pd
import pytest


@pytest.fixture
def market_rows():
    dates = pd.date_range("2025-01-01", periods=380, freq="D", tz="UTC")
    rng = np.random.default_rng(7)
    market = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(dates))))
    stock = 50 * np.exp(np.cumsum(rng.normal(0.0006, 0.013, len(dates))))
    rows = []
    for symbol, prices in (("SPY", market), ("ABC", stock)):
        for date, price in zip(dates, prices):
            rows.append({"symbol": symbol, "timestamp": date, "timeframe": "1Day",
                         "open": price, "high": price * 1.01, "low": price * .99,
                         "close": price, "volume": 1000000.0, "trade_count": 5000,
                         "ingested_at": datetime(2026, 1, 1, tzinfo=timezone.utc)})
    return pd.DataFrame(rows)


class FakeReader:
    def __init__(self, tables):
        self.tables = tables
        self.calls = []

    def read(self, dataset, *, symbols, start, end, as_of):
        self.calls.append((dataset, start, end, as_of))
        df = self.tables.get(dataset, pd.DataFrame()).copy()
        if df.empty:
            return df
        df = df[df["symbol"].isin(symbols)]
        df = df[(df["timestamp"] < end) & (df["ingested_at"] <= as_of)]
        if start is not None:
            df = df[df["timestamp"] >= start]
        return df.reset_index(drop=True)


@pytest.fixture
def reader(market_rows):
    ref = pd.DataFrame([{"symbol": "ABC", "timestamp": pd.Timestamp("2024-01-01", tz="UTC"), "active": True,
                         "ingested_at": pd.Timestamp("2026-01-01", tz="UTC")}])
    return FakeReader({"bars": market_rows, "reference": ref})
