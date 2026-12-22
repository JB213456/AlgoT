"""Read-only point-in-time market data for Risk Management's Snapshot.

Reuses the same beta source Portfolio Manager's own Sources.market() calls
(Feature Engineering's beta_126/adv_20), rather than recomputing beta here.
Returns are raw/unadjusted (shortcut: a split in the lookback window will
show as a large fake return; the universe is small and splits are rare, and
an unadjusted spike only makes Risk Management's checks MORE conservative,
never less -- upgrade by reusing Portfolio Manager's dividend/split-aware
adjustment in source.py if this needs to be exact).
"""

from datetime import datetime, timedelta, timezone
import math
import httpx


class InsufficientData(Exception):
    pass


class MarketData:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def _post(self, base, path, key, body):
        r = self.client.post(base.rstrip("/") + path, json=body, headers={"X-API-Key": key})
        r.raise_for_status()
        return r.json()

    def reference(self, symbols):
        body = {"symbols": sorted(set(symbols)), "dedup": "canonical", "limit": len(symbols) * 4 + 10}
        rows = self._post(self.settings.market_data_url, "/v1/datasets/reference/read", self.settings.market_data_api_key, body)["rows"]
        by_symbol = {row["symbol"]: (row.get("asset_class") or "unknown") for row in rows}
        return {symbol: by_symbol.get(symbol, "unknown") for symbol in symbols}

    def returns_and_prices(self, symbols, as_of):
        cutoff = as_of.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start = cutoff - timedelta(days=self.settings.min_history * 3)
        body = {
            "symbols": sorted(set(symbols)), "start": start.isoformat(), "end": cutoff.isoformat(),
            "as_of": as_of.isoformat(), "dedup": "canonical", "timeframes": ["1Day"],
        }
        bars = self._post(self.settings.market_data_url, "/v1/datasets/bars/point-in-time", self.settings.market_data_api_key, body)["rows"]
        by_symbol = {}
        for row in bars:
            if row.get("timeframe") != "1Day":
                continue
            ts = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            if ts.tzinfo is None or ts >= cutoff or ts > as_of:
                continue
            close = float(row["close"])
            if not math.isfinite(close) or close <= 0:
                continue
            by_symbol.setdefault(row["symbol"], {})[ts.date().isoformat()] = close
        result = {}
        for symbol in symbols:
            days = by_symbol.get(symbol, {})
            if len(days) < self.settings.min_history + 1:
                raise InsufficientData(f"insufficient bars: {symbol}")
            latest_day = max(days)
            if (cutoff.date() - datetime.fromisoformat(latest_day).date()).days > self.settings.max_data_age_days:
                raise InsufficientData(f"stale bar: {symbol}")
            ordered = sorted(days)[-(self.settings.min_history + 1):]
            closes = [days[d] for d in ordered]
            rets = [(closes[i] / closes[i - 1]) - 1 for i in range(1, len(closes))]
            if not all(math.isfinite(r) for r in rets):
                raise InsufficientData(f"non-finite return: {symbol}")
            result[symbol] = {"price": closes[-1], "returns": rets}
        return result

    def beta_and_volume(self, symbols, as_of):
        universe = sorted(set(symbols) | {self.settings.hedge_symbol})
        body = {
            "symbols": universe, "as_of": as_of.isoformat(), "ingestion_snapshot": as_of.isoformat(),
            "features": ["beta_126", "adv_20"], "lookback_days": 600, "market_symbol": self.settings.hedge_symbol,
        }
        resp = self._post(self.settings.feature_url, "/v1/features/compute", self.settings.feature_api_key, body)
        rows = {r["symbol"]: r for r in resp.get("rows", [])}
        result = {}
        for symbol in symbols:
            row = rows.get(symbol)
            if not row or row.get("stale") or row["values"].get("beta_126") is None or row["values"].get("adv_20") is None:
                raise InsufficientData(f"missing point-in-time features: {symbol}")
            result[symbol] = {"beta": float(row["values"]["beta_126"]), "volume": float(row["values"]["adv_20"])}
        return result

    def spread_fraction(self, symbol, as_of):
        try:
            body = {
                "symbols": [symbol], "start": (as_of - timedelta(days=5)).isoformat(), "end": as_of.isoformat(),
                "as_of": as_of.isoformat(), "dedup": "canonical", "limit": 1000,
            }
            rows = self._post(self.settings.market_data_url, "/v1/datasets/quotes/point-in-time", self.settings.market_data_api_key, body)["rows"]
            valid = [q for q in rows if q.get("bid_price") and q.get("ask_price")]
            if not valid:
                return None
            q = max(valid, key=lambda v: v["timestamp"])
            bid, ask = float(q["bid_price"]), float(q["ask_price"])
            if 0 < bid <= ask:
                return (ask - bid) / ((ask + bid) / 2)
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        return None

    def close(self):
        if self.owned:
            self.client.close()
