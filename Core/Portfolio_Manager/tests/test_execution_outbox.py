import json
from datetime import datetime, timedelta, timezone

import httpx

from portfolio_manager.risk import RiskDecision
from portfolio_manager.execution import MAX_ATTEMPTS, ExecutionGateway
from portfolio_manager.store import Store


def _approved(store, proposal_id="p1", ids=("a" * 64, "b" * 64), expires=timedelta(hours=1)):
    payload = {"proposal_id": proposal_id, "expires_at": (datetime.now(timezone.utc) + expires).isoformat(),
               "orders": [{"idempotency_id": i, "symbol": "SPY", "side": "buy", "quantity": 1} for i in ids]}
    store.db.execute(
        "INSERT INTO proposals(proposal_id,request_id,created_at,payload,status,reserved_cash) VALUES (?,?,?,?,?,0)",
        (proposal_id, "r-" + proposal_id, datetime.now(timezone.utc).isoformat(), json.dumps(payload), "approved"))


def _gateway(handler):
    return ExecutionGateway("http://exec", "key", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_each_approved_order_is_submitted_once(tmp_path):
    store, calls = Store(tmp_path / "p.sqlite3"), []
    _approved(store)

    def handler(request):
        body = json.loads(request.content)
        calls.append((body["proposal_id"], body["client_order_id"], body["style"], request.headers["X-API-Key"]))
        return httpx.Response(200, json={"state": "new"})

    gw = _gateway(handler)
    assert gw.dispatch_approved(store) == {"accepted": 2, "failed": 0}
    assert calls == [("p1", "a" * 64, "limit", "key"), ("p1", "b" * 64, "limit", "key")]
    assert gw.dispatch_approved(store) == {"accepted": 0, "failed": 0}  # accepted orders are not resent
    assert store.submission("a" * 64)["execution_state"] == "new"


def test_a_rejected_order_is_retried_then_given_up(tmp_path):
    store = Store(tmp_path / "p.sqlite3")
    _approved(store, ids=("c" * 64,))
    gw = _gateway(lambda request: httpx.Response(409, json={"detail": "order unavailable"}))
    for _ in range(MAX_ATTEMPTS):
        assert gw.dispatch_approved(store) == {"accepted": 0, "failed": 1}
    assert gw.dispatch_approved(store) == {"accepted": 0, "failed": 0}
    assert store.submission("c" * 64)["attempts"] == MAX_ATTEMPTS


def test_expired_and_unapproved_proposals_are_not_submitted(tmp_path):
    store = Store(tmp_path / "p.sqlite3")
    _approved(store, "old", ids=("d" * 64,), expires=timedelta(seconds=-1))
    _approved(store, "pending", ids=("e" * 64,))
    store.db.execute("UPDATE proposals SET status='pending_risk' WHERE proposal_id='pending'")
    assert store.unsubmitted_orders() == []


def test_app_outbox_cycle_hands_approved_orders_to_execution(tmp_path):
    from portfolio_manager.api import create_app
    from portfolio_manager.config import Settings

    class Gateway:
        calls = 0

        def dispatch_pending(self, store):
            return {}

        def dispatch_approved(self, store):
            Gateway.calls += 1
            return {"accepted": 0, "failed": 0}

    app = create_app(Settings(api_key="k", db_path=str(tmp_path / "p.sqlite3")), sources=object(),
                     risk_gateway=Gateway(), execution_gateway=Gateway())
    app.state.outbox_cycle()
    assert Gateway.calls == 1


def test_an_approval_is_sent_to_execution_immediately(tmp_path):
    # the next account reconcile supersedes approved proposals, so waiting
    # for the outbox tick could drop an approval
    from portfolio_manager.api import create_app
    from portfolio_manager.config import Settings

    class Risk:
        def submit(self, proposal):
            return RiskDecision(contract_version="1", proposal_id=proposal["proposal_id"],
                                decision_id="d1", status="approved", reasons=[])

    class Execution:
        calls = 0

        def dispatch_approved(self, store):
            Execution.calls += 1
            return {"accepted": 1, "failed": 0}

    app = create_app(Settings(api_key="k", db_path=str(tmp_path / "p.sqlite3")), sources=object(),
                     risk_gateway=Risk(), execution_gateway=Execution())
    _approved(app.state.store, "p2")
    assert app.state.deliver(app.state.store.get_request("r-p2")) == "approved"
    assert Execution.calls == 1
