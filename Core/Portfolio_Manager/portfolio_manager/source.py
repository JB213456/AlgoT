"""Read-only point-in-time clients for aggregator, features, and market data."""

from datetime import datetime, timedelta, timezone
import math
import httpx
import numpy as np
from .optimizer import InsufficientData


class Sources:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=20)
        self.owned = client is None

    def _post(self, base, path, key, data):
        r = self.client.post(
            base.rstrip("/") + path, json=data, headers={"X-API-Key": key}
        )
        r.raise_for_status()
        return r.json()

    def _get(self, base, path, key):
        r = self.client.get(base.rstrip("/") + path, headers={"X-API-Key": key})
        r.raise_for_status()
        return r.json()

    def opportunities(self):
        return self._get(
            self.settings.aggregator_url,
            "/v1/opportunities",
            self.settings.aggregator_api_key,
        )

    def market(self, symbols: list[str], as_of: datetime):
        """Strictly use complete daily bars observed by the decision snapshot."""
        cutoff = as_of.astimezone(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        start = cutoff - timedelta(days=600)
        universe = sorted(set(symbols) | {self.settings.hedge_symbol})
        body = {
            "symbols": universe,
            "start": start.isoformat(),
            "end": cutoff.isoformat(),
            "as_of": as_of.isoformat(),
            "dedup": "canonical",
            "limit": 250001,
            # Never read below (only timestamp/close/symbol/timeframe
            # are used) and the biggest column on a heavy row -- dropping
            # it server-side cuts the size of this 600-day, 250k-row read.
            "exclude_raw": True,
        }
        bars = self._post(
            self.settings.market_data_url,
            "/v1/datasets/bars/point-in-time",
            self.settings.market_data_api_key,
            # Only "1Day" rows are ever used (filtered client-side below) --
            # without this, a 600-day window also pulls back every 1Min bar
            # live ingestion writes continuously, which is large enough to
            # OOM a pod long before the 250000-row check below even runs
            # (observed live in Feature Engineering's own equivalent query,
            # 2026-12-11; same bug, same fix).
            {**body, "timeframes": ["1Day"]},
        )["rows"]
        if len(bars) > 250000:
            raise InsufficientData("market row limit exceeded")
        actions = self._post(
            self.settings.market_data_url,
            "/v1/datasets/corporate_actions/point-in-time",
            self.settings.market_data_api_key,
            body,
        )["rows"]
        if len(actions) > 250000:
            raise InsufficientData("corporate action row limit exceeded")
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
        for symbol in symbols:
            if (
                symbol not in by_symbol
                or len(by_symbol[symbol]) < self.settings.min_history + 1
            ):
                raise InsufficientData(f"insufficient bars: {symbol}")
            latest = max(by_symbol[symbol])
            if (
                cutoff.date() - datetime.fromisoformat(latest).date()
            ).days > self.settings.max_data_age_days:
                raise InsufficientData(f"stale bar: {symbol}")
        common = sorted(set.intersection(*(set(by_symbol[s]) for s in symbols)))
        if len(common) < self.settings.min_history + 1:
            raise InsufficientData("insufficient aligned bars")
        common = common[-253:]
        dividends = {symbol: {} for symbol in universe}
        split_affected = set()
        for action in actions:
            symbol = action.get("symbol")
            if symbol not in universe:
                continue
            ts = datetime.fromisoformat(action["timestamp"].replace("Z", "+00:00"))
            if ts.tzinfo is None or ts >= cutoff or ts > as_of:
                continue
            day = ts.date().isoformat()
            if day not in common:
                continue
            if action.get("action_type") == "split":
                split_affected.add(symbol)
            elif action.get("action_type") == "dividend":
                try:
                    amount = float(action["amount"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise InsufficientData(f"invalid dividend: {symbol}") from exc
                if not math.isfinite(amount) or amount < 0:
                    raise InsufficientData(f"invalid dividend: {symbol}")
                dividends[symbol][day] = dividends[symbol].get(day, 0.0) + amount
        affected = split_affected.intersection(symbols)
        if affected:
            raise InsufficientData(
                f"unadjusted split in return window: {sorted(affected)}",
                symbols=affected,
            )
        prices = {s: by_symbol[s][common[-1]] for s in symbols}
        values = np.array(
            [[by_symbol[s][day] for s in symbols] for day in common], dtype=float
        )
        cash_flows = np.array(
            [[dividends[s].get(day, 0.0) for s in symbols] for day in common],
            dtype=float,
        )
        returns = (values[1:] + cash_flows[1:]) / values[:-1] - 1
        if not np.isfinite(returns).all() or np.max(np.abs(returns)) > 0.5:
            raise InsufficientData("extreme or invalid unadjusted return")
        feature_body = {
            "symbols": universe,
            "as_of": as_of.isoformat(),
            "ingestion_snapshot": as_of.isoformat(),
            "features": ["beta_126", "historical_vol_60", "adv_20"],
            "lookback_days": 600,
            "market_symbol": self.settings.hedge_symbol,
        }
        features = self._post(
            self.settings.feature_url,
            "/v1/features/compute",
            self.settings.feature_api_key,
            feature_body,
        )
        try:
            feature_as_of = datetime.fromisoformat(features["as_of"])
            ingestion_snapshot = datetime.fromisoformat(features["ingestion_snapshot"])
        except (KeyError, TypeError, ValueError) as exc:
            raise InsufficientData("feature response lacks dated provenance") from exc
        if (
            feature_as_of.tzinfo is None
            or ingestion_snapshot.tzinfo is None
            or feature_as_of > as_of
            or ingestion_snapshot > as_of
        ):
            raise InsufficientData("feature response is future-dated or undated")
        rows = {r["symbol"]: r for r in features["rows"]}
        beta, vol, adv = {}, {}, {}
        for symbol in symbols:
            row = rows.get(symbol)
            if (
                not row
                or row["stale"]
                or any(
                    row["values"].get(k) is None
                    for k in ("beta_126", "historical_vol_60", "adv_20")
                )
            ):
                raise InsufficientData(f"missing point-in-time features: {symbol}")
            beta[symbol] = float(row["values"]["beta_126"])
            vol[symbol] = float(row["values"]["historical_vol_60"])
            adv[symbol] = float(row["values"]["adv_20"])
        hedge_cost = None
        h = self.settings.hedge_symbol
        return_symbols = list(symbols)
        if (
            h not in symbols
            and h in by_symbol
            and h not in split_affected
            and all(day in by_symbol[h] for day in common)
        ):
            # Hedge only if all the same observed inputs exist. Quote crossing
            # cost is a floor; fees/borrow costs may make hedging unavailable.
            try:
                quote = self._post(
                    self.settings.market_data_url,
                    "/v1/datasets/quotes/point-in-time",
                    self.settings.market_data_api_key,
                    {
                        "symbols": [h],
                        "start": (cutoff - timedelta(days=5)).isoformat(),
                        "end": cutoff.isoformat(),
                        "as_of": as_of.isoformat(),
                        "dedup": "canonical",
                        "limit": 1000,
                    },
                )["rows"]
                valid = [q for q in quote if q.get("bid_price") and q.get("ask_price")]
                hedge_features = rows.get(h)
                if (
                    valid
                    and hedge_features
                    and not hedge_features["stale"]
                    and all(
                        hedge_features["values"].get(k) is not None
                        for k in ("beta_126", "historical_vol_60", "adv_20")
                    )
                ):
                    q = max(valid, key=lambda v: v["timestamp"])
                    bid, ask = float(q["bid_price"]), float(q["ask_price"])
                    if 0 < bid <= ask:
                        hedge_cost = (ask - bid) / ((ask + bid) / 2)
                        prices[h] = by_symbol[h][common[-1]]
                        beta[h] = float(hedge_features["values"]["beta_126"])
                        vol[h] = float(hedge_features["values"]["historical_vol_60"])
                        adv[h] = float(hedge_features["values"]["adv_20"])
                        hedge_prices = np.array(
                            [by_symbol[h][day] for day in common], dtype=float
                        )
                        hedge_dividends = np.array(
                            [dividends[h].get(day, 0.0) for day in common],
                            dtype=float,
                        )
                        hedge_returns = (
                            hedge_prices[1:] + hedge_dividends[1:]
                        ) / hedge_prices[:-1] - 1
                        if not np.isfinite(hedge_returns).all():
                            raise ValueError("invalid hedge returns")
                        returns = np.column_stack((returns, hedge_returns))
                        return_symbols.append(h)
            except (httpx.HTTPError, ValueError, KeyError):
                pass
        return {
            "prices": prices,
            "returns": returns,
            "symbols": return_symbols,
            "beta": beta,
            "vol": vol,
            "adv": adv,
            "hedge_cost": hedge_cost,
            "as_of": as_of.isoformat(),
            "bar_count": len(common),
        }

    def close(self):
        if self.owned:
            self.client.close()
