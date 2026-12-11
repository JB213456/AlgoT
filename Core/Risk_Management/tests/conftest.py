from datetime import datetime, timezone, timedelta
import pytest
from risk_management.contracts import Limits, Snapshot, Proposal, Control
from risk_management.service import RiskService


@pytest.fixture
def limits():
    return Limits.model_validate(dict(max_order_value=500, max_position_value=900, max_position_quantity=100, max_gross_fraction=0.9, max_net_fraction=0.9, max_symbol_fraction=0.8, max_sector_fraction=0.9, max_asset_class_fraction=0.9, max_strategy_fraction=0.9, max_leverage=1, max_daily_loss_fraction=0.1, max_weekly_loss_fraction=0.2, max_drawdown_fraction=0.3, max_strategy_drawdown_fraction=0.3, min_daily_volume=1000, min_volume_ratio=0.5, max_participation_fraction=0.1, max_spread_fraction=0.02, max_slippage_fraction=0.05, max_liquidation_days=5, max_market_age_seconds=300, max_account_age_seconds=300, max_approval_seconds=60, max_heartbeat_age_seconds=300, required_services=["broker-reconciler", "market-data-db"], max_annual_volatility=1, max_abs_beta=2, max_var_fraction=0.1, max_expected_shortfall_fraction=0.1, max_correlation=1, max_factor_exposure=2, max_stress_loss_fraction=0.5, allowed_asset_classes=["equity"], allowed_symbols=["ABC"], allowed_strategies=["alpha"], allow_short=False, reduction_policy="manual_reduce_only"))


@pytest.fixture
def snapshot():
    now = datetime.now(timezone.utc)
    return Snapshot.model_validate(dict(report_id="report-1", portfolio_account_version=1, as_of=now, cash=1000, positions=[], instruments=[dict(symbol="ABC", price=10, as_of=now, asset_class="equity", sector="tech", daily_volume=10000, spread_fraction=0.001, beta=1, factors={"market": 1}, returns=[0.001, -0.001] * 40, tradable=True)], equity_history=[1000, 1000], daily_start_equity=1000, weekly_start_equity=1000, strategy_peak_equity={"alpha": 1000}, strategy_equity={"alpha": 1000}, broker_reconciled=True, broker_report_id="broker-1", broker_open_order_ids=[]))


@pytest.fixture
def proposal(snapshot):
    now = datetime.now(timezone.utc)
    return Proposal.model_validate(dict(contract_version="1", proposal_id="p1", created_at=now, expires_at=now + timedelta(minutes=2), request={}, account_report_id=snapshot.report_id, account_version=1, orders=[dict(symbol="ABC", side="buy", quantity=10, reference_price=10, estimated_cost=1, strategy="alpha", idempotency_id="order-1")], portfolio={}, risk_required=True, execution_authorized=False))


@pytest.fixture
def service(tmp_path, limits, snapshot):
    risk = RiskService(str(tmp_path / "risk.db"), limits, "s" * 40)
    risk.set_state(snapshot)
    risk.heartbeat("broker-reconciler")
    risk.heartbeat("market-data-db")
    risk.control(Control(scope="global", suspended=False, reason="manual review", authorizer="operator"))
    yield risk
    risk.close()
