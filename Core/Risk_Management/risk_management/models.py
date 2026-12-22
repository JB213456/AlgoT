"""Conservative historical risk estimates. Returns must be aligned and point in time."""
import math
import numpy as np


def metrics(snapshot, positions=None):
    instruments = {i.symbol: i for i in snapshot.instruments}
    current_equity = snapshot.cash + sum(p.quantity * instruments[p.symbol].price for p in snapshot.positions)
    quantities = positions if positions is not None else {p.symbol: p.quantity for p in snapshot.positions}
    equity = current_equity
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError("nonpositive equity")
    n = min(len(i.returns) for i in snapshot.instruments)
    if n < 61:
        raise ValueError("insufficient return history")
    values = {symbol: quantity * instruments[symbol].price for symbol, quantity in quantities.items()}
    weights = np.array([values.get(i.symbol, 0) / equity for i in snapshot.instruments])
    matrix = np.array([i.returns[-n:] for i in snapshot.instruments], dtype=float).T
    if not np.isfinite(matrix).all() or np.max(np.abs(matrix)) > 0.5:
        raise ValueError("invalid return history")
    series = matrix @ weights
    losses = -series
    var = max(0.0, float(np.quantile(losses, 0.95, method="higher")))
    tail = losses[losses >= var]
    es = max(0.0, float(tail.mean()))
    annual_vol = float(np.std(series, ddof=1) * math.sqrt(252))
    beta = sum(values.get(i.symbol, 0) * i.beta for i in snapshot.instruments) / equity
    peak = np.maximum.accumulate(np.array(snapshot.equity_history))
    drawdown = float(np.max(1 - np.array(snapshot.equity_history) / peak))
    max_corr = 0.0
    active = np.flatnonzero(np.abs(weights) > 1e-10)
    if len(active):
        selected = matrix[:, active]
        if np.any(np.std(selected, axis=0, ddof=1) <= 1e-10):
            raise ValueError("degenerate active return history")
        if len(active) > 1:
            corr = np.corrcoef(selected, rowvar=False)
            if not np.isfinite(corr).all():
                raise ValueError("correlation unavailable")
            max_corr = float(np.max(np.abs(corr - np.eye(len(active)))))
    factors = {name: sum(values.get(i.symbol, 0) * i.factors.get(name, 0) for i in snapshot.instruments) / equity for name in {k for i in snapshot.instruments for k in i.factors}}
    stress = {"market_down_20pct": float(sum(values.values()) * -0.20), "largest_historical_day": float(np.min(series) * equity), "all_positions_down_30pct": float(sum(abs(v) for v in values.values()) * -0.30)}
    return {"equity": equity, "annual_volatility": annual_vol, "beta": beta, "var_95_fraction": var, "expected_shortfall_95_fraction": es, "max_drawdown_fraction": drawdown, "max_abs_correlation": max_corr, "factor_exposure": factors, "stress_pnl": stress, "gross_fraction": sum(abs(v) for v in values.values()) / equity, "net_fraction": sum(values.values()) / equity}


def exposure(positions, instruments, equity):
    by_symbol = {s: q * instruments[s].price for s, q in positions.items()}
    groups = {"sector": {}, "asset_class": {}, "strategy": {}}
    for s, value in by_symbol.items():
        i = instruments[s]
        for group, key in (("sector", i.sector), ("asset_class", i.asset_class)):
            groups[group][key] = groups[group].get(key, 0) + abs(value)
    return by_symbol, groups
