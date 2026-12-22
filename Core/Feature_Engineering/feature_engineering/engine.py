"""Causal daily feature calculations over the existing database API.

All rolling estimates use prior observations. Today's return/volume may use the
latest completed bar; its timestamp is a bar start, so a 1Day bar is released
only after the following UTC midnight. Missing inputs produce null plus reason.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from typing import Any

import numpy as np
import pandas as pd

from .cache import FeatureCache
from .source import Reader


VERSION = "1.0.0"
BAR_FEATURES = {
    "return_1d", "log_return_1d", "return_5d", "return_21d", "ma_20", "ma_50",
    "ema_20", "momentum_63", "momentum_252_21", "rsi_14", "trend_strength_20",
    "trend_score_multi", "trend_acceleration",
    "volume", "relative_volume_20", "dollar_volume", "adv_20", "amihud_20",
    "trade_count", "market_relative_return", "beta_126", "residual_return",
    "rolling_mean_20", "rolling_variance_20", "rolling_std_20", "zscore_20",
    "covariance_60", "correlation_60", "autocorrelation_20", "skew_60",
    "kurtosis_60", "return_q05_60", "return_q95_60", "median_return_60",
    "downside_vol_20", "realized_vol_20", "historical_vol_60",
    "volatility_regime", "range_vol_20", "cross_sectional_rank",
    "estimated_cost_bps", "sector_relative_return", "bid_ask_spread_bps",
    "quote_activity", "option_iv_atm", "option_iv_term_slope",
    "gross_profit_to_assets", "roic_proxy", "fcf_to_assets", "accrual_quality",
    "revenue_growth_yoy", "revenue_growth_acceleration", "earnings_surprise", "earnings_surprise_pct",
    "earnings_surprise_z", "earnings_surprise_acceleration", "revenue_surprise", "revenue_surprise_z", "earnings_car_3d",
    "days_since_earnings", "days_since_corporate_action", "split_ratio", "dividend_amount",
}
DEPENDENCIES = {
    "bars": sorted(BAR_FEATURES - {"bid_ask_spread_bps", "quote_activity", "estimated_cost_bps", "option_iv_atm", "option_iv_term_slope",
                                   "gross_profit_to_assets", "roic_proxy", "fcf_to_assets", "accrual_quality",
                                   "revenue_growth_yoy", "revenue_growth_acceleration", "earnings_surprise", "earnings_surprise_pct",
                                   "earnings_surprise_z", "earnings_surprise_acceleration", "revenue_surprise", "revenue_surprise_z", "days_since_earnings",
                                   "days_since_corporate_action", "split_ratio", "dividend_amount"}),
    "quotes": ["bid_ask_spread_bps", "quote_activity", "estimated_cost_bps"],
    "options_greeks": ["option_iv_atm", "option_iv_term_slope"],
    "options_quotes": ["option_iv_atm", "option_iv_term_slope"],
    "financial_statements": ["gross_profit_to_assets", "roic_proxy", "fcf_to_assets", "accrual_quality", "revenue_growth_yoy", "revenue_growth_acceleration"],
    "earnings": ["earnings_surprise", "earnings_surprise_pct", "earnings_surprise_z", "earnings_surprise_acceleration",
                 "revenue_surprise", "revenue_surprise_z", "earnings_car_3d", "days_since_earnings"],
    "corporate_actions": ["days_since_corporate_action", "split_ratio", "dividend_amount"],
    "reference": ["cross_sectional_rank", "sector_relative_return"],
}


def _number(value: Any) -> float | None:
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _ratio(a: Any, b: Any) -> float | None:
    x, y = _number(a), _number(b)
    return x / y if x is not None and y is not None and y != 0 else None


def _last(s: pd.Series, n: int, minimum: int | None = None) -> pd.Series:
    v = s.dropna().tail(n)
    return v if len(v) >= (minimum or n) else pd.Series(dtype=float)


def _feature_bars(bars: pd.DataFrame, market: pd.DataFrame | None) -> dict[str, float | None]:
    out: dict[str, float | None] = {k: None for k in DEPENDENCIES["bars"]}
    if bars.empty:
        return out
    b = bars.sort_values("timestamp").drop_duplicates("timestamp", keep="last").set_index("timestamp")
    c = pd.to_numeric(b["close"], errors="coerce")
    v = pd.to_numeric(b["volume"], errors="coerce")
    c = c.where(c > 0)
    r = c.pct_change(fill_method=None)
    previous = r.iloc[:-1]
    now = c.iloc[-1]
    out["volume"] = _number(v.iloc[-1])
    out["dollar_volume"] = _number(now * v.iloc[-1])
    if "trade_count" in b:
        out["trade_count"] = _number(b["trade_count"].iloc[-1])
    if len(c) >= 2:
        out["return_1d"] = _number(r.iloc[-1])
        out["log_return_1d"] = _number(np.log(now / c.iloc[-2])) if c.iloc[-2] > 0 else None
    for n, name in ((5, "return_5d"), (21, "return_21d"), (63, "momentum_63")):
        if len(c) > n and c.iloc[-n-1] > 0:
            out[name] = _number(now / c.iloc[-n-1] - 1)
    if len(c) > 252 and c.iloc[-253] > 0 and c.iloc[-22] > 0:
        out["momentum_252_21"] = _number(c.iloc[-22] / c.iloc[-253] - 1)
    for n in (20, 50):
        if len(c) >= n:
            out[f"ma_{n}"] = _number(c.tail(n).mean())
    if len(c) >= 20:
        out["ema_20"] = _number(c.ewm(span=20, adjust=False).mean().iloc[-1])
        d = c.diff().tail(14)
        gain, loss = d.clip(lower=0).mean(), -d.clip(upper=0).mean()
        out["rsi_14"] = _number(100 * gain / (gain + loss)) if gain + loss > 0 else None
        x = np.arange(20, dtype=float)
        y = c.tail(20).to_numpy(dtype=float)
        if np.isfinite(y).all() and y.mean() > 0:
            out["trend_strength_20"] = _number(np.polyfit(x, y, 1)[0] * 20 / y.mean())
        pv = (c * v).iloc[:-1].tail(20)
        if len(pv) == 20:
            out["adv_20"] = _number(pv.mean())
            out["relative_volume_20"] = _ratio(v.iloc[-1], v.iloc[:-1].tail(20).mean())
    if len(previous.dropna()) >= 20:
        p20 = _last(previous, 20)
        out["rolling_mean_20"] = _number(p20.mean())
        out["rolling_variance_20"] = _number(p20.var(ddof=1))
        out["rolling_std_20"] = _number(p20.std(ddof=1))
        out["zscore_20"] = _ratio(r.iloc[-1] - p20.mean(), p20.std(ddof=1))
        out["realized_vol_20"] = _number(p20.std(ddof=1) * np.sqrt(252))
        out["downside_vol_20"] = _number(np.sqrt(np.mean(np.minimum(p20, 0) ** 2)) * np.sqrt(252))
        out["autocorrelation_20"] = _number(p20.autocorr(lag=1))
        dv = (c * v).iloc[:-1]
        illiquid = (previous.abs() / dv.replace(0, np.nan)).tail(20)
        if illiquid.notna().sum() == 20:
            out["amihud_20"] = _number(illiquid.mean())
        if "high" in b and "low" in b:
            high = pd.to_numeric(b["high"], errors="coerce").iloc[:-1].tail(20)
            low = pd.to_numeric(b["low"], errors="coerce").iloc[:-1].tail(20)
            hl = np.log(high / low.replace(0, np.nan)) ** 2
            if hl.notna().sum() == 20:
                out["range_vol_20"] = _number(np.sqrt(252 * hl.mean() / (4 * np.log(2))))
    vol = out["realized_vol_20"]
    if vol and len(c) > 252:
        trends = {h: _number((now / c.iloc[-h-1] - 1) * 252 / h / vol)
                  for h in (21, 63, 126, 252) if c.iloc[-h-1] > 0}
        if len(trends) == 4 and all(value is not None for value in trends.values()):
            out["trend_score_multi"] = _number(np.mean(list(trends.values())))
            out["trend_acceleration"] = _number(trends[21] - trends[126])
    if len(previous.dropna()) >= 60:
        p60 = _last(previous, 60)
        out["historical_vol_60"] = _number(p60.std(ddof=1) * np.sqrt(252))
        out["skew_60"] = _number(p60.skew())
        out["kurtosis_60"] = _number(p60.kurt())
        out["return_q05_60"] = _number(p60.quantile(0.05))
        out["return_q95_60"] = _number(p60.quantile(0.95))
        out["median_return_60"] = _number(p60.median())
    if len(previous.dropna()) >= 100 and out["realized_vol_20"] is not None:
        hist = previous.rolling(20, min_periods=20).std().dropna().tail(100)
        out["volatility_regime"] = _number((hist <= out["realized_vol_20"] / np.sqrt(252)).mean())
    if market is not None and not market.empty:
        m = market.sort_values("timestamp").drop_duplicates("timestamp", keep="last").set_index("timestamp")
        mr = pd.to_numeric(m["close"], errors="coerce").pct_change(fill_method=None)
        aligned = pd.concat([r.rename("stock"), mr.rename("market")], axis=1).dropna()
        if b.index[-1] in aligned.index:
            out["market_relative_return"] = _number(aligned.iloc[-1]["stock"] - aligned.iloc[-1]["market"])
            prior = aligned.iloc[:-1]
            if len(prior) >= 60:
                p60 = prior.tail(60)
                out["covariance_60"] = _number(p60.cov().loc["stock", "market"])
                out["correlation_60"] = _number(p60.corr().loc["stock", "market"])
            if len(prior) >= 126:
                p126 = prior.tail(126)
                beta = _ratio(p126.cov().loc["stock", "market"], p126["market"].var(ddof=1))
                out["beta_126"] = beta
                if beta is not None:
                    out["residual_return"] = _number(aligned.iloc[-1]["stock"] - beta * aligned.iloc[-1]["market"])
    return out


@dataclass(frozen=True)
class FeatureRequest:
    symbols: tuple[str, ...]
    as_of: datetime
    ingestion_snapshot: datetime
    features: tuple[str, ...] = field(default_factory=lambda: tuple(sorted(BAR_FEATURES)))
    market_symbol: str = "SPY"
    lookback_days: int = 900

    def validate(self, max_symbols: int = 100, max_lookback_days: int = 900):
        if not self.symbols or len(self.symbols) > max_symbols or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("symbols must be unique and within configured limit")
        if not self.features or set(self.features) - BAR_FEATURES:
            raise ValueError("unknown or empty feature selection")
        if self.lookback_days < 300 or self.lookback_days > max_lookback_days:
            raise ValueError("lookback_days out of range")
        if self.as_of.tzinfo is None or self.ingestion_snapshot.tzinfo is None:
            raise ValueError("timestamps must be timezone aware")
        if self.as_of > datetime.now(timezone.utc) or self.ingestion_snapshot > datetime.now(timezone.utc):
            raise ValueError("future snapshots are not allowed")


class FeatureEngine:
    def __init__(self, reader: Reader, cache: FeatureCache | None = None, *,
                 max_symbols: int = 100, max_lookback_days: int = 900, max_rows: int = 250000,
                 freshness_days: int = 5):
        self.reader, self.cache = reader, cache
        self.max_symbols, self.max_lookback_days = max_symbols, max_lookback_days
        self.max_rows, self.freshness_days = max_rows, freshness_days

    def compute(self, request: FeatureRequest) -> dict[str, Any]:
        request.validate(self.max_symbols, self.max_lookback_days)
        key = hashlib.sha256(json.dumps({"version": VERSION, "request": request.__dict__},
                                        default=str, sort_keys=True).encode()).hexdigest()
        if self.cache:
            found = self.cache.get(key)
            if found is not None:
                return found
        # Daily bar timestamps label the START of a trading day. Exclude the
        # current UTC date, whose completed bar cannot be verified yet.
        end = request.as_of.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=request.lookback_days)
        symbols = list(dict.fromkeys((*request.symbols, request.market_symbol)))
        selected = set(request.features)
        needed = {dataset for dataset, names in DEPENDENCIES.items() if selected.intersection(names)}
        needed.add("reference")
        if "earnings_car_3d" in selected:
            needed.add("bars")
        if "bars" in needed:
            needed.add("corporate_actions")  # split contamination guard
        starts = {"reference": None, "quotes": end - timedelta(days=2),
                  "options_greeks": end - timedelta(days=7), "options_quotes": end - timedelta(days=7)}
        frames = {ds: self.reader.read(ds, symbols=symbols, start=starts.get(ds, start),
                                       end=end, as_of=request.ingestion_snapshot) for ds in sorted(needed)}
        if sum(len(df) for df in frames.values()) > self.max_rows:
            raise ValueError("market data response exceeds row limit")
        bars = frames.get("bars", pd.DataFrame())
        if not bars.empty:
            bars = bars[bars["timeframe"] == "1Day"].copy()
            bars["timestamp"] = pd.to_datetime(bars["timestamp"], utc=True)
        groups = {s: g for s, g in bars.groupby("symbol")} if not bars.empty else {}
        ref = frames["reference"]
        if not ref.empty:
            ref = ref.sort_values("timestamp").drop_duplicates("symbol", keep="last")
        active = set(ref.loc[ref["active"].eq(True), "symbol"]) if not ref.empty and "active" in ref else set()
        rows = []
        for symbol in request.symbols:
            values = _feature_bars(groups.get(symbol, pd.DataFrame()), groups.get(request.market_symbol)) if symbol in active else {}
            values.update(self._optional(symbol, frames, end, groups.get(symbol), groups.get(request.market_symbol)))
            reasons = {}
            actions = frames.get("corporate_actions", pd.DataFrame())
            if symbol in active and not actions.empty:
                splits = actions[(actions["symbol"] == symbol) & (actions["action_type"] == "split")]
                latest_bars = groups.get(symbol)
                if latest_bars is not None and not latest_bars.empty:
                    cutoff = latest_bars.sort_values("timestamp")["timestamp"].tail(253).min()
                    if not splits[splits["timestamp"] >= cutoff].empty:
                        for name in ("return_1d", "log_return_1d", "return_5d", "return_21d", "ma_20", "ma_50", "ema_20",
                                     "momentum_63", "momentum_252_21", "rsi_14", "trend_strength_20", "trend_score_multi",
                                     "trend_acceleration", "market_relative_return", "earnings_car_3d",
                                     "beta_126", "residual_return", "rolling_mean_20", "rolling_variance_20", "rolling_std_20",
                                     "zscore_20", "covariance_60", "correlation_60", "autocorrelation_20", "skew_60",
                                     "kurtosis_60", "return_q05_60", "return_q95_60", "median_return_60",
                                     "downside_vol_20", "realized_vol_20", "historical_vol_60",
                                     "volatility_regime", "range_vol_20", "cross_sectional_rank"):
                            values[name] = None
                            reasons[name] = "unadjusted split-contaminated lookback"
            for feature in request.features:
                if symbol not in active:
                    reasons[feature] = "no active point-in-time reference row"
                    values[feature] = None
                elif values.get(feature) is None:
                    reasons.setdefault(feature, "insufficient history or source data unavailable")
            latest = groups.get(symbol)
            latest_time = latest["timestamp"].max() if latest is not None and not latest.empty else None
            stale = latest_time is None or (end - latest_time).days > self.freshness_days
            rows.append({"symbol": symbol, "_rank_base": _number(values.get("momentum_63")),
                         "values": {f: _number(values.get(f)) for f in request.features},
                         "missing": reasons, "last_bar_at": latest_time.isoformat() if latest_time is not None else None,
                         "stale": bool(stale)})
        if "cross_sectional_rank" in selected:
            ranked = [(r["symbol"], r["_rank_base"]) for r in rows]
            ranked = sorted((s, v) for s, v in ranked if v is not None)
            if ranked:
                ser = pd.Series({s: v for s, v in ranked})
                pct = ser.rank(pct=True)
                for row in rows:
                    value = pct.get(row["symbol"])
                    row["values"]["cross_sectional_rank"] = _number(value)
                    if value is not None:
                        row["missing"].pop("cross_sectional_rank", None)
        for row in rows:
            row.pop("_rank_base")
        result = {"definition_version": VERSION, "as_of": request.as_of.isoformat(),
                  "ingestion_snapshot": request.ingestion_snapshot.isoformat(), "rows": rows}
        if self.cache:
            self.cache.put(key, result)
        return result

    def history(self, request: FeatureRequest, dates: list[datetime]) -> list[dict[str, Any]]:
        """Generate bounded snapshots with one shared bars read per batch."""
        if any(day.tzinfo is None or day > datetime.now(timezone.utc) for day in dates):
            raise ValueError("historical dates must be timezone-aware and not in the future")
        if not dates or len(dates) > 31 or dates != sorted(set(dates)):
            raise ValueError("dates must be unique, ordered, and at most 31 per batch")
        if dates[-1] - dates[0] > timedelta(days=31):
            raise ValueError("historical batch may span at most 31 days")
        request.validate(self.max_symbols, self.max_lookback_days)
        earliest = dates[0].astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        latest = dates[-1].astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        bars = None
        if set(request.features).intersection(DEPENDENCIES["bars"]) or "earnings_car_3d" in request.features:
            symbols = list(dict.fromkeys((*request.symbols, request.market_symbol)))
            bars = self.reader.read("bars", symbols=symbols,
                                    start=earliest - timedelta(days=request.lookback_days),
                                    end=latest, as_of=request.ingestion_snapshot)
            if len(bars) > self.max_rows:
                raise ValueError("market data response exceeds row limit")

        class BatchReader:
            def read(_, dataset: str, *, symbols, start, end, as_of):
                if dataset == "bars" and bars is not None:
                    if bars.empty:
                        return bars
                    return bars[(bars["symbol"].isin(symbols)) &
                                (bars["timestamp"] >= start) & (bars["timestamp"] < end)].copy()
                return self.reader.read(dataset, symbols=symbols, start=start, end=end, as_of=as_of)

        engine = FeatureEngine(BatchReader(), self.cache, max_symbols=self.max_symbols,
                               max_lookback_days=self.max_lookback_days, max_rows=self.max_rows,
                               freshness_days=self.freshness_days)
        return [engine.compute(FeatureRequest(request.symbols, day, request.ingestion_snapshot,
                                              request.features, request.market_symbol,
                                              request.lookback_days)) for day in dates]

    def _optional(self, symbol: str, frames: dict, end: datetime, bars: pd.DataFrame | None,
                  market: pd.DataFrame | None) -> dict:
        out: dict[str, float | None] = {}
        q = frames.get("quotes", pd.DataFrame())
        if not q.empty:
            q = q[q["symbol"] == symbol].sort_values("timestamp")
            if not q.empty:
                row = q.iloc[-1]
                bid, ask = _number(row["bid_price"]), _number(row["ask_price"])
                mid = (bid + ask) / 2 if bid is not None and ask is not None else None
                out["bid_ask_spread_bps"] = _number(10000 * (ask - bid) / mid) if mid and ask >= bid else None
                if out["bid_ask_spread_bps"] is not None:
                    out["estimated_cost_bps"] = out["bid_ask_spread_bps"] / 2
                out["quote_activity"] = float(len(q))
        # Option IV is only read from the actual options_greeks dataset.
        greeks = frames.get("options_greeks", pd.DataFrame())
        option_quotes = frames.get("options_quotes", pd.DataFrame())
        if not greeks.empty and not option_quotes.empty and bars is not None and not bars.empty:
            g = greeks[greeks["underlying_symbol"] == symbol]
            oq = option_quotes[option_quotes["underlying_symbol"] == symbol]
            joined = g.merge(oq[["option_symbol", "timestamp", "provider", "strike", "expiration"]],
                             on=["option_symbol", "timestamp", "provider"])
            if not joined.empty:
                price = float(bars.sort_values("timestamp")["close"].iloc[-1])
                joined = joined[(joined["implied_volatility"] > 0) & (pd.to_datetime(joined["expiration"], utc=True) > end)]
                if not joined.empty:
                    joined = joined.assign(distance=(joined["strike"] / price - 1).abs())
                    atm = joined.sort_values("distance").groupby("expiration").first().sort_index()
                    out["option_iv_atm"] = _number(atm["implied_volatility"].iloc[0])
                    if len(atm) >= 2:
                        out["option_iv_term_slope"] = _number(atm["implied_volatility"].iloc[-1] - atm["implied_volatility"].iloc[0])
        statements = frames.get("financial_statements", pd.DataFrame())
        if not statements.empty:
            fs = statements[statements["symbol"] == symbol].copy()
            if not fs.empty:
                fs["filed_date"] = pd.to_datetime(fs["filed_date"], utc=True, errors="coerce")
                fs = fs[fs["filed_date"] < end]
                fs = fs.sort_values(["fiscal_year", "fiscal_period", "filed_date"])
                latest_period = fs[["fiscal_year", "fiscal_period"]].iloc[-1] if not fs.empty else None
                same_period = fs[(fs["fiscal_year"] == latest_period["fiscal_year"]) &
                                 (fs["fiscal_period"] == latest_period["fiscal_period"])] if latest_period is not None else fs
                latest = same_period.drop_duplicates("line_item", keep="last").set_index("line_item")["value"]
                def item(name):
                    return latest.get(name)
                assets = item("Assets")
                out["gross_profit_to_assets"] = _ratio(item("GrossProfit"), assets)
                capital = _number(assets) - _number(item("Liabilities")) if _number(assets) is not None and _number(item("Liabilities")) is not None else None
                out["roic_proxy"] = _ratio(item("NetIncomeLoss"), capital)
                cash = _number(item("NetCashProvidedByUsedInOperatingActivities"))
                capex = _number(item("PaymentsToAcquirePropertyPlantAndEquipment"))
                out["fcf_to_assets"] = _ratio(cash - abs(capex), assets) if cash is not None and capex is not None else None
                income = _number(item("NetIncomeLoss"))
                out["accrual_quality"] = _ratio(cash - income, assets) if cash is not None and income is not None else None
                revenue = fs[fs["line_item"] == "Revenues"].drop_duplicates(["fiscal_year", "fiscal_period"], keep="last")
                prior = revenue[(revenue["fiscal_year"] == latest_period["fiscal_year"] - 1) &
                                (revenue["fiscal_period"] == latest_period["fiscal_period"])] if latest_period is not None else revenue.iloc[0:0]
                current = revenue[(revenue["fiscal_year"] == latest_period["fiscal_year"]) &
                                  (revenue["fiscal_period"] == latest_period["fiscal_period"])] if latest_period is not None else revenue.iloc[0:0]
                if not prior.empty and not current.empty:
                    growth = _ratio(current.iloc[-1]["value"], prior.iloc[-1]["value"])
                    out["revenue_growth_yoy"] = growth - 1 if growth is not None else None
                    quarter = str(latest_period["fiscal_period"])
                    if quarter in {"Q1", "Q2", "Q3", "Q4"}:
                        previous_year = int(latest_period["fiscal_year"]) - (quarter == "Q1")
                        previous_quarter = f"Q{(int(quarter[1]) - 2) % 4 + 1}"
                        previous = revenue[(revenue["fiscal_year"] == previous_year) &
                                           (revenue["fiscal_period"] == previous_quarter)]
                        previous_yoy = revenue[(revenue["fiscal_year"] == previous_year - 1) &
                                               (revenue["fiscal_period"] == previous_quarter)]
                        if not previous.empty and not previous_yoy.empty:
                            old_growth = _ratio(previous.iloc[-1]["value"], previous_yoy.iloc[-1]["value"])
                            if growth is not None and old_growth is not None:
                                out["revenue_growth_acceleration"] = growth - old_growth
        earnings = frames.get("earnings", pd.DataFrame())
        if not earnings.empty:
            e = earnings[earnings["symbol"] == symbol].sort_values("timestamp")
            if not e.empty:
                row = e.iloc[-1]
                actual, estimate = _number(row["eps_actual"]), _number(row["eps_estimate"])
                if actual is not None and estimate is not None:
                    out["earnings_surprise"] = actual - estimate
                    out["earnings_surprise_pct"] = _ratio(actual - estimate, abs(estimate))
                    history = pd.to_numeric(e.iloc[:-1]["eps_actual"], errors="coerce") - pd.to_numeric(
                        e.iloc[:-1]["eps_estimate"], errors="coerce")
                    history = history.dropna().tail(8)
                    if len(history) >= 3:
                        out["earnings_surprise_acceleration"] = _number(actual - estimate - history.mean())
                        out["earnings_surprise_z"] = _ratio(actual - estimate - history.mean(), history.std(ddof=1))
                revenue_actual, revenue_estimate = _number(row["revenue_actual"]), _number(row["revenue_estimate"])
                if revenue_actual is not None and revenue_estimate is not None:
                    out["revenue_surprise"] = revenue_actual - revenue_estimate
                    revenue_history = pd.to_numeric(e.iloc[:-1]["revenue_actual"], errors="coerce") - pd.to_numeric(
                        e.iloc[:-1]["revenue_estimate"], errors="coerce")
                    revenue_history = revenue_history.dropna().tail(8)
                    if len(revenue_history) >= 3:
                        out["revenue_surprise_z"] = _ratio(revenue_actual - revenue_estimate - revenue_history.mean(),
                                                           revenue_history.std(ddof=1))
                out["days_since_earnings"] = float((end - pd.Timestamp(row["timestamp"])).days)
                if bars is not None and not bars.empty and market is not None and not market.empty:
                    stock = bars.sort_values("timestamp").set_index("timestamp")["close"].pct_change(fill_method=None)
                    benchmark = market.sort_values("timestamp").set_index("timestamp")["close"].pct_change(fill_method=None)
                    aligned = pd.concat([stock.rename("stock"), benchmark.rename("market")], axis=1).dropna()
                    window = aligned[aligned.index <= pd.Timestamp(row["timestamp"])].tail(3)
                    if len(window) == 3:
                        out["earnings_car_3d"] = _number((window["stock"] - window["market"]).sum())
        actions = frames.get("corporate_actions", pd.DataFrame())
        if not actions.empty:
            a = actions[actions["symbol"] == symbol].sort_values("timestamp")
            if not a.empty:
                row = a.iloc[-1]
                out["days_since_corporate_action"] = float((end - pd.Timestamp(row["timestamp"])).days)
                if row["action_type"] == "split":
                    out["split_ratio"] = _number(row["ratio"])
                if row["action_type"] == "dividend":
                    out["dividend_amount"] = _number(row["amount"])
        return out

    def observed_iv_surface(self, symbol: str, as_of: datetime,
                            ingestion_snapshot: datetime) -> dict[str, Any]:
        """Return observed contract IV points only; never interpolate missing strikes."""
        FeatureRequest((symbol,), as_of, ingestion_snapshot, ("option_iv_atm",)).validate(
            self.max_symbols, self.max_lookback_days)
        end = as_of.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        reference = self.reader.read("reference", symbols=[symbol], start=None,
                                     end=end, as_of=ingestion_snapshot)
        if reference.empty or not reference.sort_values("timestamp").iloc[-1]["active"]:
            return {"symbol": symbol, "as_of": as_of.isoformat(),
                    "ingestion_snapshot": ingestion_snapshot.isoformat(),
                    "points": [], "missing": "no active point-in-time reference row"}
        start = end - timedelta(days=7)
        greeks = self.reader.read("options_greeks", symbols=[symbol], start=start,
                                  end=end, as_of=ingestion_snapshot)
        quotes = self.reader.read("options_quotes", symbols=[symbol], start=start,
                                  end=end, as_of=ingestion_snapshot)
        if len(greeks) + len(quotes) > self.max_rows:
            raise ValueError("market data response exceeds row limit")
        if greeks.empty or quotes.empty:
            return {"symbol": symbol, "as_of": as_of.isoformat(),
                    "ingestion_snapshot": ingestion_snapshot.isoformat(),
                    "points": [], "missing": "stored option quotes or Greeks unavailable"}
        columns = ["option_symbol", "timestamp", "provider", "expiration", "strike", "option_type",
                   "bid_price", "ask_price"]
        joined = greeks.merge(quotes[columns], on=["option_symbol", "timestamp", "provider"])
        joined = joined[(joined["implied_volatility"] > 0) & (joined["strike"] > 0) &
                        (pd.to_datetime(joined["expiration"], utc=True) > end)]
        joined = joined.sort_values("timestamp").drop_duplicates(["option_symbol", "provider"], keep="last")
        points = [{"option_symbol": row.option_symbol, "provider": row.provider,
                   "observed_at": pd.Timestamp(row.timestamp).isoformat(),
                   "expiration": str(row.expiration), "strike": _number(row.strike),
                   "option_type": row.option_type, "implied_volatility": _number(row.implied_volatility),
                   "bid_price": _number(row.bid_price), "ask_price": _number(row.ask_price)}
                  for row in joined.itertuples(index=False)]
        return {"symbol": symbol, "as_of": as_of.isoformat(),
                "ingestion_snapshot": ingestion_snapshot.isoformat(),
                "points": points, "missing": None if points else "no valid observed IV contracts"}
