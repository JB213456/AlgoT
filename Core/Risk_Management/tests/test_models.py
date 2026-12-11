import math
import pytest
from risk_management.contracts import Limits, Position
from risk_management.models import metrics


def test_historical_tail_loss_and_beta(snapshot):
    snapshot.positions = [Position(symbol="ABC", quantity=50, strategy="alpha")]
    snapshot.equity_history = [1000, 1500]
    result = metrics(snapshot)
    assert math.isclose(result["equity"], 1500)
    assert math.isclose(result["beta"], 1 / 3)
    assert math.isclose(result["var_95_fraction"], 0.001 / 3)
    assert math.isclose(result["expected_shortfall_95_fraction"], 0.001 / 3)
    assert math.isclose(result["gross_fraction"], 1 / 3)
    assert result["stress_pnl"]["all_positions_down_30pct"] == -150


def test_nonfinite_limits_rejected(limits):
    with pytest.raises(ValueError):
        Limits.model_validate({**limits.model_dump(), "max_order_value": math.inf})


def test_degenerate_active_returns_fail_closed(snapshot):
    from risk_management.contracts import Position
    snapshot.positions = [Position(symbol="ABC", quantity=1, strategy="alpha")]
    snapshot.equity_history = [1010, 1010]
    snapshot.instruments[0].returns = [0.0] * 80
    with pytest.raises(ValueError, match="degenerate"):
        metrics(snapshot)
