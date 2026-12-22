"""Constrained, cost-aware portfolio optimisation with a no-trade fallback."""

from __future__ import annotations
from collections import defaultdict
from datetime import timedelta
from math import floor, isfinite, log1p, sqrt
import numpy as np
from scipy.optimize import minimize
from .contracts import (
    AccountSnapshot,
    AssetMetadata,
    OpportunityBatch,
    RebalanceRequest,
)
from .config import Settings


class InsufficientData(ValueError):
    def __init__(self, message: str, symbols: set[str] | None = None):
        super().__init__(message)
        # When set, names the specific symbols that caused this (e.g. an
        # unadjusted split in the return window) so a caller can exclude
        # just those from the opportunity set and retry, instead of
        # aborting the whole rebalance over one bad symbol.
        self.symbols = symbols


def oas_covariance(returns: np.ndarray) -> tuple[np.ndarray, float]:
    """Oracle approximating shrinkage toward scaled identity, PSD floored."""
    x = np.asarray(returns, dtype=float)
    if x.ndim != 2 or x.shape[0] < 30 or x.shape[1] < 1 or not np.isfinite(x).all():
        raise InsufficientData("invalid return matrix")
    n, p = x.shape
    x = x - x.mean(axis=0)
    s = x.T @ x / n
    trace = float(np.trace(s))
    trace2 = float(np.sum(s * s.T))
    if trace <= 0:
        raise InsufficientData("zero covariance")
    target = np.eye(p) * trace / p
    denominator = (n + 1 - 2 / p) * (trace2 - trace * trace / p)
    alpha = (
        1.0
        if denominator <= 1e-16
        else min(1.0, max(0.0, ((1 - 2 / p) * trace2 + trace * trace) / denominator))
    )
    cov = (1 - alpha) * s + alpha * target
    values, vectors = np.linalg.eigh(cov)
    floor_value = max(trace / p * 1e-6, 1e-12)
    # A small explicit contraction avoids BLAS matrix reconstruction anomalies
    # observed under ARM64 emulation and keeps the result deterministic.
    cov = np.einsum(
        "ik,k,jk->ij",
        vectors,
        np.maximum(values, floor_value),
        vectors,
        optimize=False,
    )
    if not np.isfinite(cov).all() or np.min(np.diag(cov)) <= 0:
        raise InsufficientData("invalid shrunk covariance")
    return cov, alpha


def sizing_cap(
    mode: str, contribution, equity: float, annual_vol: float, settings: Settings
) -> float:
    base = settings.fixed_fraction
    confidence = contribution.calibrated_confidence_lower_bound
    if mode == "fixed_fractional":
        cap = base
    elif mode == "volatility":
        cap = base * settings.target_annual_vol / annual_vol
    elif mode == "risk_budget":
        cap = settings.risk_budget_fraction / (
            annual_vol * sqrt(contribution.horizon_days / 252)
        )
    elif mode == "liquidity":
        cap = settings.max_adv_participation * contribution.liquidity_usd / equity
    elif mode == "confidence":
        cap = base * confidence
    elif mode == "fractional_kelly":
        if contribution.sample_count < 100 or contribution.conservative_net_edge <= 0:
            raise InsufficientData(
                "Kelly needs 100 mature samples and positive lower edge"
            )
        horizon_var = annual_vol**2 * contribution.horizon_days / 252
        cap = settings.kelly_fraction * contribution.conservative_net_edge / horizon_var
    else:
        raise ValueError("unknown sizing method")
    liquidity_cap = settings.max_adv_participation * contribution.liquidity_usd / equity
    return max(0.0, min(settings.max_symbol_weight, cap, liquidity_cap))


def _check_finite(values):
    return bool(np.isfinite(values).all())


