from datetime import datetime, timedelta, timezone
import numpy as np
import pytest
from portfolio_manager.config import Settings
from portfolio_manager.contracts import (
    AccountSnapshot,
    AssetMetadata,
    OpportunityBatch,
    RebalanceRequest,
)
from portfolio_manager.optimizer import InsufficientData, oas_covariance, optimise

NOW = datetime.now(timezone.utc)


def fixture(method="mean_variance", sizing="fixed_fractional"):
    account = AccountSnapshot(
        report_id="acct-1",
        as_of=NOW - timedelta(minutes=1),
        cash=100_000,
        positions=[],
        allowed_asset_classes=["equity", "etf"],
    )
    contributions = []
    for i, s in enumerate(("AAPL", "MSFT")):
        contributions.append(
            {
                "symbol": s,
                "direction": "buy",
                "score": 1.0,
                "combined_confidence_lower_bound": 0.8,
                "expires_at": (NOW + timedelta(days=1)).isoformat(),
                "contributions": [
                    {
                        "signal_id": f"sig-{i}",
                        "strategy": "CatalystDrift",
                        "horizon_days": 5,
                        "calibrated_confidence_lower_bound": 0.8,
                        "reliability_lower_bound": 0.75,
                        "empirical_mean_return": 0.03,
                        "conservative_net_edge": 0.01,
                        "estimated_cost": 0.001,
                        "liquidity_usd": 10_000_000,
                        "sample_count": 150,
                        "provenance": {"run": "x"},
                    }
                ],
            }
        )
    batch = OpportunityBatch(
        contract_version="1", as_of=NOW, opportunities=contributions
    )
    days = np.arange(120)
    returns = np.column_stack(
        (0.001 + 0.01 * np.sin(days), 0.0008 + 0.012 * np.cos(days * 0.7))
    )
    market = {
        "symbols": ["AAPL", "MSFT"],
        "returns": returns,
        "prices": {"AAPL": 100, "MSFT": 200},
        "beta": {"AAPL": 1.1, "MSFT": 0.8},
        "vol": {"AAPL": 0.16, "MSFT": 0.19},
        "adv": {"AAPL": 10_000_000, "MSFT": 10_000_000},
        "hedge_cost": None,
    }
    metadata = {
        s: AssetMetadata(
            symbol=s,
            effective_at=NOW - timedelta(days=100),
            asset_class="equity",
            sector="technology",
            factors={"growth": 0.8},
            source="test",
        )
        for s in ("AAPL", "MSFT")
    }
    request = RebalanceRequest(
        request_id="rebalance-1",
        as_of=NOW,
        reason="signal",
        method=method,
        sizing=sizing,
    )
    settings = Settings(
        api_key="key",
        db_path=":memory:",
        max_symbol_weight=0.1,
        max_strategy_weight=0.2,
        fixed_fraction=0.08,
        max_sector_weight=0.3,
        max_beta=0.7,
    )
    return account, batch, market, metadata, request, settings


def test_opportunity_batch_accepts_signal_aggregator_diagnostic_fields():
    # Regression: Signal Aggregator's real /v1/opportunities response
    # includes excluded/conflicts/method alongside opportunities -- a
    # StrictModel with extra="forbid" rejected the whole batch over them
    # (observed live, 2026-12-11: every scheduled rebalance 422'd).
    OpportunityBatch(
        contract_version="1",
        as_of=NOW,
        opportunities=[],
        excluded=[{"signal_id": "x", "reasons": ["below_score_threshold"]}],
        conflicts=[{"symbol": "AAPL", "signals": [], "resolution": "suppressed"}],
        method="matured live/out_of_sample outcomes; 95% mean and Wilson lower bounds",
    )


def test_opportunity_contribution_accepts_signal_aggregator_diagnostic_fields():
    # Regression: Signal Aggregator's real contribution/opportunity payloads
    # also repeat symbol/direction/score/freshness/expires_at/market_regime/
    # expected_return_claim/explanation at the nested level -- unused here,
    # but StrictModel's extra="forbid" rejected the whole batch over them the
    # instant any real opportunity existed (observed live, 2026-12-15: never
    # triggered before because bootstrap_mode had never produced one).
    OpportunityBatch(
        contract_version="1",
        as_of=NOW,
        opportunities=[
            {
                "symbol": "AAPL",
                "direction": "buy",
                "score": 0.4,
                "combined_confidence_lower_bound": 0.8,
                "expires_at": (NOW + timedelta(days=1)).isoformat(),
                "explanation": "Ranked by conservative observed net edge.",
                "contributions": [
                    {
                        "signal_id": "sig-1",
                        "strategy": "HighLow52W",
                        "horizon_days": 5,
                        "calibrated_confidence_lower_bound": 0.8,
                        "reliability_lower_bound": 0.75,
                        "empirical_mean_return": 0.03,
                        "conservative_net_edge": 0.01,
                        "estimated_cost": 0.001,
                        "liquidity_usd": 10_000_000,
                        "sample_count": 0,
                        "provenance": {},
                        "bootstrap": True,
                        "symbol": "AAPL",
                        "direction": "buy",
                        "score": 0.4,
                        "freshness": 0.99,
                        "expires_at": (NOW + timedelta(days=1)).isoformat(),
                        "market_regime": None,
                        "expected_return_claim": 0.02,
                    }
                ],
            }
        ],
    )


