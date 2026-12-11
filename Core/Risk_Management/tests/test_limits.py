"""Each independent limit must reject a previously valid proposal."""
import pytest
from risk_management.contracts import Control
from risk_management.service import RiskService


@pytest.mark.parametrize("field,value,reason", [
    ("max_order_value", 50, "MAX_ORDER_VALUE"),
    ("max_position_value", 50, "MAX_POSITION_VALUE"),
    ("max_position_quantity", 5, "MAX_POSITION_QUANTITY"),
    ("max_gross_fraction", 0.05, "GROSS_EXPOSURE"),
    ("max_net_fraction", 0.05, "NET_EXPOSURE"),
    ("max_symbol_fraction", 0.05, "SYMBOL_CONCENTRATION"),
    ("max_sector_fraction", 0.05, "SECTOR_EXPOSURE"),
    ("max_asset_class_fraction", 0.05, "ASSET_CLASS_EXPOSURE"),
    ("max_strategy_fraction", 0.05, "STRATEGY_EXPOSURE"),
    ("min_daily_volume", 20000, "MIN_VOLUME"),
    ("max_participation_fraction", 0.0005, "MAX_PARTICIPATION"),
    ("max_spread_fraction", 0.0005, "MAX_SPREAD"),
    ("max_slippage_fraction", 0.001, "MAX_SLIPPAGE"),
    ("max_liquidation_days", 0.005, "LIQUIDATION_TIME"),
    ("max_abs_beta", 0.05, "MARKET_BETA"),
    ("max_factor_exposure", 0.05, "FACTOR_EXPOSURE"),
    ("max_stress_loss_fraction", 0.02, "STRESS_LOSS"),
    ("max_annual_volatility", 0.0005, "PORTFOLIO_VOLATILITY"),
    ("max_var_fraction", 0.00001, "VALUE_AT_RISK"),
    ("max_expected_shortfall_fraction", 0.00001, "EXPECTED_SHORTFALL"),
])
def test_independent_limit(tmp_path, limits, snapshot, proposal, field, value, reason):
    strict = limits.model_copy(update={field: value})
    service = RiskService(str(tmp_path / "risk.db"), strict, "s" * 40)
    service.set_state(snapshot)
    service.heartbeat("broker-reconciler")
    service.heartbeat("market-data-db")
    service.control(Control(scope="global", suspended=False, reason="manual", authorizer="operator"))
    result = service.decide(proposal)
    assert result["status"] == "rejected"
    assert reason in result["reasons"]
    service.close()
