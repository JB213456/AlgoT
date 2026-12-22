"""Deterministic bounded optimisation baseline; synthetic prices are not forecasts."""

from datetime import datetime, timedelta, timezone
from time import perf_counter
import numpy as np
from portfolio_manager.config import Settings
from portfolio_manager.contracts import (
    AccountSnapshot,
    AssetMetadata,
    OpportunityBatch,
    RebalanceRequest,
)
from portfolio_manager.optimizer import optimise

now = datetime.now(timezone.utc)
symbols = [f"T{i:02d}" for i in range(12)]
rng = np.random.default_rng(7)
returns = rng.normal(0, 0.01, size=(252, len(symbols)))
market = {
    "symbols": symbols,
    "returns": returns,
    "prices": {s: 100.0 for s in symbols},
    "beta": {s: 0.8 for s in symbols},
    "vol": {s: 0.16 for s in symbols},
    "adv": {s: 10_000_000 for s in symbols},
    "hedge_cost": None,
}
account = AccountSnapshot(
    report_id="bench", as_of=now - timedelta(minutes=1), cash=1_000_000, positions=[]
)
metadata = {
    s: AssetMetadata(
        symbol=s,
        effective_at=now - timedelta(days=1),
        asset_class="equity",
        sector="sector" + str(i % 4),
        source="benchmark",
    )
    for i, s in enumerate(symbols)
}
opportunities = []
for i, s in enumerate(symbols):
    opportunities.append(
        {
            "symbol": s,
            "direction": "buy",
            "score": 1,
            "combined_confidence_lower_bound": 0.8,
            "expires_at": now + timedelta(days=1),
            "contributions": [
                {
                    "signal_id": s,
                    "strategy": "strategy" + str(i % 3),
                    "horizon_days": 5,
                    "calibrated_confidence_lower_bound": 0.8,
                    "reliability_lower_bound": 0.75,
                    "empirical_mean_return": 0.03,
                    "conservative_net_edge": 0.01,
                    "estimated_cost": 0.001,
                    "liquidity_usd": 10_000_000,
                    "sample_count": 150,
                }
            ],
        }
    )
batch = OpportunityBatch(contract_version="1", as_of=now, opportunities=opportunities)
request = RebalanceRequest(request_id="bench", as_of=now, reason="signal")
settings = Settings(fixed_fraction=0.05, max_symbol_weight=0.1, max_strategy_weight=0.3)
times = []
for _ in range(5):
    start = perf_counter()
    result = optimise(account, batch, market, metadata, request, settings)
    times.append(perf_counter() - start)
    assert result["status"] in ("proposed", "no_trade")
    assert (
        result["status"] != "proposed"
        or result["gross_exposure"] <= settings.max_gross + 1e-6
    )
    if result["status"] == "proposed":
        assert np.isfinite(result["correlation_exposure"])
print(
    f"12 assets, 252 observations, five SLSQP runs: median={np.median(times):.3f}s max={max(times):.3f}s"
)
assert max(times) < 15, "optimisation exceeded 15 seconds"
