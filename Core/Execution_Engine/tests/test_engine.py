from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
import sqlite3
import pytest
from execution_engine.service import ExecutionService


class Broker:
    def __init__(self):
        self.sent = []
        self.rows = {}
        self.fail = False
        self.cash = "10000"
        self.position_rows = []
        self.activity_rows = []

    def account(self): return {"id": "paper-1", "status": "ACTIVE", "cash": self.cash, "buying_power": "10000"}
    def positions(self): return self.position_rows
    def asset(self, symbol): return {"class": "us_equity", "tradable": True, "status": "active"}
    def orders(self): return list(self.rows.values())
    def order(self, client_id): return self.rows.get(client_id)
    def fills(self, broker_id): return [row for row in self.activity_rows if row["order_id"] == broker_id]
    def submit(self, body):
        self.sent.append(body)
        if self.fail:
            self.rows[body["client_order_id"]] = {**body, "id": "broker-1", "status": "accepted", "filled_qty": "0"}
            raise TimeoutError("accepted but response lost")
        row = {**body, "id": "broker-1", "status": "accepted", "filled_qty": "0"}
        self.rows[body["client_order_id"]] = row
        return row
    def cancel(self, broker_id):
        self.rows["order-1"]["status"] = "canceled"


class Risk:
    def __init__(self):
        self.consumed = set()
        self.available = True
        self.reported = []
        self.requests = []
        self.acknowledged = []
    def approval(self, proposal):
        if not self.available:
            raise TimeoutError("risk unavailable")
        return {"contract_version": "1", "proposal_id": proposal, "status": "approved", "decision_id": "approval-1", "approval": {"token": "signed", "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(), "execution_policy": "limit_only", "orders": [["order-1", "AAPL", "buy", 2, 100, "alpha", {"alpha": 1}]]}}
    def consume(self, approval_id, token, order):
        if not self.available:
            raise TimeoutError("risk unavailable")
        if order[0] in self.consumed:
            raise ValueError("replay")
        self.consumed.add(order[0])
        return {"status": "consumed", "approval_id": approval_id, "order_id": order[0]}
    def report(self, fill):
        self.reported.append(fill)
        return {"status": "recorded"}
    def fill_status(self, fill_id):
        found = next((fill for fill in self.reported if fill["fill_id"] == fill_id), None)
        return {"status": "recorded", "fill": found} if found else None
    def cancel_requests(self): return self.requests
    def cancel_ack(self, request_id):
        self.acknowledged.append(request_id)
        self.requests = [request for request in self.requests if request["id"] != request_id]


@pytest.fixture
def engine(tmp_path):
    broker, risk = Broker(), Risk()
    service = ExecutionService(str(tmp_path / "orders.sqlite"), broker, risk, True, "paper-1")
    service.resume()
    return service, broker, risk


def test_approved_order_and_idempotency(engine):
    service, broker, risk = engine
    assert service.submit("proposal-1", "order-1")["state"] == "accepted"
    assert service.submit("proposal-1", "order-1")["state"] == "accepted"
    assert len(broker.sent) == 1
    assert risk.consumed == {"order-1"}
    assert broker.sent[0]["type"] == "limit"
    assert broker.sent[0]["limit_price"] == "100"


def test_risk_unavailable_fails_closed(engine):
    service, broker, risk = engine
    risk.available = False
    with pytest.raises(TimeoutError):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_ambiguous_submission_and_restart_never_resends(engine, tmp_path):
    service, broker, risk = engine
    broker.fail = True
    with pytest.raises(TimeoutError):
        service.submit("proposal-1", "order-1")
    assert service.suspended()
    assert service.reconcile()["discrepancies"] == []
    reopened = ExecutionService(str(tmp_path / "orders.sqlite"), broker, risk, True, "paper-1")
    assert reopened.submit("proposal-1", "order-1")["state"] == "accepted"
    assert len(broker.sent) == 1


def test_concurrent_same_id_submits_once(engine):
    service, broker, _ = engine
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: service.submit("proposal-1", "order-1"), range(20)))
    assert len(results) == 20
    assert len(broker.sent) == 1