def test_optimise_trusts_bootstrap_contribution_with_no_sample_history():
    # A brand-new strategy's bootstrap=True contribution (Signal
    # Aggregator's paper-only bootstrap_mode, see signal_aggregator/
    # engine.py) has sample_count=0 by construction -- the ordinary
    # sample_count>=30 floor below must not apply to it, or paper trading
    # could never produce a first trade for any new strategy (observed
    # live, 2026-12-15).
    account, batch, market, metadata, request, settings = fixture()
    batch.opportunities[0].contributions[0].sample_count = 0
    batch.opportunities[0].contributions[0].bootstrap = True
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] == "proposed", result


def test_from_env_refuses_non_paper_trading_mode(monkeypatch):
    from portfolio_manager.config import Settings as ConfigSettings

    monkeypatch.setenv("PORTFOLIO_TRADING_MODE", "live")
    with pytest.raises(ValueError, match="live trading is unavailable"):
        ConfigSettings.from_env()


def test_optimise_rejects_bootstrap_contribution_outside_paper_mode():
    # Fail-closed even though the upstream payload claims bootstrap=True --
    # this service's own trading_mode must independently agree it's paper
    # before trusting an unvalidated contribution (same defense-in-depth
    # as Execution_Engine's config and Signal Aggregator's bootstrap_mode).
    from dataclasses import replace

    account, batch, market, metadata, request, settings = fixture()
    settings = replace(settings, trading_mode="live")
    batch.opportunities[0].contributions[0].sample_count = 0
    batch.opportunities[0].contributions[0].bootstrap = True
    with pytest.raises(InsufficientData, match="unvalidated expected return"):
        optimise(account, batch, market, metadata, request, settings)


def test_covariance_shrinkage_psd_and_deterministic():
    rng = np.random.default_rng(42)
    x = rng.normal(size=(80, 3))
    x[:, 2] = x[:, 0] * 0.999999
    cov, alpha = oas_covariance(x)
    again, _ = oas_covariance(x)
    assert 0 <= alpha <= 1
    assert np.linalg.eigvalsh(cov).min() > 0
    np.testing.assert_allclose(cov, again, atol=0, rtol=0)
    with pytest.raises(InsufficientData):
        oas_covariance(np.zeros((80, 3)))


@pytest.mark.parametrize(
    "method",
    ["mean_variance", "minimum_variance", "risk_parity", "equal_risk_contribution"],
)
def test_methods_produce_bounded_real_targets(method):
    account, batch, market, metadata, request, settings = fixture(method)
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] == "proposed", result
    assert result["gross_exposure"] <= settings.max_gross + 1e-8
    assert result["market_beta"] <= settings.max_beta + 1e-8
    assert result["sector_exposures"]["technology"] <= settings.max_sector_weight + 1e-8
    assert all(t["quantity"] > 0 and t["estimated_cost"] > 0 for t in result["trades"])


@pytest.mark.parametrize(
    "sizing",
    [
        "fixed_fractional",
        "volatility",
        "risk_budget",
        "liquidity",
        "confidence",
        "fractional_kelly",
    ],
)
def test_sizing_methods(sizing):
    args = fixture(sizing=sizing)
    result = optimise(*args)
    assert result["status"] in ("proposed", "no_trade")
    assert all(t["quantity"] >= 0 for t in result["trades"])


def test_missing_data_and_kelly_guard():
    account, batch, market, metadata, request, settings = fixture()
    market["returns"][3, 0] = float("nan")
    with pytest.raises(InsufficientData):
        optimise(account, batch, market, metadata, request, settings)
    account, batch, market, metadata, request, settings = fixture(
        sizing="fractional_kelly"
    )
    batch.opportunities[0].contributions[0].sample_count = 99
    with pytest.raises(InsufficientData):
        optimise(account, batch, market, metadata, request, settings)