def optimise(
    account: AccountSnapshot,
    batch: OpportunityBatch,
    market: dict,
    metadata: dict[str, AssetMetadata],
    request: RebalanceRequest,
    settings: Settings,
    reserved_cash: float = 0,
) -> dict:
    """Return target weights/trades or an explicit no-trade result.

    market has prices, aligned historical daily returns, beta, vol and adv.
    Only information at or before request.as_of may enter this function.
    """
    now = request.as_of
    # request.as_of is captured once, before the account reconcile and
    # market data fetch that precede this call -- by the time Signal
    # Aggregator's own snapshot is fetched, real elapsed time has normally
    # pushed its as_of a few seconds past request.as_of even with nothing
    # wrong (observed live, 2026-12-11: every real rebalance 422'd here
    # with zero tolerance on the future side, vs. the 3600s allowed below
    # for staleness).
    if batch.as_of > now + timedelta(seconds=120) or (now - batch.as_of).total_seconds() > 3600:
        raise InsufficientData("aggregator snapshot is stale or future")
    opportunities = [
        o for o in batch.opportunities if o.expires_at > now and not o.conflicts
    ]
    if not opportunities:
        return {
            "status": "no_trade",
            "reason": "no eligible opportunities",
            "targets": [],
            "trades": [],
        }
    if len(opportunities) > settings.max_symbols:
        opportunities = opportunities[: settings.max_symbols]
    by_symbol = {o.symbol: o for o in opportunities}
    if len(by_symbol) != len(opportunities):
        raise InsufficientData("duplicate opportunity symbol")
    hedge = (
        settings.allow_hedging
        and account.allow_short
        and settings.hedge_symbol in account.allowed_hedge_symbols
        and settings.hedge_symbol in account.broker_tradable_symbols
        and settings.hedge_symbol in account.hedge_borrow_rate_annual
        and settings.hedge_symbol not in by_symbol
        and settings.hedge_symbol not in {p.symbol for p in account.positions}
        and market.get("hedge_cost") is not None
    )
    symbols = sorted(
        set(by_symbol)
        | {p.symbol for p in account.positions}
        | ({settings.hedge_symbol} if hedge else set())
    )
    prices = market["prices"]
    betas = market["beta"]
    vols = market["vol"]
    advs = market["adv"]
    for symbol in symbols:
        meta = metadata.get(symbol)
        if (
            meta is None
            or meta.effective_at > now
            or meta.asset_class not in account.allowed_asset_classes
        ):
            raise InsufficientData(
                f"missing or ineligible dated classification: {symbol}"
            )
        if hedge and symbol == settings.hedge_symbol and meta.asset_class != "etf":
            raise InsufficientData("hedge instrument must be a permitted ETF")
        if symbol not in prices or not isfinite(prices[symbol]) or prices[symbol] <= 0:
            raise InsufficientData(f"missing valid price: {symbol}")
        if symbol not in betas or not isfinite(betas[symbol]):
            raise InsufficientData(f"missing beta: {symbol}")
        if symbol not in vols or not isfinite(vols[symbol]) or vols[symbol] <= 0:
            raise InsufficientData(f"missing volatility: {symbol}")
        if symbol not in advs or not isfinite(advs[symbol]) or advs[symbol] <= 0:
            raise InsufficientData(f"missing liquidity: {symbol}")
    equity = account.cash + sum(
        p.quantity * prices[p.symbol] for p in account.positions
    )
    if not isfinite(equity) or equity <= 0 or reserved_cash > account.cash:
        raise InsufficientData("invalid equity or reserved cash")
    investible = min(settings.max_gross, 1 - settings.min_cash_fraction)
    current = np.array(
        [
            next(
                (
                    p.quantity * prices[s] / equity
                    for p in account.positions
                    if p.symbol == s
                ),
                0.0,
            )
            for s in symbols
        ]
    )
    if not _check_finite(current):
        raise InsufficientData("invalid current weights")
    source_symbols = market["symbols"]
    if any(symbol not in source_symbols for symbol in symbols):
        raise InsufficientData("return history missing portfolio symbol")
    returns = np.asarray(market["returns"], dtype=float)[
        :, [source_symbols.index(s) for s in symbols]
    ]
    if returns.shape[1] != len(symbols) or returns.shape[0] < settings.min_history:
        raise InsufficientData("insufficient aligned return history")
    cov, shrinkage = oas_covariance(returns)
    annual_cov = cov * 252
    mu, costs, caps, strategy, strategy_mix = [], [], [], [], []
    for symbol in symbols:
        opp = by_symbol.get(symbol)
        if hedge and symbol == settings.hedge_symbol:
            borrow = (
                account.hedge_borrow_rate_annual[symbol]
                * settings.rebalance_interval_hours
                / 8760
            )
            mu.append(0.0)
            costs.append(market["hedge_cost"] + borrow)
            caps.append(settings.max_hedge_weight)
            strategy.append("hedge")
            strategy_mix.append({"hedge": 1.0})
            continue
        if opp is None:
            mu.append(0.0)
            costs.append(0.0)
            caps.append(abs(current[symbols.index(symbol)]))
            prior_strategy = (
                next(
                    (p.strategy for p in account.positions if p.symbol == symbol), None
                )
                or "unattributed"
            )
            strategy.append(prior_strategy)
            strategy_mix.append({prior_strategy: 1.0})
            continue
        # A bootstrap contribution (Signal Aggregator's own paper-only,
        # fail-closed bootstrap_mode -- see signal_aggregator/engine.py)
        # already passed its own cost-adjusted-edge and confidence floors
        # on self-reported values, not yet statistically-calibrated ones,
        # so the usual sample_count/empirical-mean checks below don't apply
        # to it. Still independently fail-closed here: this relaxation
        # only ever takes effect when this service's OWN trading_mode is
        # "paper" too (enforced in config.py), not merely because the
        # upstream payload claims bootstrap=True.
        trusted = settings.trading_mode == "paper"
        if any(
            not (trusted and c.bootstrap)
            and (
                c.conservative_net_edge <= 0
                or c.empirical_mean_return <= 0
                or c.sample_count < 30
            )
            for c in opp.contributions
        ):
            raise InsufficientData(f"unvalidated expected return: {symbol}")
        evidence = np.array(
            [
                c.conservative_net_edge * c.reliability_lower_bound
                for c in opp.contributions
            ]
        )
        if not np.isfinite(evidence).all() or evidence.sum() <= 0:
            raise InsufficientData(f"invalid contribution evidence: {symbol}")
        fractions = evidence / evidence.sum()
        annual_mu = float(
            sum(
                fraction * log1p(c.empirical_mean_return) * 252 / c.horizon_days
                for fraction, c in zip(fractions, opp.contributions)
            )
        )
        if opp.direction == "sell":
            annual_mu = -annual_mu
        if not isfinite(annual_mu):
            raise InsufficientData("invalid annual return")
        mu.append(annual_mu)
        costs.append(max(c.estimated_cost for c in opp.contributions))
        caps.append(
            min(
                sizing_cap(request.sizing, c, equity, vols[symbol], settings)
                for c in opp.contributions
            )
        )
        mix = defaultdict(float)
        for fraction, c in zip(fractions, opp.contributions):
            mix[c.strategy] += float(fraction)
        strategy_mix.append(dict(mix))
        strategy.append(max(sorted(mix), key=lambda name: mix[name]))
    mu, costs, caps = np.array(mu), np.array(costs), np.array(caps)
    if not _check_finite(mu) or not _check_finite(costs) or not _check_finite(caps):
        raise InsufficientData("non-finite optimisation inputs")
    bounds = []
    for i, symbol in enumerate(symbols):
        opp = by_symbol.get(symbol)
        if hedge and symbol == settings.hedge_symbol:
            bounds.append((-caps[i], 0.0))
        elif opp is None:
            bounds.append((current[i], current[i]))
        elif opp.direction == "sell" and account.allow_short:
            bounds.append((-caps[i], min(0.0, current[i])))
        elif opp.direction == "sell":
            bounds.append((0.0, max(0.0, current[i])))
        else:
            bounds.append((0.0, caps[i]))
    # The available cash constraint includes already reserved capital.
    cash_budget = max(
        0.0,
        (account.cash - reserved_cash - equity * settings.min_cash_fraction) / equity,
    )
    sectors = defaultdict(list)
    classes = defaultdict(list)
    strategies = defaultdict(list)
    factors = defaultdict(list)
    for i, symbol in enumerate(symbols):
        meta = metadata[symbol]
        sectors[meta.sector].append(i)
        classes[meta.asset_class].append(i)
        for name, fraction in strategy_mix[i].items():
            strategies[name].append((i, fraction))
        for name, loading in meta.factors.items():
            factors[name].append((i, loading))
    beta_vector = np.array([betas[s] for s in symbols])

    def turnover(w):
        return float(np.sum(np.sqrt((w - current) ** 2 + 1e-12)))

    constraints = [
        {"type": "ineq", "fun": lambda w: investible - np.sum(np.abs(w))},
        {"type": "ineq", "fun": lambda w: settings.max_net - abs(np.sum(w))},
        {"type": "ineq", "fun": lambda w: settings.max_beta - abs(w @ beta_vector)},
        {"type": "ineq", "fun": lambda w: settings.max_turnover - turnover(w)},
        {
            "type": "ineq",
            "fun": lambda w: (
                cash_budget
                - np.sum(np.maximum(w - current, 0))
                - float(costs @ np.sqrt((w - current) ** 2 + 1e-12))
            ),
        },
    ]
    for indices in sectors.values():
        ix = np.array(indices)
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, ix=ix: (
                    settings.max_sector_weight - np.sum(np.abs(w[ix]))
                ),
            }
        )
    for indices in classes.values():
        ix = np.array(indices)
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, ix=ix: (
                    settings.max_asset_class_weight - np.sum(np.abs(w[ix]))
                ),
            }
        )
    for name, entries in strategies.items():
        ix = np.array([i for i, _ in entries])
        fractions = np.array([f for _, f in entries])
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, ix=ix, fractions=fractions, cap=settings.strategy_cap(name): (
                    cap - np.sum(np.abs(w[ix]) * fractions)
                ),
            }
        )
    for values in factors.values():
        ix = np.array([v[0] for v in values])
        loads = np.array([v[1] for v in values])
        constraints.append(
            {
                "type": "ineq",
                "fun": lambda w, ix=ix, loads=loads: (
                    settings.max_factor_exposure - abs(w[ix] @ loads)
                ),
            }
        )
    strategy_edge = defaultdict(float)
    for i, symbol in enumerate(symbols):
        if symbol not in by_symbol:
            continue
        for name, fraction in strategy_mix[i].items():
            strategy_edge[name] += (
                fraction
                * sum(
                    c.conservative_net_edge * c.reliability_lower_bound
                    for c in by_symbol[symbol].contributions
                )
                / vols[symbol]
            )
    edge_total = sum(strategy_edge.values())
    strategy_budgets = (
        {
            s: min(settings.strategy_cap(s), investible * value / edge_total)
            for s, value in strategy_edge.items()
        }
        if edge_total > 0
        else {}
    )
    for name, entries in strategies.items():
        if name in strategy_budgets:
            ix = np.array([i for i, _ in entries])
            fractions = np.array([f for _, f in entries])
            budget = strategy_budgets[name]
            constraints.append(
                {
                    "type": "ineq",
                    "fun": lambda w, ix=ix, fractions=fractions, budget=budget: (
                        budget - np.sum(np.abs(w[ix]) * fractions)
                    ),
                }
            )
    if request.method != "mean_variance":
        if any(o.direction == "sell" for o in opportunities) or hedge:
            return {
                "status": "no_trade",
                "reason": "selected method requires long-only opportunities",
                "targets": [],
                "trades": [],
            }
        target = min(
            investible,
            cash_budget + np.sum(np.maximum(current, 0)),
            sum(hi for lo, hi in bounds),
            sum(strategy_budgets.values()),
        )
        constraints.append(
            {"type": "eq", "fun": lambda w, target=target: np.sum(w) - target}
        )

    # Costs are charged on each weight change, not hidden inside forecasts.
    def objective(w):
        risk = float(w @ annual_cov @ w)
        cost = float(costs @ np.sqrt((w - current) ** 2 + 1e-12))
        if request.method == "mean_variance":
            return settings.risk_aversion * risk / 2 - float(mu @ w) + cost
        if request.method == "minimum_variance":
            return risk + cost
        contributions = w * (annual_cov @ w)
        total = float(np.sum(contributions))
        if total <= 1e-16:
            return 1e4
        if request.method == "risk_parity":
            budgets = np.array(
                [
                    max(
                        1e-6,
                        sum(
                            strategy_budgets.get(s, 0.01) * f
                            for s, f in strategy_mix[i].items()
                        ),
                    )
                    for i in range(len(symbols))
                ]
            )
            budgets /= budgets.sum()
        else:
            budgets = np.ones(len(symbols)) / len(symbols)
        return float(np.sum((contributions / total - budgets) ** 2)) + cost

    x0 = np.array([min(max(current[i], lo), hi) for i, (lo, hi) in enumerate(bounds)])
    if request.method != "mean_variance":
        remaining = target - float(np.sum(x0))
        for i, (_, hi) in enumerate(bounds):
            add = min(max(0.0, remaining), max(0.0, hi - x0[i]))
            x0[i] += add
            remaining -= add
    result = minimize(
        objective,
        x0,
        method="SLSQP",
        bounds=bounds,
        constraints=constraints,
        options={"ftol": 1e-10, "maxiter": 500},
    )
    if (
        not result.success
        or not _check_finite(result.x)
        or any(
            (abs(c["fun"](result.x)) if c["type"] == "eq" else -c["fun"](result.x))
            > 1e-5
            for c in constraints
        )
    ):
        return {
            "status": "no_trade",
            "reason": "optimisation failed or constraints infeasible",
            "targets": [],
            "trades": [],
            "solver_message": str(result.message),
        }
    weights = result.x
    targets, trades = [], []
    for i, symbol in enumerate(symbols):
        target_qty = weights[i] * equity / prices[symbol]
        old_qty = next(
            (p.quantity for p in account.positions if p.symbol == symbol), 0.0
        )
        if not account.allow_fractional:
            target_qty = floor(target_qty) if target_qty >= 0 else -floor(-target_qty)
        delta = target_qty - old_qty
        notional = abs(delta) * prices[symbol]
        if notional < settings.min_trade_usd:
            target_qty = old_qty
            delta = 0.0
        targets.append(
            {
                "symbol": symbol,
                "quantity": target_qty,
                "weight": target_qty * prices[symbol] / equity,
                "strategy": strategy[i],
                "strategy_contributions": strategy_mix[i],
            }
        )
        if delta:
            trades.append(
                {
                    "symbol": symbol,
                    "side": "buy" if delta > 0 else "sell",
                    "quantity": abs(delta),
                    "reference_price": prices[symbol],
                    "estimated_cost": notional * costs[i],
                    "strategy": strategy[i],
                    "strategy_contributions": strategy_mix[i],
                    "signal_ids": [c.signal_id for c in by_symbol[symbol].contributions]
                    if symbol in by_symbol
                    else [],
                }
            )
    final_w = np.array([t["weight"] for t in targets])
    if any(c["type"] == "ineq" and c["fun"](final_w) < -1e-5 for c in constraints):
        return {
            "status": "no_trade",
            "reason": "rounded portfolio violates constraints",
            "targets": [],
            "trades": [],
        }
    return {
        "status": "proposed" if trades else "no_trade",
        "reason": "optimised" if trades else "below minimum trade size",
        "equity": equity,
        "cash": account.cash,
        "reserved_cash": reserved_cash,
        "targets": targets,
        "trades": trades,
        "covariance_shrinkage": shrinkage,
        "gross_exposure": float(np.sum(np.abs(final_w))),
        "net_exposure": float(np.sum(final_w)),
        "market_beta_before": float(current @ beta_vector),
        "market_beta": float(final_w @ beta_vector),
        "hedge_beta_reduction": float(
            abs(current @ beta_vector) - abs(final_w @ beta_vector)
        )
        if hedge
        else 0.0,
        "correlation_exposure": float(
            final_w @ (cov / np.sqrt(np.outer(np.diag(cov), np.diag(cov)))) @ final_w
        ),
        "estimated_transaction_cost": sum(t["estimated_cost"] for t in trades),
        "strategy_allocations": {
            s: float(sum(abs(final_w[i]) * f for i, f in entries))
            for s, entries in strategies.items()
        },
        "strategy_budgets": strategy_budgets,
        "sector_exposures": {
            s: float(np.sum(np.abs(final_w[ix])))
            for s, indices in sectors.items()
            for ix in [np.array(indices)]
        },
        "asset_class_exposures": {
            s: float(np.sum(np.abs(final_w[ix])))
            for s, indices in classes.items()
            for ix in [np.array(indices)]
        },
        "factor_exposures": {
            s: float(sum(final_w[i] * load for i, load in values))
            for s, values in factors.items()
        },
        "as_of": now.isoformat(),
        "method": request.method,
        "sizing": request.sizing,
        "opportunity_as_of": batch.as_of.isoformat(),
        "signal_provenance": {
            o.symbol: [c.provenance for c in o.contributions] for o in opportunities
        },
    }