def test_cancel_when_risk_unavailable(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    risk.available = False
    assert service.cancel("order-1")["status"] == "pending_cancel"
    assert service.reconcile()["discrepancies"] == []
    assert service.status("order-1")["state"] == "canceled"


def test_untracked_activity_suspends(engine):
    service, broker, _ = engine
    broker.rows["rogue"] = {"client_order_id": "rogue", "status": "accepted", "id": "x"}
    assert "unexpected_broker_order" in service.reconcile()["discrepancies"]
    assert service.suspended()


def test_fill_duplicate_and_limit_guard(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    event = {"event": "partial_fill", "execution_id": "fill-1", "qty": "1", "price": "99", "timestamp": datetime.now(timezone.utc).isoformat(), "order": {**broker.rows["order-1"], "status": "partially_filled"}}
    service.trade_update(event)
    service.trade_update(event)
    assert len(risk.reported) == 1
    event["execution_id"] = "fill-2"
    event["price"] = "101"
    with pytest.raises(ValueError):
        service.trade_update(event)
    assert service.suspended()


def test_conflicting_duplicate_execution_id_suspends(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    order = {**broker.rows["order-1"], "status": "partially_filled", "filled_qty": "1"}
    event = {"event": "partial_fill", "execution_id": "fill-1", "qty": "1", "price": "99", "order": order}
    service.trade_update(event)
    with pytest.raises(ValueError, match="conflicting duplicate"):
        service.trade_update({**event, "price": "98"})
    assert service.suspended()
    assert len(risk.reported) == 1


def test_quality_preserves_partial_fill_history_after_completion(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    first = {**broker.rows["order-1"], "status": "partially_filled", "filled_qty": "1"}
    service.trade_update({"event": "partial_fill", "execution_id": "fill-1", "qty": "1", "price": "99", "order": first})
    final = {**broker.rows["order-1"], "status": "filled", "filled_qty": "2"}
    service.trade_update({"event": "fill", "execution_id": "fill-2", "qty": "1", "price": "99", "order": final})
    quality = service.quality()
    assert quality["fill_rate"] == 1
    assert quality["share_fill_rate"] == 1
    assert quality["partially_filled_orders"] == 1
    assert quality["multi_fill_orders"] == 1


def test_invalid_risk_fill_acknowledgement_stays_unconfirmed(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    risk.report = lambda _fill: {"status": "pending"}
    order = {**broker.rows["order-1"], "status": "partially_filled", "filled_qty": "1"}
    with pytest.raises(ValueError, match="acknowledgement"):
        service.trade_update({"event": "partial_fill", "execution_id": "fill-1", "qty": "1", "price": "99", "order": order})
    assert service.suspended()
    assert service.db.execute("SELECT risk_reported FROM fills WHERE fill_id='fill-1'").fetchone()[0] == 0


def test_audit_tamper_blocks_submission(engine):
    service, broker, _ = engine
    with pytest.raises(sqlite3.DatabaseError, match="immutable audit"):
        service.db.execute("UPDATE audit SET event='forged' WHERE seq=1")
    service.db.execute("DROP TRIGGER audit_no_update")
    service.db.execute("UPDATE audit SET event='forged' WHERE seq=1")
    with pytest.raises(RuntimeError):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_approval_consume_timeout_never_submits(engine):
    service, broker, risk = engine
    def timeout(*args):
        raise TimeoutError("consume response lost")
    risk.consume = timeout
    with pytest.raises(TimeoutError):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []
    assert service.status("order-1")["state"] == "approval_uncertain"
    assert "approval_or_submission_uncertain" in service.reconcile()["discrepancies"]


def test_expired_approval_rejected(engine):
    service, broker, risk = engine
    original = risk.approval
    def expired(proposal):
        result = original(proposal)
        result["approval"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        return result
    risk.approval = expired
    with pytest.raises(ValueError, match="expired"):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_broker_parameter_change_suspends(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    broker.rows["order-1"]["qty"] = "3"
    assert "broker_order_parameters_mismatch" in service.reconcile()["discrepancies"]
    assert service.suspended()


def test_out_of_order_status_does_not_regress_partial_fill(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    order = dict(broker.rows["order-1"])
    service.trade_update({"event": "partial_fill", "execution_id": "fill-1", "qty": "1", "price": "99", "timestamp": datetime.now(timezone.utc).isoformat(), "order": {**order, "status": "partially_filled", "filled_qty": "1"}})
    service.trade_update({"event": "new", "order": {**order, "status": "accepted", "filled_qty": "0"}})
    assert service.status("order-1")["state"] == "partially_filled"
    assert service.status("order-1")["filled_qty"] == "1"


def test_external_cash_change_suspends(engine):
    service, broker, _ = engine
    broker.cash = "9999"
    assert "cash_mismatch" in service.reconcile()["discrepancies"]
    assert service.suspended()


def test_trade_correction_requires_manual_review(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    with pytest.raises(ValueError, match="correction"):
        service.trade_update({"event": "trade_bust", "order": broker.rows["order-1"]})
    assert service.suspended()


def test_revoked_approval_never_reaches_broker(engine):
    service, broker, risk = engine
    original = risk.approval
    def revoked(proposal):
        result = original(proposal)
        result["status"] = "rejected"
        result["approval"] = None
        return result
    risk.approval = revoked
    with pytest.raises(ValueError, match="approval unavailable"):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_reconciliation_recovers_missed_fill_from_broker_activity(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    broker.rows["order-1"].update(status="filled", filled_qty="2")
    broker.activity_rows = [{"activity_type": "FILL", "order_id": "broker-1", "id": "activity-1", "qty": "2", "price": "99", "transaction_time": datetime.now(timezone.utc).isoformat()}]
    broker.position_rows = [{"symbol": "AAPL", "qty": "2"}]
    broker.cash = "9802"
    assert service.reconcile()["discrepancies"] == []
    assert service.status("order-1")["state"] == "filled"
    assert len(risk.reported) == 1
    assert service.quality()["price_improvement_vs_approved_limit_bps"] == 100


def test_mixed_stream_and_activity_ids_do_not_duplicate_fill(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    first = {**broker.rows["order-1"], "status": "partially_filled", "filled_qty": "1"}
    service.trade_update({"event": "partial_fill", "execution_id": "stream-id", "qty": "1", "price": "99", "timestamp": datetime.now(timezone.utc).isoformat(), "order": first})
    broker.rows["order-1"].update(status="filled", filled_qty="2")
    broker.activity_rows = [
        {"activity_type": "FILL", "order_id": "broker-1", "id": "activity-1", "qty": "1", "price": "99", "transaction_time": datetime.now(timezone.utc).isoformat()},
        {"activity_type": "FILL", "order_id": "broker-1", "id": "activity-2", "qty": "1", "price": "99", "transaction_time": datetime.now(timezone.utc).isoformat()},
    ]
    broker.position_rows = [{"symbol": "AAPL", "qty": "2"}]
    broker.cash = "9802"
    result = service.reconcile()
    assert "unmatched_fill_activity" in result["discrepancies"]
    assert len(risk.reported) == 1
    assert service.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 1
    assert service.suspended()


def test_fill_price_discrepancy_suspends(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    order = {**broker.rows["order-1"], "status": "partially_filled", "filled_qty": "1"}
    service.trade_update({"event": "partial_fill", "execution_id": "stream-id", "qty": "1", "price": "99", "timestamp": datetime.now(timezone.utc).isoformat(), "order": order})
    broker.rows["order-1"].update(status="partially_filled", filled_qty="1")
    broker.activity_rows = [{"activity_type": "FILL", "order_id": "broker-1", "id": "activity-1", "qty": "1", "price": "98", "transaction_time": datetime.now(timezone.utc).isoformat()}]
    broker.position_rows = [{"symbol": "AAPL", "qty": "1"}]
    broker.cash = "9902"
    assert "fill_detail_mismatch" in service.reconcile()["discrepancies"]


def test_risk_emergency_cancels_and_acknowledges(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    risk.requests = [{"id": "emergency-1", "reason": "operator stop"}]
    service.emergency_cancellations()
    assert broker.rows["order-1"]["status"] == "canceled"
    assert risk.acknowledged == ["emergency-1"]
    assert service.suspended()


def test_unexpected_position_suspends(engine):
    service, broker, _ = engine
    broker.position_rows = [{"symbol": "AAPL", "qty": "1"}]
    assert "position_mismatch" in service.reconcile()["discrepancies"]
    assert service.suspended()


def test_replacement_waits_for_cancel_and_new_risk_approval(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    with pytest.raises(ValueError, match="pending broker cancellation"):
        service.replace("order-1", "proposal-2", "order-2")
    assert len(broker.sent) == 1
    def second_approval(proposal):
        return {"contract_version": "1", "proposal_id": proposal, "status": "approved", "decision_id": "approval-2", "approval": {"token": "signed-2", "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(), "execution_policy": "limit_only", "orders": [["order-2", "AAPL", "buy", 1, 99, "alpha", {"alpha": 1}]]}}
    risk.approval = second_approval
    assert service.replace("order-1", "proposal-2", "order-2")["state"] == "accepted"
    assert len(broker.sent) == 2
    assert broker.sent[-1]["qty"] == "1"


def test_marketable_limit_uses_fresh_quote_and_exact_risk_price(engine):
    service, broker, _ = engine
    class Market:
        def quote(self, symbol):
            return {"symbol": symbol, "provider": "alpaca", "source": "live", "asset_class": "equity", "timestamp": datetime.now(timezone.utc).isoformat(), "bid_price": 99.8, "ask_price": 99.9, "bid_size": 10, "ask_size": 10}
    service.market = Market()
    assert service.submit("proposal-1", "order-1", "marketable_limit")["execution_style"] == "marketable_limit"
    assert broker.sent[0]["limit_price"] == "100"
    assert broker.sent[0]["type"] == "limit"
    assert service.status("order-1")["arrival_mid"] == "99.85"
    broker.rows["order-1"].update(status="filled", filled_qty="2")
    service.trade_update({"event": "fill", "execution_id": "marketable-fill", "qty": "2", "price": "99.90", "timestamp": datetime.now(timezone.utc).isoformat(), "order": broker.rows["order-1"]})
    assert round(service.quality()["executed_slippage_vs_arrival_mid_bps"], 2) == 5.01


def test_stale_marketable_quote_fails_before_risk_consume(engine):
    service, broker, risk = engine
    class Market:
        def quote(self, symbol):
            return {"symbol": symbol, "provider": "alpaca", "source": "live", "asset_class": "equity", "timestamp": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(), "bid_price": 99.8, "ask_price": 99.9, "bid_size": 10, "ask_size": 10}
    service.market = Market()
    with pytest.raises(ValueError, match="stale"):
        service.submit("proposal-1", "order-1", "marketable_limit")
    assert broker.sent == []
    assert risk.consumed == set()


def test_proposal_path_cannot_escape_risk_approval_endpoint(engine):
    service, broker, risk = engine
    with pytest.raises(ValueError, match="invalid proposal"):
        service.submit("../emergency/cancel-request", "order-1")
    assert broker.sent == []
    assert risk.consumed == set()


def test_marketable_limit_requires_displayed_liquidity(engine):
    service, broker, risk = engine
    class Market:
        def quote(self, symbol):
            return {"symbol": symbol, "provider": "alpaca", "source": "live", "asset_class": "equity", "timestamp": datetime.now(timezone.utc).isoformat(), "bid_price": 99.8, "ask_price": 99.9, "bid_size": 10, "ask_size": 1}
    service.market = Market()
    with pytest.raises(ValueError, match="displayed quote size"):
        service.submit("proposal-1", "order-1", "marketable_limit")
    assert broker.sent == []
    assert risk.consumed == set()


def test_terminal_state_cannot_regress_or_change(engine):
    service, broker, _ = engine
    service.submit("proposal-1", "order-1")
    order = dict(broker.rows["order-1"])
    service.record("order-1", "filled", {**order, "status": "filled", "filled_qty": "2"})
    service.record("order-1", "accepted", {**order, "status": "accepted", "filled_qty": "0"})
    assert service.status("order-1")["state"] == "filled"
    with pytest.raises(ValueError, match="contradictory terminal"):
        service.record("order-1", "canceled", {**order, "status": "canceled", "filled_qty": "2"})
    assert service.suspended()


def test_mismatched_risk_response_cannot_authorize_order(engine):
    service, broker, risk = engine
    original = risk.approval
    def wrong(proposal):
        result = original(proposal)
        result["proposal_id"] = "another-proposal"
        return result
    risk.approval = wrong
    with pytest.raises(ValueError, match="approval unavailable"):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_approved_symbol_cannot_escape_broker_asset_path(engine):
    service, broker, risk = engine
    original = risk.approval
    def malformed(proposal):
        result = original(proposal)
        result["approval"]["orders"][0][1] = "AAPL/../orders"
        return result
    risk.approval = malformed
    with pytest.raises(ValueError, match="equity symbol"):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []


def test_crash_after_risk_consume_before_broker_post_never_resubmits(engine, tmp_path):
    service, broker, risk = engine
    original = service.record
    def crash(client_id, state, broker_order=None):
        original(client_id, state, broker_order)
        if state == "submitting":
            raise RuntimeError("simulated process death")
    service.record = crash
    with pytest.raises(RuntimeError, match="process death"):
        service.submit("proposal-1", "order-1")
    assert broker.sent == []
    assert risk.consumed == {"order-1"}
    reopened = ExecutionService(str(tmp_path / "orders.sqlite"), broker, risk, True, "paper-1")
    assert "missing_broker_order" in reopened.reconcile()["discrepancies"]
    assert reopened.submit("proposal-1", "order-1")["state"] == "submitting"
    assert broker.sent == []


def test_cross_connection_race_cannot_submit_twice(engine, tmp_path):
    service, broker, risk = engine
    second = ExecutionService(str(tmp_path / "orders.sqlite"), broker, risk, True, "paper-1")
    barrier = threading.Barrier(2)
    original = risk.approval
    def synchronized(proposal):
        result = original(proposal)
        barrier.wait(timeout=3)
        return result
    risk.approval = synchronized
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda s: _attempt_submit(s), [service, second]))
    assert len(broker.sent) == 1
    assert sum(outcome == "accepted" for outcome in outcomes) == 1


def test_timeout_without_visible_broker_order_remains_quarantined(engine):
    service, broker, _ = engine
    def timeout(body):
        broker.sent.append(body)
        raise TimeoutError("outcome unknown")
    broker.submit = timeout
    with pytest.raises(TimeoutError):
        service.submit("proposal-1", "order-1")
    assert "missing_broker_order" in service.reconcile()["discrepancies"]
    assert service.submit("proposal-1", "order-1")["state"] == "submission_uncertain"
    assert len(broker.sent) == 1


def test_ambiguous_risk_fill_report_is_confirmed_read_only(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    original = risk.report
    def stored_then_timeout(fill):
        original(fill)
        raise TimeoutError("response lost")
    risk.report = stored_then_timeout
    broker.rows["order-1"].update(status="filled", filled_qty="2")
    event = {"event": "fill", "execution_id": "fill-1", "qty": "2", "price": "99", "timestamp": datetime.now(timezone.utc).isoformat(), "order": broker.rows["order-1"]}
    with pytest.raises(TimeoutError):
        service.trade_update(event)
    broker.activity_rows = [{"activity_type": "FILL", "order_id": "broker-1", "id": "activity-1", "qty": "2", "price": "99", "transaction_time": event["timestamp"]}]
    broker.position_rows = [{"symbol": "AAPL", "qty": "2"}]
    broker.cash = "9802"
    assert service.reconcile()["discrepancies"] == []
    assert service.db.execute("SELECT risk_reported FROM fills").fetchone()[0] == 1
    assert len(risk.reported) == 1


def test_unconfirmed_risk_fill_report_blocks_resume(engine):
    service, broker, risk = engine
    service.submit("proposal-1", "order-1")
    def lost(fill):
        raise TimeoutError("Risk did not record")
    risk.report = lost
    broker.rows["order-1"].update(status="filled", filled_qty="2")
    at = datetime.now(timezone.utc).isoformat()
    with pytest.raises(TimeoutError):
        service.trade_update({"event": "fill", "execution_id": "fill-1", "qty": "2", "price": "99", "timestamp": at, "order": broker.rows["order-1"]})
    broker.activity_rows = [{"activity_type": "FILL", "order_id": "broker-1", "id": "activity-1", "qty": "2", "price": "99", "transaction_time": at}]
    broker.position_rows = [{"symbol": "AAPL", "qty": "2"}]
    broker.cash = "9802"
    assert "risk_fill_report_unconfirmed" in service.reconcile()["discrepancies"]
    with pytest.raises(ValueError):
        service.resume()


def _attempt_submit(service):
    try:
        return service.submit("proposal-1", "order-1")["state"]
    except Exception as exc:
        return type(exc).__name__


def test_repeated_suspend_audits_only_the_transition(engine):
    service, _, _ = engine
    def count():
        return service.db.execute("SELECT COUNT(*) FROM audit WHERE event='suspend'").fetchone()[0]
    before = count()
    for _ in range(3):
        service.suspend("reconciliation discrepancy")
    assert service.suspended() and count() == before + 1


def test_portfolio_manager_sha256_client_ids_are_accepted(tmp_path):
    """Portfolio Manager's idempotency_id (the client ID Risk approves) is a
    64-character sha256 hex digest; a 48-character cap rejected every order."""
    client_id = "f" * 64

    class Sha256Risk(Risk):
        def approval(self, proposal):
            grant = super().approval(proposal)
            grant["approval"]["orders"][0][0] = client_id
            return grant

    broker = Broker()
    service = ExecutionService(str(tmp_path / "orders.sqlite"), broker, Sha256Risk(), True, "paper-1")
    service.resume()
    assert service.submit("proposal-1", client_id)["state"] == "accepted"
    assert broker.sent[0]["client_order_id"] == client_id
