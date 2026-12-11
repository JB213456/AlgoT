from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import pytest
from risk_management.contracts import Control, Position
from risk_management.service import RiskService


def test_approve_consume_replay_and_restart(service, proposal, tmp_path, limits):
    result = service.decide(proposal)
    assert result["status"] == "approved"
    assert service.decide(proposal)["decision_id"] == result["decision_id"]
    reopened = RiskService(str(tmp_path / "risk.db"), limits, "s" * 40)
    order = result["approval"]["orders"][0]
    assert reopened.consume(result["decision_id"], result["approval"]["token"], order[0], order)["status"] == "consumed"
    with pytest.raises(ValueError, match="approval"):
        reopened.consume(result["decision_id"], result["approval"]["token"], order[0], order)
    reopened.close()


def test_duplicate_changed_payload_fails(service, proposal):
    assert service.decide(proposal)["status"] == "approved"
    changed = proposal.model_copy(deep=True)
    changed.orders[0].quantity = 20
    with pytest.raises(ValueError, match="changed payload"):
        service.decide(changed)


def test_stale_market_rejected(service, proposal, snapshot):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.instruments[0].as_of -= timedelta(hours=1)
    service.set_state(snapshot)
    proposal.account_report_id = snapshot.report_id
    assert "STALE_MARKET" in service.decide(proposal)["reasons"]


def test_kill_switch_revokes(service, proposal):
    approved = service.decide(proposal)
    service.control(Control(scope="global", suspended=True, reason="incident", authorizer="operator"))
    order = approved["approval"]["orders"][0]
    with pytest.raises(ValueError):
        service.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)
    assert "TRADING_SUSPENDED" in service.decide(proposal.model_copy(update={"proposal_id": "p2"}))["reasons"]


def test_parallel_proposals_reserve_cash_and_position(service, proposal):
    proposals = [proposal.model_copy(deep=True) for _ in range(20)]
    for k, p in enumerate(proposals):
        p.proposal_id = f"parallel-{k}"
        p.orders[0].idempotency_id = f"order-{k}"
        p.orders[0].quantity = 40
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(service.decide, proposals))
    assert sum(r["status"] == "approved" for r in results) == 2
    assert service.db.execute("SELECT SUM(reserved_cash) FROM approvals WHERE status='active'").fetchone()[0] <= 1000


def test_financial_limits(service, proposal):
    proposal.orders[0].quantity = 60
    assert "MAX_ORDER_VALUE" in service.decide(proposal)["reasons"]


def test_state_change_revokes(service, proposal, snapshot):
    approved = service.decide(proposal)
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    service.set_state(snapshot)
    assert service.decide(proposal)["status"] == "rejected"
    order = approved["approval"]["orders"][0]
    with pytest.raises(ValueError):
        service.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)


def test_audit_chain(service, proposal):
    service.decide(proposal)
    rows = service.db.execute("SELECT * FROM decisions ORDER BY seq").fetchall()
    assert len(rows) >= 3
    assert all(rows[k]["previous_hash"] == rows[k-1]["hash"] for k in range(1, len(rows)))


def test_missing_heartbeat_and_corrupt_state_fail_closed(service, proposal):
    service.db.execute("DELETE FROM heartbeats")
    assert "SERVICE_HEARTBEAT_STALE" in service.decide(proposal)["reasons"]
    service.db.execute("UPDATE state SET hash='tampered' WHERE id=1")
    changed = proposal.model_copy(update={"proposal_id": "after-corruption"})
    assert "STATE_UNAVAILABLE" in service.decide(changed)["reasons"]


def test_consumed_reservation_requires_manual_broker_release(service, proposal, snapshot):
    from datetime import datetime, timezone
    approved = service.decide(proposal)
    order = approved["approval"]["orders"][0]
    service.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)
    assert service.db.execute("SELECT reserved_cash FROM approvals WHERE id=?", (approved["decision_id"],)).fetchone()[0] > 0
    with pytest.raises(ValueError, match="broker reconciliation"):
        service.release_consumed(approved["decision_id"], "wrong-report", "cancelled")
    with pytest.raises(ValueError, match="postdate"):
        service.release_consumed(approved["decision_id"], snapshot.broker_report_id, "too early")
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of = datetime.now(timezone.utc) + timedelta(microseconds=1)
    service.set_state(snapshot)
    assert service.release_consumed(approved["decision_id"], snapshot.broker_report_id, "broker confirms no open order")["status"] == "released"


def test_unexpected_position_change_suspends(service, snapshot, proposal):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.positions = [Position(symbol="ABC", quantity=3, strategy="alpha")]
    snapshot.equity_history = [1000, 1030]
    service.set_state(snapshot)
    assert service.db.execute("SELECT suspended FROM controls WHERE scope='global'").fetchone()[0] == 1
    proposal.account_report_id = snapshot.report_id
    assert "TRADING_SUSPENDED" in service.decide(proposal)["reasons"]


