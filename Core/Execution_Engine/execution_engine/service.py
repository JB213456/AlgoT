"""Single-writer durable order ledger. An uncertain POST is never repeated."""
from datetime import datetime, timezone
from contextlib import contextmanager
from collections import Counter
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
import sqlite3
import threading


TERMINAL = {"filled", "canceled", "expired", "rejected"}
STATUS = {"new", "accepted", "pending_new", "partially_filled", "filled", "canceled", "expired", "rejected", "pending_cancel", "pending_replace", "replaced", "done_for_day", "stopped", "suspended", "calculated", "accepted_for_bidding"}


def utc():
    return datetime.now(timezone.utc).isoformat()


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def positive(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid quantity or price") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError("invalid quantity or price")
    return number


def safe_id(value, maximum=64):
    return isinstance(value, str) and 0 < len(value) <= maximum and value.isascii() and all(c.isalnum() or c in "-_" for c in value)


class ExecutionService:
    def __init__(self, path, broker, risk, enabled=False, account_id="", market=None, max_slippage_bps=20.0):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS orders(client_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, approval_id TEXT NOT NULL, exact_order TEXT NOT NULL, state TEXT NOT NULL, broker_id TEXT, broker_status TEXT, filled_qty TEXT NOT NULL DEFAULT '0', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, execution_style TEXT NOT NULL DEFAULT 'limit', arrival_mid TEXT, arrival_quote_at TEXT);
        CREATE TABLE IF NOT EXISTS fills(fill_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT NOT NULL, executed_at TEXT NOT NULL, risk_reported INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL, data TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'immutable audit'); END;
        CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'immutable audit'); END;
        CREATE TABLE IF NOT EXISTS controls(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        self.lock = threading.RLock()
        self.broker, self.risk = broker, risk
        self.market, self.max_slippage_bps = market, Decimal(str(max_slippage_bps))
        if "execution_style" not in {row[1] for row in self.db.execute("PRAGMA table_info(orders)")}:
            self.db.execute("ALTER TABLE orders ADD COLUMN execution_style TEXT NOT NULL DEFAULT 'limit'")
        if "arrival_mid" not in {row[1] for row in self.db.execute("PRAGMA table_info(orders)")}:
            self.db.execute("ALTER TABLE orders ADD COLUMN arrival_mid TEXT")
        if "arrival_quote_at" not in {row[1] for row in self.db.execute("PRAGMA table_info(orders)")}:
            self.db.execute("ALTER TABLE orders ADD COLUMN arrival_quote_at TEXT")
        self.enabled, self.account_id = enabled, account_id
        self.verify_audit()
        if not self.db.execute("SELECT 1 FROM controls WHERE key='suspended'").fetchone():
            with self.atomic():
                self.db.execute("INSERT INTO controls VALUES ('suspended','true')")
                self.audit("initial_suspension", {})

    def audit(self, event, data):
        row = self.db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        previous = row[0] if row else "0" * 64
        at = utc()
        body = canon([at, event, data, previous])
        digest = sha256(body.encode()).hexdigest()
        self.db.execute("INSERT INTO audit(at,event,data,prev_hash,hash) VALUES (?,?,?,?,?)", (at, event, canon(data), previous, digest))

    @contextmanager
    def atomic(self):
        self.db.execute("SAVEPOINT execution_write")
        try:
            yield
            self.db.execute("RELEASE SAVEPOINT execution_write")
        except Exception:
            self.db.execute("ROLLBACK TO SAVEPOINT execution_write")
            self.db.execute("RELEASE SAVEPOINT execution_write")
            raise

    def verify_audit(self):
        previous = "0" * 64
        for row in self.db.execute("SELECT at,event,data,prev_hash,hash FROM audit ORDER BY seq"):
            body = canon([row["at"], row["event"], json.loads(row["data"]), previous])
            if row["prev_hash"] != previous or row["hash"] != sha256(body.encode()).hexdigest():
                raise RuntimeError("audit chain damaged")
            previous = row["hash"]

    def suspended(self):
        return self.db.execute("SELECT value FROM controls WHERE key='suspended'").fetchone()[0] == "true"

    def suspend(self, reason):
        with self.lock:
            # Audit transitions only: re-auditing every ~6s reconcile grew the
            # chain to 128k rows (2026-12-20) and made verify_audit take ~3s.
            if self.suspended():
                return
            with self.atomic():
                self.db.execute("UPDATE controls SET value='true' WHERE key='suspended'")
                self.audit("suspend", {"reason": reason})

    def resume(self):
        with self.lock:
            self.verify_audit()
            if not self.enabled or not self.account_id or self.reconcile()["discrepancies"]:
                raise ValueError("paper trading disabled or reconciliation unresolved")
            with self.atomic():
                self.db.execute("UPDATE controls SET value='false' WHERE key='suspended'")
                self.audit("resume", {})

    def record(self, client_id, state, broker_order=None):
        broker_order = broker_order or {}
        status = broker_order.get("status")
        if status and status not in STATUS:
            self.suspend("unknown broker status")
            raise ValueError("unknown broker order status")
        previous = self.db.execute("SELECT state,filled_qty FROM orders WHERE client_id=?", (client_id,)).fetchone()
        if previous and previous["state"] in TERMINAL:
            if state not in TERMINAL:
                self.audit("stale_order_event", {"client_id": client_id, "state": state})
                return
            if state != previous["state"]:
                self.suspend("contradictory terminal order state")
                raise ValueError("contradictory terminal order state")
        if previous and previous["state"] == "partially_filled" and state in ("new", "accepted", "pending_new"):
            self.audit("stale_order_event", {"client_id": client_id, "state": state})
            return
        if previous and "filled_qty" in broker_order and Decimal(str(broker_order["filled_qty"])) < Decimal(previous["filled_qty"]):
            self.audit("stale_fill_quantity", {"client_id": client_id})
            return
        with self.atomic():
            self.db.execute("UPDATE orders SET state=?,broker_id=COALESCE(?,broker_id),broker_status=COALESCE(?,broker_status),filled_qty=COALESCE(?,filled_qty),updated_at=? WHERE client_id=?", (state, broker_order.get("id"), status, str(broker_order["filled_qty"]) if "filled_qty" in broker_order else None, utc(), client_id))
            self.audit("order_state", {"client_id": client_id, "state": state, "broker_status": status})

    @staticmethod
    def matches_broker(approved, broker_order):
        try:
            return (broker_order.get("client_order_id") == approved[0]
                    and broker_order.get("symbol") == approved[1]
                    and broker_order.get("side") == approved[2]
                    and Decimal(str(broker_order.get("qty"))) == positive(approved[3])
                    and Decimal(str(broker_order.get("limit_price"))) == positive(approved[4])
                    and broker_order.get("type", broker_order.get("order_type")) == "limit"
                    and broker_order.get("time_in_force") == "day"
                    and broker_order.get("extended_hours", False) is False)
        except (InvalidOperation, ValueError, TypeError):
            return False

    def check_marketable(self, order):
        if self.market is None:
            raise ValueError("fresh Alpaca quote required for marketable limit")
        quote = self.market.quote(order[1])
        if not quote or quote.get("symbol") != order[1] or quote.get("provider") != "alpaca" or quote.get("source") != "live" or quote.get("asset_class") != "equity":
            raise ValueError("invalid Alpaca quote provenance")
        observed = datetime.fromisoformat(quote["timestamp"])
        if observed.tzinfo is None:
            raise ValueError("Alpaca quote lacks timezone")
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if age < -1 or age > 5:
            raise ValueError("Alpaca quote stale")
        bid, ask = positive(quote["bid_price"]), positive(quote["ask_price"])
        bid_size, ask_size = positive(quote["bid_size"]), positive(quote["ask_size"])
        if ask < bid:
            raise ValueError("invalid quote spread or size")
        if (ask_size if order[2] == "buy" else bid_size) < positive(order[3]):
            raise ValueError("insufficient displayed quote size")
        limit = positive(order[4])
        if order[2] == "buy":
            marketable = limit >= ask
            slippage_bps = (limit - ask) / ask * 10000
        else:
            marketable = limit <= bid
            slippage_bps = (bid - limit) / bid * 10000
        if not marketable or slippage_bps > self.max_slippage_bps:
            raise ValueError("approved limit is not safely marketable")
        return (bid + ask) / 2, observed.isoformat()

    def submit(self, proposal_id, client_id, style="limit"):
        with self.lock:
            self.verify_audit()
            if not safe_id(proposal_id) or not safe_id(client_id, 48):
                raise ValueError("invalid proposal or client order ID")
            row = self.db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
            if row:
                if row["proposal_id"] != proposal_id:
                    raise ValueError("client ID reused for another proposal")
                if row["execution_style"] != style:
                    raise ValueError("client ID reused with a different execution style")
                return dict(row)
            if not self.enabled or self.suspended():
                raise ValueError("trading suspended")
            approval = self.risk.approval(proposal_id)
            if approval.get("contract_version") != "1" or approval.get("status") != "approved" or approval.get("proposal_id") != proposal_id:
                raise ValueError("risk approval unavailable")
            grant = approval["approval"]
            if grant.get("execution_policy") != "limit_only" or datetime.fromisoformat(grant["expires_at"]) <= datetime.now(timezone.utc):
                raise ValueError("approval expired or unsupported")
            matches = [order for order in grant["orders"] if order[0] == client_id]
            if len(matches) != 1:
                raise ValueError("order is not exactly approved")
            order = matches[0]
            if len(order) != 7 or order[2] not in ("buy", "sell"):
                raise ValueError("invalid order contract")
            if not isinstance(order[1], str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,9}", order[1]):
                raise ValueError("unsupported equity symbol")
            qty, price = positive(order[3]), positive(order[4])
            if qty != qty.to_integral_value() or qty > Decimal("1000000000"):
                raise ValueError("only whole-share equities supported")
            if price.as_tuple().exponent < -2:
                raise ValueError("equity limit tick unsupported")
            if style not in ("limit", "marketable_limit"):
                raise ValueError("unsupported execution style")
            arrival_mid, arrival_quote_at = self.check_marketable(order) if style == "marketable_limit" else (None, None)
            asset = self.broker.asset(order[1])
            if asset.get("class") != "us_equity" or not asset.get("tradable") or asset.get("status") != "active":
                raise ValueError("instrument unavailable for equity order")
            account = self.broker.account()
            if account.get("status") != "ACTIVE" or (self.account_id and account.get("id") != self.account_id) or account.get("trading_blocked") or account.get("account_blocked"):
                raise ValueError("broker account unavailable")
            if account.get("pattern_day_trader") and order[2] == "buy":
                raise ValueError("pattern day trader account requires manual review")
            if order[2] == "buy" and Decimal(str(account.get("buying_power", "0"))) < qty * price:
                raise ValueError("insufficient buying power")
            if self.broker.order(client_id) is not None:
                self.suspend("untracked broker order")
                raise ValueError("client ID already exists at broker")
            with self.atomic():
                self.db.execute("INSERT INTO orders(client_id,proposal_id,approval_id,exact_order,state,created_at,updated_at,execution_style,arrival_mid,arrival_quote_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (client_id, proposal_id, approval["decision_id"], canon(order), "prepared", utc(), utc(), style, str(arrival_mid) if arrival_mid is not None else None, arrival_quote_at))
                self.audit("prepared", {"client_id": client_id, "approval_id": approval["decision_id"], "style": style})
            try:
                result = self.risk.consume(approval["decision_id"], grant["token"], order)
                if result.get("status") != "consumed" or result.get("order_id") != client_id or result.get("approval_id") != approval["decision_id"]:
                    raise ValueError("risk consume response invalid")
            except Exception:
                self.record(client_id, "approval_uncertain")
                raise
            self.record(client_id, "submitting")
            body = {"symbol": order[1], "side": order[2], "qty": str(qty), "type": "limit", "time_in_force": "day", "limit_price": str(price), "client_order_id": client_id}
            try:
                broker_order = self.broker.submit(body)
            except Exception:
                self.record(client_id, "submission_uncertain")
                self.suspend("ambiguous broker submission")
                raise
            if not self.matches_broker(order, broker_order):
                self.record(client_id, "submission_uncertain")
                self.suspend("broker response mismatch")
                raise ValueError("broker response mismatch")
            self.record(client_id, broker_order.get("status", "accepted"), broker_order)
            return dict(self.db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone())

    def cancel(self, client_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
            if not row:
                raise ValueError("unknown order")
            broker_order = self.broker.order(client_id)
            if not broker_order:
                self.record(client_id, "cancel_uncertain")
                raise ValueError("broker order not visible")
            if broker_order["status"] in TERMINAL:
                self.record(client_id, broker_order["status"], broker_order)
                return {"status": broker_order["status"]}
            try:
                self.broker.cancel(broker_order["id"])
            except Exception:
                self.record(client_id, "cancel_uncertain", broker_order)
                raise
            self.record(client_id, "pending_cancel", broker_order)
            return {"status": "pending_cancel"}

    def replace(self, old_client_id, new_proposal_id, new_client_id, style="limit"):
        """Cancel and replace only with a fresh exact approval; never PATCH exposure in place."""
        with self.lock:
            if new_client_id == old_client_id:
                raise ValueError("replacement requires a new client ID")
            old = self.status(old_client_id)
            if not old:
                raise ValueError("unknown original order")
            broker_order = self.broker.order(old_client_id)
            if not broker_order:
                self.suspend("replacement broker order unavailable")
                raise ValueError("broker order unavailable")
            if broker_order.get("status") not in TERMINAL:
                self.cancel(old_client_id)
                raise ValueError("replacement pending broker cancellation")
            if broker_order["status"] != "canceled":
                raise ValueError("only confirmed canceled orders can be replaced")
            self.record(old_client_id, "canceled", broker_order)
            if self.reconcile()["discrepancies"]:
                raise ValueError("reconciliation unresolved")
            return self.submit(new_proposal_id, new_client_id, style)

    def reconcile(self):
        with self.lock:
            self.verify_audit()
            account, positions, broker_orders = self.broker.account(), self.broker.positions(), self.broker.orders()
            discrepancies = []
            if account.get("status") != "ACTIVE" or (self.account_id and account.get("id") != self.account_id):
                discrepancies.append("account_mismatch")
            for field in ("cash", "buying_power"):
                try:
                    value = Decimal(str(account[field]))
                    if not value.is_finite() or value < 0:
                        raise InvalidOperation
                except (KeyError, InvalidOperation):
                    discrepancies.append(f"invalid_{field}")
            known = {r[0] for r in self.db.execute("SELECT client_id FROM orders")}
            by_id = {o.get("client_order_id"): o for o in broker_orders}
            if len(broker_orders) >= 500:
                discrepancies.append("broker_order_history_truncated")
            for client_id, order in by_id.items():
                if client_id not in known:
                    discrepancies.append("unexpected_broker_order")
            for row in self.db.execute("SELECT * FROM orders"):
                broker_order = by_id.get(row["client_id"]) or self.broker.order(row["client_id"])
                if broker_order:
                    if not self.matches_broker(json.loads(row["exact_order"]), broker_order):
                        discrepancies.append("broker_order_parameters_mismatch")
                    state = broker_order.get("status", "unknown")
                    if state not in STATUS:
                        discrepancies.append("unknown_order_status")
                    else:
                        self.record(row["client_id"], state, broker_order)
                    activities = self.broker.fills(broker_order["id"])
                    activity_sum = Decimal("0")
                    for activity in activities:
                        if activity.get("activity_type") != "FILL" or activity.get("order_id") != broker_order["id"]:
                            discrepancies.append("invalid_fill_activity")
                            continue
                        activity_sum += positive(activity["qty"])
                    local_sum = self.filled_quantity(row["client_id"])
                    if local_sum == 0 and activity_sum > 0:
                        for activity in activities:
                            if activity.get("activity_type") == "FILL" and activity.get("order_id") == broker_order["id"]:
                                self.trade_update({"event": "fill" if state == "filled" else "partial_fill", "execution_id": activity["id"], "qty": activity["qty"], "price": activity["price"], "timestamp": activity["transaction_time"], "order": broker_order})
                        local_sum = self.filled_quantity(row["client_id"])
                    elif activity_sum > local_sum:
                        discrepancies.append("unmatched_fill_activity")
                    if activity_sum != local_sum or activity_sum != Decimal(str(broker_order.get("filled_qty", "0"))):
                        discrepancies.append("fill_quantity_mismatch")
                    elif activity_sum:
                        broker_details = Counter((str(positive(a["qty"])), str(positive(a["price"]))) for a in activities if a.get("activity_type") == "FILL" and a.get("order_id") == broker_order["id"])
                        local_details = Counter((str(positive(f["quantity"])), str(positive(f["price"]))) for f in self.db.execute("SELECT quantity,price FROM fills WHERE client_id=?", (row["client_id"],)))
                        if broker_details != local_details:
                            discrepancies.append("fill_detail_mismatch")
                elif row["state"] in ("prepared", "approval_uncertain"):
                    discrepancies.append("approval_or_submission_uncertain")
                else:
                    discrepancies.append("missing_broker_order")
            if not isinstance(positions, list):
                discrepancies.append("invalid_positions")
            else:
                expected = {}
                for row in self.db.execute("SELECT o.exact_order,f.quantity FROM fills f JOIN orders o ON o.client_id=f.client_id"):
                    order = json.loads(row["exact_order"])
                    signed = positive(row["quantity"]) * (1 if order[2] == "buy" else -1)
                    expected[order[1]] = expected.get(order[1], Decimal("0")) + signed
                actual = {p["symbol"]: Decimal(str(p["qty"])) for p in positions}
                if {k: v for k, v in actual.items() if v} != {k: v for k, v in expected.items() if v}:
                    discrepancies.append("position_mismatch")
            baseline = self.db.execute("SELECT value FROM controls WHERE key='initial_cash'").fetchone()
            if not baseline and not known and not positions and not broker_orders and not discrepancies:
                with self.atomic():
                    self.db.execute("INSERT INTO controls VALUES ('initial_cash',?)", (str(account["cash"]),))
                    self.audit("cash_baseline", {"cash": str(account["cash"])})
                baseline = self.db.execute("SELECT value FROM controls WHERE key='initial_cash'").fetchone()
            if not baseline:
                discrepancies.append("cash_baseline_missing")
            else:
                expected_cash = Decimal(baseline[0])
                for row in self.db.execute("SELECT f.quantity,f.price,o.exact_order FROM fills f JOIN orders o ON f.client_id=o.client_id"):
                    side = json.loads(row["exact_order"])[2]
                    cash_change = positive(row["quantity"]) * positive(row["price"])
                    expected_cash += cash_change if side == "sell" else -cash_change
                if abs(Decimal(str(account["cash"])) - expected_cash) > Decimal("0.01"):
                    discrepancies.append("cash_mismatch")
            outstanding = Decimal("0")
            for row in self.db.execute("SELECT exact_order,filled_qty,state FROM orders"):
                order = json.loads(row["exact_order"])
                if order[2] == "buy" and row["state"] not in TERMINAL:
                    outstanding += max(Decimal("0"), positive(order[3]) - Decimal(row["filled_qty"])) * positive(order[4])
            for fill in list(self.db.execute("SELECT f.*,o.approval_id,o.exact_order FROM fills f JOIN orders o ON f.client_id=o.client_id WHERE f.risk_reported=0")):
                observed = self.risk.fill_status(fill["fill_id"])
                approved = json.loads(fill["exact_order"])
                reported = observed.get("fill", {}) if observed else {}
                try:
                    matching = (observed and observed.get("status") == "recorded"
                                and reported.get("fill_id") == fill["fill_id"]
                                and reported.get("approval_id") == fill["approval_id"]
                                and reported.get("order_id") == fill["client_id"]
                                and reported.get("symbol") == approved[1]
                                and reported.get("side") == approved[2]
                                and Decimal(str(reported.get("quantity", "0"))) == Decimal(fill["quantity"])
                                and Decimal(str(reported.get("price", "0"))) == Decimal(fill["price"])
                                and datetime.fromisoformat(reported.get("executed_at")) == datetime.fromisoformat(fill["executed_at"]))
                except (ValueError, TypeError, InvalidOperation):
                    matching = False
                if matching:
                    with self.atomic():
                        self.db.execute("UPDATE fills SET risk_reported=1 WHERE fill_id=?", (fill["fill_id"],))
                        self.audit("risk_fill_confirmed", {"fill_id": fill["fill_id"]})
                else:
                    discrepancies.append("risk_fill_report_unconfirmed")
            if discrepancies:
                self.suspend("reconciliation discrepancy")
            return {"discrepancies": sorted(set(discrepancies)), "account": {k: account.get(k) for k in ("id", "status", "cash", "buying_power")}, "positions": positions, "orders": len(by_id), "outstanding_buy_exposure": str(outstanding), "at": utc()}

    def status(self, client_id):
        row = self.db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
        return dict(row) if row else None

    def filled_quantity(self, client_id):
        return sum((Decimal(row[0]) for row in self.db.execute("SELECT quantity FROM fills WHERE client_id=?", (client_id,))), Decimal("0"))

    def emergency_cancellations(self):
        """Risk outage never prevents direct cancellation; acknowledgement needs broker confirmation."""
        requests = self.risk.cancel_requests()
        for request in requests:
            self.suspend("risk emergency cancellation")
            for row in self.db.execute("SELECT client_id FROM orders WHERE state NOT IN ('filled','canceled','expired','rejected')"):
                self.cancel(row["client_id"])
            report = self.reconcile()
            if report["discrepancies"] or any(order.get("status") not in TERMINAL for order in self.broker.orders()):
                return
            self.risk.cancel_ack(request["id"])

    def quality(self):
        total = self.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        filled = self.db.execute("SELECT COUNT(*) FROM orders WHERE state='filled'").fetchone()[0]
        rejected = self.db.execute("SELECT COUNT(*) FROM orders WHERE state='rejected'").fetchone()[0]
        requested_shares = Decimal("0")
        filled_shares = Decimal("0")
        partial = 0
        multi_fill = 0
        for order_row in self.db.execute("SELECT client_id,exact_order FROM orders"):
            requested = positive(json.loads(order_row["exact_order"])[3])
            fill_count = self.db.execute("SELECT COUNT(*) FROM fills WHERE client_id=?", (order_row["client_id"],)).fetchone()[0]
            quantity = self.filled_quantity(order_row["client_id"])
            requested_shares += requested
            filled_shares += quantity
            multi_fill += int(fill_count > 1)
            partial += int(quantity > 0 and (quantity < requested or fill_count > 1))
        fills = list(self.db.execute("SELECT f.quantity,f.price,f.executed_at,o.created_at,o.exact_order,o.arrival_mid FROM fills f JOIN orders o ON f.client_id=o.client_id"))
        weighted_improvement = Decimal("0")
        notional = Decimal("0")
        arrival_shortfall = Decimal("0")
        arrival_notional = Decimal("0")
        latencies = []
        for row in fills:
            order = json.loads(row["exact_order"])
            qty, price, reference = positive(row["quantity"]), positive(row["price"]), positive(order[4])
            weighted_improvement += qty * (reference - price) * (1 if order[2] == "buy" else -1)
            notional += qty * reference
            if row["arrival_mid"] is not None:
                mid = positive(row["arrival_mid"])
                arrival_shortfall += qty * (price - mid) * (1 if order[2] == "buy" else -1)
                arrival_notional += qty * mid
            latencies.append(max(0, (datetime.fromisoformat(row["executed_at"]) - datetime.fromisoformat(row["created_at"])).total_seconds()))
        return {"orders": total, "fill_rate": filled / total if total else 0, "share_fill_rate": float(filled_shares / requested_shares) if requested_shares else 0, "rejection_rate": rejected / total if total else 0, "partially_filled_orders": partial, "multi_fill_orders": multi_fill, "fills": len(fills), "mean_fill_latency_seconds": sum(latencies) / len(latencies) if latencies else None, "price_improvement_vs_approved_limit_bps": float(weighted_improvement / notional * 10000) if notional else None, "executed_slippage_vs_arrival_mid_bps": float(arrival_shortfall / arrival_notional * 10000) if arrival_notional else None, "executed_shortfall_usd": float(arrival_shortfall) if arrival_notional else None, "benchmark": "risk_approved_limit_and_live_alpaca_arrival_mid_where_available", "implementation_shortfall": None, "transaction_costs": None}

    def trade_update(self, event):
        """Persist a broker event before forwarding a fill; duplicate events are harmless."""
        with self.lock:
            if event.get("event") in ("trade_bust", "trade_correct"):
                self.suspend("broker corrected a fill")
                raise ValueError("fill correction requires independent review")
            if event.get("event") not in {"new", "accepted", "pending_new", "partial_fill", "fill", "canceled", "expired", "rejected", "pending_cancel", "pending_replace", "replaced", "done_for_day", "stopped", "suspended", "calculated", "accepted_for_bidding", "order_cancel_rejected", "order_replace_rejected"}:
                self.suspend("unknown trade event")
                raise ValueError("unknown broker event")
            order = event.get("order", {})
            client_id = order.get("client_order_id")
            row = self.db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
            if not row:
                self.suspend("unexpected trade update")
                raise ValueError("unexpected broker activity")
            if not self.matches_broker(json.loads(row["exact_order"]), order):
                self.suspend("trade update order mismatch")
                raise ValueError("broker order mismatch")
            status = order.get("status", "unknown")
            if status not in STATUS:
                self.suspend("unknown trade update")
                raise ValueError("unknown status")
            if status in ("partially_filled", "filled") and event.get("event") in ("partial_fill", "fill"):
                fill_id = event.get("execution_id")
                qty, price = positive(event.get("qty")), positive(event.get("price"))
                if not isinstance(fill_id, str) or not 0 < len(fill_id) <= 128 or not fill_id.isascii() or not all(c.isalnum() or c in "-_:." for c in fill_id):
                    self.suspend("fill lacks execution ID")
                    raise ValueError("invalid fill execution ID")
                prior_fill = self.db.execute("SELECT client_id,quantity,price FROM fills WHERE fill_id=?", (fill_id,)).fetchone()
                if prior_fill and (prior_fill["client_id"] != client_id or Decimal(prior_fill["quantity"]) != qty or Decimal(prior_fill["price"]) != price):
                    self.suspend("conflicting duplicate execution ID")
                    raise ValueError("conflicting duplicate execution ID")
                if not prior_fill:
                    approved = json.loads(row["exact_order"])
                    cumulative = self.filled_quantity(client_id)
                    if cumulative + qty > positive(approved[3]) or (approved[2] == "buy" and price > positive(approved[4])) or (approved[2] == "sell" and price < positive(approved[4])):
                        self.suspend("fill exceeds risk approval")
                        raise ValueError("fill outside approved limit")
                    executed_at = event.get("timestamp") or utc()
                    with self.atomic():
                        self.db.execute("INSERT INTO fills(fill_id,client_id,quantity,price,executed_at) VALUES (?,?,?,?,?)", (fill_id, client_id, str(qty), str(price), executed_at))
                        self.audit("fill", {"fill_id": fill_id, "client_id": client_id, "quantity": str(qty), "price": str(price)})
                    report = {"fill_id": fill_id, "approval_id": row["approval_id"], "order_id": client_id, "symbol": approved[1], "side": approved[2], "quantity": str(qty), "price": str(price), "executed_at": executed_at}
                    try:
                        response = self.risk.report(report)
                        if response.get("status") != "recorded":
                            raise ValueError("risk fill acknowledgement invalid")
                    except Exception:
                        self.suspend("risk fill report uncertain")
                        raise
                    with self.atomic():
                        self.db.execute("UPDATE fills SET risk_reported=1 WHERE fill_id=?", (fill_id,))
                        self.audit("risk_fill_reported", {"fill_id": fill_id})
            self.record(client_id, status, order)
