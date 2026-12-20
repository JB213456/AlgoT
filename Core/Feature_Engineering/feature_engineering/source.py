"""Only market-data-db is accessed; no provider credentials or SDKs."""
from __future__ import annotations

from datetime import datetime
from typing import Protocol
import httpx
import pandas as pd


class Reader(Protocol):
    def read(self, dataset: str, *, symbols: list[str], start: datetime | None,
             end: datetime, as_of: datetime) -> pd.DataFrame: ...


class MarketDataClient:
    # 30.0 wasn't enough margin under real market-data-db lock contention
    # (observed live, 2026-12-11): a slow write holding its single-writer
    # lock can make a read wait past 30s even though the server is healthy,
    # not hung -- same cause and same fix as the Reconciler's own client
    # timeout (Core/Reconciler/reconciler/market.py).
    def __init__(self, url: str, api_key: str, timeout: float = 45.0, max_rows: int = 250000):
        if not url.startswith(("http://", "https://")):
            raise ValueError("market_data_url must be HTTP(S)")
        self.client = httpx.Client(base_url=url.rstrip("/"), timeout=timeout,
                                   headers={"X-API-Key": api_key})
        self.max_rows = max_rows

    def read(self, dataset: str, *, symbols: list[str], start: datetime | None,
             end: datetime, as_of: datetime) -> pd.DataFrame:
        if dataset not in {"bars", "reference", "quotes", "options_quotes", "options_greeks",
                           "financial_statements", "fundamentals", "earnings", "corporate_actions"}:
            raise ValueError("unsupported dataset")
        body = {"symbols": symbols, "start": start.isoformat() if start else None,
                "end": end.isoformat(), "as_of": as_of.isoformat(), "dedup": "canonical",
                "limit": self.max_rows + 1,
                # The raw provider payload is never read here (nothing
                # below touches `.raw`); it's also the single biggest
                # column on a heavy row (quotes/trades/bars), so dropping
                # it server-side cuts the size of every big read.
                "exclude_raw": True}
        if dataset == "bars":
            # engine.py only ever uses the "1Day" rows (filters them out
            # client-side after the fact) -- without this, a wide lookback
            # window also pulls back every 1Min bar live ingestion writes
            # continuously, which OOMKilled this pod in production
            # (observed live, 2026-12-11) long before the max_rows check
            # below ever got a chance to reject the response.
            body["timeframes"] = ["1Day"]
        response = self.client.post(f"/v1/datasets/{dataset}/point-in-time", json=body)
        response.raise_for_status()
        rows = response.json()["rows"]
        if len(rows) > self.max_rows:
            raise ValueError("market data response exceeds row limit")
        frame = pd.DataFrame.from_records(rows)
        for col in ("timestamp", "ingested_at"):
            if col in frame:
                frame[col] = pd.to_datetime(frame[col], utc=True)
        return frame

    def close(self) -> None:
        self.client.close()