def test_drawdown_breach_suspends(service, snapshot):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.cash = 800
    snapshot.equity_history = [1000, 800]
    outcome = service.set_state(snapshot)
    assert "DAILY_LOSS" in outcome["alerts"]
    assert service.db.execute("SELECT suspended FROM controls WHERE scope='global'").fetchone()[0] == 1


def test_policy_change_revokes_and_resuspends(service, proposal, tmp_path, limits):
    assert service.decide(proposal)["status"] == "approved"
    changed = limits.model_copy(update={"max_order_value": 100})
    second = RiskService(str(tmp_path / "risk.db"), changed, "s" * 40)
    assert second.db.execute("SELECT suspended FROM controls WHERE scope='global'").fetchone()[0] == 1
    assert second.db.execute("SELECT COUNT(*) FROM approvals WHERE status='active'").fetchone()[0] == 0
    second.close()


def test_tampered_audit_blocks_approval(service, proposal):
    service.db.execute("UPDATE decisions SET payload='{}' WHERE seq=1")
    with pytest.raises(ValueError, match="audit chain corrupt"):
        service.decide(proposal)


def test_expired_approval_cannot_be_consumed(service, proposal):
    from datetime import datetime, timezone
    approved = service.decide(proposal)
    service.db.execute("UPDATE approvals SET expires_at=? WHERE id=?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), approved["decision_id"]))
    order = approved["approval"]["orders"][0]
    with pytest.raises(ValueError, match="invalid or revoked"):
        service.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)


def test_duplicate_order_id_across_proposals(service, proposal):
    service.decide(proposal)
    changed = proposal.model_copy(update={"proposal_id": "different-proposal"})
    assert "DUPLICATE_ORDER" in service.decide(changed)["reasons"]


def test_liquidity_deterioration_suspends_symbol(service, snapshot, proposal):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.instruments[0].daily_volume = 1000
    service.set_state(snapshot)
    proposal.account_report_id = snapshot.report_id
    assert "TRADING_SUSPENDED" in service.decide(proposal)["reasons"]


def test_unknown_broker_order_suspends_globally(service, snapshot):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.broker_open_order_ids = ["unknown-broker-order"]
    service.set_state(snapshot)
    assert service.db.execute("SELECT reason FROM controls WHERE scope='global'").fetchone()[0] == "unknown broker order"


def test_monitor_rejects_missing_heartbeat_and_revokes(service, proposal):
    approved = service.decide(proposal)
    service.db.execute("DELETE FROM heartbeats")
    result = service.monitor_once()
    assert "SERVICE_HEARTBEAT_STALE" in result["reasons"]
    assert service.db.execute("SELECT status FROM approvals WHERE id=?", (approved["decision_id"],)).fetchone()[0] == "revoked"


def test_strategy_suspension_covers_contributions(service, proposal):
    service.control(Control(scope="strategy", key="alpha", suspended=True, reason="strategy loss", authorizer="operator"))
    assert "TRADING_SUSPENDED" in service.decide(proposal)["reasons"]


def test_emergency_cancel_request_is_durable_and_acknowledged(service):
    issued = service.request_cancellation("incident")
    assert service.cancellation_requests()[0]["id"] == issued["request_id"]
    assert service.acknowledge_cancellation(issued["request_id"])["status"] == "acknowledged"
    assert service.cancellation_requests() == []
    with pytest.raises(ValueError):
        service.acknowledge_cancellation(issued["request_id"])


def test_pending_sell_cannot_create_buying_power_or_sell_unheld_shares(tmp_path, limits, snapshot, proposal):
    from risk_management.contracts import Position
    snapshot.cash = 200
    snapshot.positions = [Position(symbol="ABC", quantity=80, strategy="alpha")]
    snapshot.equity_history = [1000, 1000]
    service = RiskService(str(tmp_path / "sell.db"), limits.model_copy(update={"max_order_value": 1000}), "s" * 40)
    service.set_state(snapshot)
    service.heartbeat("broker-reconciler")
    service.heartbeat("market-data-db")
    service.control(Control(scope="global", suspended=False, reason="manual", authorizer="operator"))
    sell = proposal.model_copy(deep=True)
    sell.orders[0].side = "sell"
    sell.orders[0].quantity = 50
    assert service.decide(sell)["status"] == "approved"
    second_sell = proposal.model_copy(deep=True)
    second_sell.proposal_id = "second-sell"
    second_sell.orders[0].idempotency_id = "second-sell-order"
    second_sell.orders[0].side = "sell"
    second_sell.orders[0].quantity = 40
    assert "SHORT_RESTRICTED" in service.decide(second_sell)["reasons"]
    buy = proposal.model_copy(deep=True)
    buy.proposal_id = "buy-after-unfilled-sell"
    buy.orders[0].idempotency_id = "buy-after-unfilled-sell-order"
    buy.orders[0].quantity = 10
    assert "INSUFFICIENT_CASH_OR_RESERVATION" not in service.decide(buy)["reasons"]  # cash is 200
    buy.orders[0].quantity = 20
    buy.proposal_id = "large-buy-after-unfilled-sell"
    buy.orders[0].idempotency_id = "large-buy-after-unfilled-sell-order"
    assert "INSUFFICIENT_CASH_OR_RESERVATION" in service.decide(buy)["reasons"]
    service.close()


