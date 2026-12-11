from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
import pytest
from portfolio_manager.contracts import AccountSnapshot, AssetMetadata, ExecutionFill
from portfolio_manager.store import Store, Conflict

NOW = datetime.now(timezone.utc)


def test_reconciliation_reservation_fill_and_restart():
    with TemporaryDirectory() as d:
        store = Store(f"{d}/state.db")
        account = AccountSnapshot(
            report_id="a1",
            as_of=NOW - timedelta(minutes=2),
            cash=10000,
            positions=[
                {
                    "symbol": "AAPL",
                    "quantity": 10,
                    "average_cost": 90,
                    "strategy": "CatalystDrift",
                }
            ],
        )
        assert store.reconcile(account)["status"] == "reconciled"
        assert store.reconcile(account)["status"] == "duplicate"
        with pytest.raises(Conflict):
            store.reconcile(account.model_copy(update={"cash": 9000}))
        meta = AssetMetadata(
            symbol="AAPL",
            effective_at=NOW - timedelta(days=1),
            asset_class="equity",
            sector="technology",
            source="fixture",
        )
        assert store.put_metadata(meta)
        assert store.metadata_as_of(["AAPL"], NOW)["AAPL"].sector == "technology"
        payload = {
            "proposal_id": "p1",
            "account_version": 1,
            "account_report_id": "a1",
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "request": {"request_id": "r1"},
            "orders": [
                {
                    "symbol": "AAPL",
                    "side": "sell",
                    "quantity": 5,
                    "strategy": "CatalystDrift",
                }
            ],
        }
        assert (
            store.save_proposal("p1", "r1", NOW, payload, 1000)["reserved_cash"] == 1000
        )
        assert store.reserved_cash() == 1000
        fill = ExecutionFill(
            fill_id="f1",
            proposal_id="p1",
            symbol="AAPL",
            side="sell",
            quantity=5,
            price=100,
            fee=1,
            executed_at=NOW,
        )
        with pytest.raises(Conflict):
            store.apply_fill(fill)
        store.record_risk("p1", "approved", risk_response={"decision_id": "d1"})
        result = store.apply_fill(fill)
        assert result["realized_delta"] == 49
        assert result["cash"] == 10499
        assert result["quantity"] == 5
        assert store.apply_fill(fill)["status"] == "duplicate"
        assert store.account()["realized_pnl"] == 49
        assert store.reserved_cash() == 1000
        store.close()
        store = Store(f"{d}/state.db")
        assert store.account()["positions"]["AAPL"]["quantity"] == 5
        assert store.get_request("r1")["status"] == "approved"
        assert store.allocation_history()[0] == payload
        store.close()


def test_authoritative_reconciliation_reports_drift():
    with TemporaryDirectory() as d:
        s = Store(f"{d}/state.db")
        a = AccountSnapshot(
            report_id="a1", as_of=NOW - timedelta(minutes=2), cash=1000, positions=[]
        )
        s.reconcile(a)
        newer = AccountSnapshot(
            report_id="a2",
            as_of=NOW,
            cash=900,
            positions=[{"symbol": "MSFT", "quantity": 1, "average_cost": 100}],
        )
        drift = s.reconcile(newer)["drift"]
        assert drift["cash"] == -100
        assert drift["positions"]["MSFT"] == 1
        assert s.account()["cash"] == 900
        s.close()


def test_stale_account_version_and_expired_reservation():
    with TemporaryDirectory() as d:
        s = Store(f"{d}/state.db")
        s.reconcile(
            AccountSnapshot(
                report_id="report",
                as_of=NOW - timedelta(minutes=1),
                cash=1000,
                positions=[],
            )
        )
        payload = {
            "proposal_id": "old",
            "account_version": 0,
            "account_report_id": "report",
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "orders": [],
        }
        with pytest.raises(Conflict):
            s.save_proposal("old", "old", NOW, payload, 100)
        payload["account_version"] = 1
        payload["expires_at"] = (NOW - timedelta(seconds=1)).isoformat()
        s.save_proposal("old", "old", NOW, payload, 100)
        assert s.reserved_cash() == 0
        assert s.get_request("old")["status"] == "expired"
        s.close()


def test_authoritative_report_supersedes_approved_proposal_and_late_risk_reply():
    with TemporaryDirectory() as d:
        s = Store(f"{d}/state.db")
        first = AccountSnapshot(
            report_id="a1", as_of=NOW - timedelta(minutes=2), cash=1000, positions=[]
        )
        s.reconcile(first)
        payload = {
            "proposal_id": "p1",
            "account_version": 1,
            "account_report_id": "a1",
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "orders": [],
        }
        s.save_proposal("p1", "r1", NOW, payload, 100)
        s.record_risk("p1", "approved", risk_response={"decision_id": "d1"})
        later = first.model_copy(
            update={"report_id": "a2", "as_of": NOW - timedelta(minutes=1)}
        )
        s.reconcile(later)
        assert s.get_request("r1")["status"] == "superseded"
        assert s.reserved_cash() == 0
        assert (
            s.record_risk("p1", "approved", risk_response={"decision_id": "d2"})
            == "superseded"
        )
        s.close()


def test_no_trade_result_is_durable_and_idempotent():
    from portfolio_manager.contracts import RebalanceRequest

    with TemporaryDirectory() as d:
        path = f"{d}/state.db"
        request = RebalanceRequest(request_id="no-trade-1", as_of=NOW, reason="signal")
        s = Store(path)
        result = s.save_no_trade(
            request, {"status": "no_trade", "reason": "no eligible opportunities"}
        )
        assert result["status"] == "no_trade"
        s.close()
        s = Store(path)
        assert s.get_request("no-trade-1") == result
        assert (
            s.save_no_trade(request, {"status": "no_trade", "reason": "changed inputs"})
            == result
        )
        with pytest.raises(Conflict):
            s.save_no_trade(
                request.model_copy(update={"reason": "threshold"}),
                {"status": "no_trade"},
            )
        s.close()
