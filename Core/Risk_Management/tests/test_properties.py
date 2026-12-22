"""Property checks over generated order sizes and suspension states."""
from hypothesis import given, settings, HealthCheck, strategies as st
from uuid import uuid4
from risk_management.contracts import Control


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=40)
@given(st.floats(min_value=51, max_value=1000, allow_nan=False, allow_infinity=False))
def test_any_order_over_cap_rejected(service, proposal, quantity):
    proposal.proposal_id = uuid4().hex
    proposal.orders[0].idempotency_id = uuid4().hex
    proposal.orders[0].quantity = quantity
    result = service.decide(proposal)
    assert result["status"] == "rejected"
    assert "MAX_ORDER_VALUE" in result["reasons"]


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=40)
@given(st.floats(min_value=1, max_value=40, allow_nan=False, allow_infinity=False))
def test_no_approval_when_global_suspended(service, proposal, quantity):
    service.control(Control(scope="global", suspended=True, reason="property", authorizer="operator"))
    proposal.proposal_id = uuid4().hex
    proposal.orders[0].idempotency_id = uuid4().hex
    proposal.orders[0].quantity = quantity
    assert "TRADING_SUSPENDED" in service.decide(proposal)["reasons"]