def test_strategy_drawdown_suspends_strategy(service, snapshot):
    snapshot.report_id = "report-2"
    snapshot.broker_report_id = "broker-2"
    snapshot.as_of += timedelta(seconds=1)
    snapshot.strategy_equity["alpha"] = 600
    service.set_state(snapshot)
    row = service.db.execute("SELECT suspended FROM controls WHERE scope='strategy' AND key='alpha'").fetchone()
    assert row[0] == 1


def test_signing_key_rotation_invalidates_old_token(service, proposal, tmp_path, limits):
    approved = service.decide(proposal)
    rotated = RiskService(str(tmp_path / "risk.db"), limits, "new-signing-key" * 4)
    order = approved["approval"]["orders"][0]
    with pytest.raises(ValueError, match="approval invalid"):
        rotated.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)
    rotated.close()


def test_operator_reduction_mode_allows_only_conservative_sells(tmp_path, limits, snapshot, proposal):
    from risk_management.contracts import Position
    snapshot.cash = 200
    snapshot.positions = [Position(symbol="ABC", quantity=80, strategy="alpha")]
    snapshot.equity_history = [1200, 1000]
    snapshot.daily_start_equity = 1200
    service = RiskService(str(tmp_path / "reduce.db"), limits, "s" * 40)
    outcome = service.set_state(snapshot)
    assert "DAILY_LOSS" in outcome["alerts"]
    service.heartbeat("broker-reconciler")
    service.heartbeat("market-data-db")
    assert service.enable_reduction_mode("operator-authorized reduction")["status"] == "reduce_only"
    sell = proposal.model_copy(deep=True)
    sell.orders[0].side = "sell"
    assert service.decide(sell)["status"] == "approved"
    buy = proposal.model_copy(deep=True)
    buy.proposal_id = "buy-in-reduction-mode"
    buy.orders[0].idempotency_id = "buy-in-reduction-mode"
    assert "TRADING_SUSPENDED" in service.decide(buy)["reasons"]
    service.close()


def test_reduction_mode_policy_must_authorize(tmp_path, limits, snapshot):
    policy = limits.model_copy(update={"reduction_policy": "block_all"})
    service = RiskService(str(tmp_path / "no-reduce.db"), policy, "s" * 40)
    service.set_state(snapshot)
    with pytest.raises(ValueError, match="prohibited"):
        service.enable_reduction_mode("attempt")
    service.close()


def test_execution_report_cannot_overfill_approved_order(service, proposal):
    from datetime import datetime, timezone
    from risk_management.contracts import Fill
    approved = service.decide(proposal)
    order = approved["approval"]["orders"][0]
    service.consume(approved["decision_id"], approved["approval"]["token"], order[0], order)
    first = Fill(fill_id="fill-1", approval_id=approved["decision_id"], order_id=order[0], symbol="ABC", side="buy", quantity=6, price=10, executed_at=datetime.now(timezone.utc))
    assert service.fill(first)["status"] == "recorded"
    assert service.get_fill("fill-1")["fill"]["order_id"] == order[0]
    with pytest.raises(ValueError, match="unknown execution"):
        service.get_fill("missing-fill")
    with pytest.raises(ValueError, match="duplicate execution"):
        service.fill(first)
    second = first.model_copy(update={"fill_id": "fill-2", "quantity": 5})
    with pytest.raises(ValueError, match="exceeds approved"):
        service.fill(second)


def test_pending_strategy_capacity_is_reserved(tmp_path, limits, snapshot, proposal):
    policy = limits.model_copy(update={"max_strategy_fraction": 0.15})
    service = RiskService(str(tmp_path / "strategy.db"), policy, "s" * 40)
    service.set_state(snapshot)
    service.heartbeat("broker-reconciler")
    service.heartbeat("market-data-db")
    service.control(Control(scope="global", suspended=False, reason="manual", authorizer="operator"))
    assert service.decide(proposal)["status"] == "approved"
    second = proposal.model_copy(deep=True)
    second.proposal_id = "strategy-second"
    second.orders[0].idempotency_id = "strategy-order-second"
    assert "STRATEGY_EXPOSURE" in service.decide(second)["reasons"]
    service.close()