def test_tolerates_normal_pipeline_latency_between_as_of_and_aggregator_snapshot():
    # Regression: request.as_of is captured before the account reconcile
    # and market data fetch that precede the aggregator call, so its
    # snapshot's as_of normally lands a little after request.as_of even
    # when nothing is wrong (observed live, 2026-12-11: every real
    # rebalance 422'd with the old zero-tolerance check).
    account, batch, market, metadata, request, settings = fixture()
    batch.as_of = request.as_of + timedelta(seconds=30)
    optimise(account, batch, market, metadata, request, settings)  # does not raise


def test_rejects_aggregator_snapshot_too_far_in_the_future():
    account, batch, market, metadata, request, settings = fixture()
    batch.as_of = request.as_of + timedelta(seconds=300)
    with pytest.raises(InsufficientData):
        optimise(account, batch, market, metadata, request, settings)


def test_ill_conditioned_constraint_fails_closed():
    account, batch, market, metadata, request, settings = fixture()
    settings = Settings(
        max_beta=0.01,
        api_key="key",
        db_path=":memory:",
        max_symbol_weight=0.1,
        max_strategy_weight=0.2,
        fixed_fraction=0.08,
    )
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] in ("no_trade", "proposed")
    if result["status"] == "proposed":
        assert abs(result["market_beta"]) <= 0.01 + 1e-6


def test_sell_signal_short_requires_permission_and_negative_forecast():
    account, batch, market, metadata, request, settings = fixture()
    for opportunity in batch.opportunities:
        opportunity.direction = "sell"
    account = account.model_copy(update={"allow_short": True})
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] == "proposed"
    assert all(trade["side"] == "sell" for trade in result["trades"])
    account = account.model_copy(update={"allow_short": False})
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] == "no_trade"


def test_multiple_strategy_contributions_are_attributed_without_summing_forecasts():
    account, batch, market, metadata, request, settings = fixture()
    first = batch.opportunities[0].contributions[0]
    second = first.model_copy(
        update={
            "signal_id": "other-signal",
            "strategy": "MeanReversion",
            "empirical_mean_return": 0.01,
            "conservative_net_edge": 0.005,
        }
    )
    batch.opportunities[0].contributions.append(second)
    result = optimise(account, batch, market, metadata, request, settings)
    assert result["status"] == "proposed"
    target = next(t for t in result["targets"] if t["symbol"] == "AAPL")
    assert set(target["strategy_contributions"]) == {"CatalystDrift", "MeanReversion"}
    assert sum(target["strategy_contributions"].values()) == pytest.approx(1)
    assert result["strategy_allocations"]["MeanReversion"] > 0
    assert sum(result["strategy_allocations"].values()) == pytest.approx(
        result["gross_exposure"]
    )


def test_hedge_requires_broker_tradability_and_account_permission():
    account, batch, market, metadata, request, settings = fixture()
    market["symbols"].append("SPY")
    market["returns"] = np.column_stack(
        (market["returns"], market["returns"][:, 0] * 0.8)
    )
    market["prices"]["SPY"] = 500
    market["beta"]["SPY"] = 1.0
    market["vol"]["SPY"] = 0.13
    market["adv"]["SPY"] = 50_000_000
    market["hedge_cost"] = 0.0002
    metadata["SPY"] = AssetMetadata(
        symbol="SPY",
        effective_at=NOW - timedelta(days=1),
        asset_class="etf",
        sector="broad_market",
        source="fixture",
    )
    settings = Settings(**{**settings.__dict__, "allow_hedging": True})
    account = account.model_copy(
        update={
            "allow_short": True,
            "allowed_hedge_symbols": ["SPY"],
            "hedge_borrow_rate_annual": {"SPY": 0.03},
        }
    )
    result = optimise(account, batch, market, metadata, request, settings)
    assert "SPY" not in {t["symbol"] for t in result["targets"]}
    account = account.model_copy(update={"broker_tradable_symbols": ["SPY"]})
    result = optimise(account, batch, market, metadata, request, settings)
    assert "SPY" in {t["symbol"] for t in result["targets"]}


def test_an_experimental_strategy_is_held_to_its_own_smaller_cap():
    from dataclasses import replace
    account, batch, market, metadata, request, settings = fixture()
    for opp in batch.opportunities:
        c = opp.contributions[0]
        c.strategy, c.horizon_days, c.bootstrap, c.sample_count = "MinuteReversal", 15 / 1440, True, 0
    full = optimise(account, batch, market, metadata, request, settings)
    capped = optimise(account, batch, market, metadata, request,
                      replace(settings, experimental_strategies="MinuteReversal, Other", experimental_strategy_weight=0.03))
    gross = lambda r: sum(abs(t["weight"]) for t in r["targets"])  # noqa: E731
    assert full["status"] == capped["status"] == "proposed"
    assert gross(full) > 0.05 and gross(capped) <= 0.03 + 1e-6
    assert settings.strategy_cap("CatalystDrift") == settings.max_strategy_weight
