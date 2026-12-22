"""Durable single-writer portfolio ledger and risk-delivery outbox."""

from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone
import json
import sqlite3
import threading
from .contracts import AccountSnapshot, AssetMetadata, ExecutionFill, Position


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=30
        )
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS account_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
          version INTEGER NOT NULL, as_of TEXT NOT NULL, cash REAL NOT NULL, realized_pnl REAL NOT NULL,
          positions TEXT NOT NULL, permissions TEXT NOT NULL, report_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS account_reports (report_id TEXT PRIMARY KEY, as_of TEXT NOT NULL,
          payload TEXT NOT NULL, drift TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS metadata (symbol TEXT NOT NULL, effective_at TEXT NOT NULL,
          payload TEXT NOT NULL, PRIMARY KEY(symbol,effective_at));
        CREATE TABLE IF NOT EXISTS fills (fill_id TEXT PRIMARY KEY, proposal_id TEXT NOT NULL,
          payload TEXT NOT NULL, realized_delta REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS proposals (proposal_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
          created_at TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
          reserved_cash REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, risk_response TEXT);
        CREATE TABLE IF NOT EXISTS allocation_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT,
          proposal_id TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS no_trade_decisions (request_id TEXT PRIMARY KEY,
          request TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS execution_submissions (client_id TEXT PRIMARY KEY,
          proposal_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
          execution_state TEXT, last_error TEXT, updated_at TEXT NOT NULL);
        """)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def account(self):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM account_state WHERE singleton=1"
            ).fetchone()
            if not row:
                return None
            return {
                "version": row["version"],
                "as_of": row["as_of"],
                "cash": row["cash"],
                "realized_pnl": row["realized_pnl"],
                "positions": json.loads(row["positions"]),
                "permissions": json.loads(row["permissions"]),
                "report_id": row["report_id"],
            }

    def reconcile(self, report: AccountSnapshot):
        payload = report.model_dump(mode="json")
        with self.transaction():
            old = self.db.execute(
                "SELECT * FROM account_reports WHERE report_id=?", (report.report_id,)
            ).fetchone()
            if old:
                if json.loads(old["payload"]) == payload:
                    return {"status": "duplicate", "drift": json.loads(old["drift"])}
                raise Conflict("report_id reused with different payload")
            current = self.db.execute(
                "SELECT * FROM account_state WHERE singleton=1"
            ).fetchone()
            if current and report.as_of.isoformat() <= current["as_of"]:
                raise Conflict("account report is not newer than state")
            positions = {p.symbol: p.model_dump() for p in report.positions}
            previous = json.loads(current["positions"]) if current else {}
            drift = {
                "cash": report.cash - current["cash"] if current else 0.0,
                "positions": {
                    s: positions.get(s, {}).get("quantity", 0)
                    - previous.get(s, {}).get("quantity", 0)
                    for s in sorted(set(positions) | set(previous))
                    if abs(
                        positions.get(s, {}).get("quantity", 0)
                        - previous.get(s, {}).get("quantity", 0)
                    )
                    > 1e-9
                },
            }
            permissions = {
                "allow_short": report.allow_short,
                "allow_fractional": report.allow_fractional,
                "allowed_asset_classes": report.allowed_asset_classes,
                "allowed_hedge_symbols": report.allowed_hedge_symbols,
                "broker_tradable_symbols": report.broker_tradable_symbols,
                "hedge_borrow_rate_annual": report.hedge_borrow_rate_annual,
            }
            self.db.execute(
                "INSERT INTO account_reports VALUES (?,?,?,?)",
                (
                    report.report_id,
                    report.as_of.isoformat(),
                    json.dumps(payload),
                    json.dumps(drift),
                ),
            )
            self.db.execute(
                """INSERT INTO account_state VALUES (1,?,?,?,?,?,?,?)
              ON CONFLICT(singleton) DO UPDATE SET version=excluded.version,as_of=excluded.as_of,
              cash=excluded.cash,realized_pnl=excluded.realized_pnl,positions=excluded.positions,
              permissions=excluded.permissions,report_id=excluded.report_id""",
                (
                    (current["version"] + 1 if current else 1),
                    report.as_of.isoformat(),
                    report.cash,
                    report.realized_pnl_total,
                    json.dumps(positions),
                    json.dumps(permissions),
                    report.report_id,
                ),
            )
            if current:
                self.db.execute(
                    "UPDATE proposals SET status='superseded',reserved_cash=0 WHERE status IN ('pending_risk','approved')"
                )
            return {"status": "reconciled", "drift": drift}

    def put_metadata(self, metadata: AssetMetadata):
        payload = metadata.model_dump(mode="json")
        with self.transaction():
            row = self.db.execute(
                "SELECT payload FROM metadata WHERE symbol=? AND effective_at=?",
                (metadata.symbol, metadata.effective_at.isoformat()),
            ).fetchone()
            if row:
                if json.loads(row["payload"]) == payload:
                    return False
                raise Conflict("metadata revision requires a new effective_at")
            self.db.execute(
                "INSERT INTO metadata VALUES (?,?,?)",
                (
                    metadata.symbol,
                    metadata.effective_at.isoformat(),
                    json.dumps(payload),
                ),
            )
            return True

    def metadata_as_of(self, symbols, as_of):
        result = {}
        with self.lock:
            for symbol in symbols:
                row = self.db.execute(
                    "SELECT payload FROM metadata WHERE symbol=? AND effective_at<=? ORDER BY effective_at DESC LIMIT 1",
                    (symbol, as_of.isoformat()),
                ).fetchone()
                if row:
                    result[symbol] = AssetMetadata.model_validate(
                        json.loads(row["payload"])
                    )
        return result

    def reserved_cash(self):
        self.expire_proposals()
        with self.lock:
            row = self.db.execute(
                "SELECT COALESCE(SUM(reserved_cash),0) FROM proposals WHERE status IN ('pending_risk','approved')"
            ).fetchone()
            return float(row[0])

    def expire_proposals(self):
        now = datetime.now(timezone.utc)
        with self.transaction():
            rows = self.db.execute(
                "SELECT proposal_id,payload FROM proposals WHERE status IN ('pending_risk','approved')"
            ).fetchall()
            for row in rows:
                if (
                    datetime.fromisoformat(json.loads(row["payload"])["expires_at"])
                    <= now
                ):
                    self.db.execute(
                        "UPDATE proposals SET status='expired',reserved_cash=0 WHERE proposal_id=?",
                        (row["proposal_id"],),
                    )

    def get_request(self, request_id):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM proposals WHERE request_id=?", (request_id,)
            ).fetchone()
            if row:
                return self._proposal(row)
            row = self.db.execute(
                "SELECT request,result FROM no_trade_decisions WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row:
                result = json.loads(row["result"])
                result["payload"] = {"request": json.loads(row["request"])}
                return result
            return None

    def save_no_trade(self, request, result):
        request_data = request.model_dump(mode="json")
        with self.transaction():
            existing = self.get_request(request.request_id)
            if existing:
                if existing["payload"]["request"] == request_data:
                    return existing
                raise Conflict("request_id reused with changed request")
            self.db.execute(
                "INSERT INTO no_trade_decisions VALUES (?,?,?,?)",
                (
                    request.request_id,
                    json.dumps(request_data, sort_keys=True),
                    json.dumps(result, sort_keys=True),
                    request.as_of.isoformat(),
                ),
            )
            return self.get_request(request.request_id)

    def latest_allocation_at(self):
        with self.lock:
            row = self.db.execute(
                "SELECT MAX(created_at) FROM allocation_snapshots"
            ).fetchone()
            return row[0] if row and row[0] else None

    def _proposal(self, row):
        return {
            "proposal_id": row["proposal_id"],
            "request_id": row["request_id"],
            "status": row["status"],
            "reserved_cash": row["reserved_cash"],
            "attempts": row["attempts"],
            "last_error": row["last_error"],
            "risk_response": json.loads(row["risk_response"])
            if row["risk_response"]
            else None,
            "payload": json.loads(row["payload"]),
        }

    def save_proposal(self, proposal_id, request_id, as_of, payload, reserve):
        with self.transaction():
            old = self.db.execute(
                "SELECT * FROM proposals WHERE request_id=?", (request_id,)
            ).fetchone()
            if old:
                if (
                    old["proposal_id"] == proposal_id
                    and json.loads(old["payload"]) == payload
                ):
                    return self._proposal(old)
                raise Conflict("request_id reused for a different portfolio decision")
            if self.db.execute(
                "SELECT 1 FROM no_trade_decisions WHERE request_id=?", (request_id,)
            ).fetchone():
                raise Conflict("request_id already recorded as no trade")
            account = self.db.execute(
                "SELECT cash,version,report_id FROM account_state WHERE singleton=1"
            ).fetchone()
            if not account:
                raise Conflict("account state missing")
            if (
                account["version"] != payload["account_version"]
                or account["report_id"] != payload["account_report_id"]
            ):
                raise Conflict("account changed during optimisation")
            reserved = self.db.execute(
                "SELECT COALESCE(SUM(reserved_cash),0) FROM proposals WHERE status IN ('pending_risk','approved')"
            ).fetchone()[0]
            if reserve > account["cash"] - reserved + 1e-8:
                raise Conflict("insufficient unreserved cash")
            self.db.execute(
                "INSERT INTO proposals(proposal_id,request_id,created_at,payload,status,reserved_cash) VALUES (?,?,?,?,?,?)",
                (
                    proposal_id,
                    request_id,
                    as_of.isoformat(),
                    json.dumps(payload, sort_keys=True),
                    "pending_risk",
                    reserve,
                ),
            )
            self.db.execute(
                "INSERT INTO allocation_snapshots(proposal_id,created_at,payload) VALUES (?,?,?)",
                (proposal_id, as_of.isoformat(), json.dumps(payload, sort_keys=True)),
            )
            return self.get_request(request_id)

    def pending(self, limit=50):
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM proposals WHERE status='pending_risk' ORDER BY created_at LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._proposal(r) for r in rows]

    def unsubmitted_orders(self, max_attempts=20):
        """Orders of approved, unexpired proposals not yet accepted by the
        Execution Engine (and not given up on after max_attempts failures)."""
        self.expire_proposals()
        with self.lock:
            rows = self.db.execute(
                "SELECT proposal_id,payload FROM proposals WHERE status='approved' ORDER BY created_at"
            ).fetchall()
            done = {
                r["client_id"]: r
                for r in self.db.execute("SELECT client_id,status,attempts FROM execution_submissions")
            }
        out = []
        for row in rows:
            for order in json.loads(row["payload"])["orders"]:
                prior = done.get(order["idempotency_id"])
                if prior and (prior["status"] == "accepted" or prior["attempts"] >= max_attempts):
                    continue
                out.append({"proposal_id": row["proposal_id"], "client_id": order["idempotency_id"]})
        return out

    def record_submission(self, client_id, proposal_id, status, state=None, error=None):
        with self.transaction():
            self.db.execute(
                """INSERT INTO execution_submissions(client_id,proposal_id,status,attempts,execution_state,last_error,updated_at)
                VALUES (?,?,?,1,?,?,?) ON CONFLICT(client_id) DO UPDATE SET status=excluded.status,
                attempts=attempts+1, execution_state=excluded.execution_state, last_error=excluded.last_error,
                updated_at=excluded.updated_at""",
                (client_id, proposal_id, status, state, error, datetime.now(timezone.utc).isoformat()),
            )

    def submission(self, client_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM execution_submissions WHERE client_id=?", (client_id,)).fetchone()
            return dict(row) if row else None

    def record_risk(self, proposal_id, status, error=None, risk_response=None):
        if status not in ("approved", "rejected", "pending_risk"):
            raise ValueError("invalid risk status")
        with self.transaction():
            row = self.db.execute(
                "SELECT status FROM proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
            if not row:
                raise Conflict("unknown proposal")
            if row["status"] in ("approved", "rejected", "expired", "superseded"):
                return row["status"]
            self.db.execute(
                """UPDATE proposals SET status=?, attempts=attempts+1,
              last_error=?, risk_response=?, reserved_cash=CASE WHEN ?='rejected' THEN 0 ELSE reserved_cash END
              WHERE proposal_id=?""",
                (
                    status,
                    error,
                    json.dumps(risk_response) if risk_response else None,
                    status,
                    proposal_id,
                ),
            )
            return status

    def apply_fill(self, fill: ExecutionFill):
        data = fill.model_dump(mode="json")
        with self.transaction():
            old = self.db.execute(
                "SELECT payload,realized_delta FROM fills WHERE fill_id=?",
                (fill.fill_id,),
            ).fetchone()
            if old:
                if json.loads(old["payload"]) == data:
                    return {
                        "status": "duplicate",
                        "realized_delta": old["realized_delta"],
                    }
                raise Conflict("fill_id reused with changed payload")
            proposal = self.db.execute(
                "SELECT status,reserved_cash,payload FROM proposals WHERE proposal_id=?",
                (fill.proposal_id,),
            ).fetchone()
            if not proposal or proposal["status"] != "approved":
                raise Conflict("execution report requires an approved proposal")
            if fill.executed_at >= datetime.fromisoformat(
                json.loads(proposal["payload"])["expires_at"]
            ):
                raise Conflict("execution report is after proposal expiry")
            orders = json.loads(proposal["payload"])["orders"]
            matching = [
                o
                for o in orders
                if o["symbol"] == fill.symbol and o["side"] == fill.side
            ]
            if len(matching) != 1:
                raise Conflict("fill does not match an approved order")
            order = matching[0]
            if fill.strategy and fill.strategy != order["strategy"]:
                raise Conflict("fill strategy does not match approved order")
            prior = self.db.execute(
                "SELECT payload FROM fills WHERE proposal_id=?", (fill.proposal_id,)
            ).fetchall()
            filled = sum(
                json.loads(r["payload"])["quantity"]
                for r in prior
                if json.loads(r["payload"])["symbol"] == fill.symbol
                and json.loads(r["payload"])["side"] == fill.side
            )
            if filled + fill.quantity > order["quantity"] + 1e-9:
                raise Conflict("fill exceeds approved order quantity")
            state = self.db.execute(
                "SELECT * FROM account_state WHERE singleton=1"
            ).fetchone()
            if not state or fill.executed_at.isoformat() < state["as_of"]:
                raise Conflict("fill predates account state")
            positions = json.loads(state["positions"])
            old_pos = positions.get(
                fill.symbol,
                {
                    "symbol": fill.symbol,
                    "quantity": 0.0,
                    "average_cost": 0.0,
                    "realized_pnl": 0.0,
                    "strategy": fill.strategy,
                },
            )
            q0 = float(old_pos["quantity"])
            p0 = float(old_pos["average_cost"])
            delta = fill.quantity if fill.side == "buy" else -fill.quantity
            q1 = q0 + delta
            closed = min(abs(q0), abs(delta)) if q0 * delta < 0 else 0.0
            realized = closed * (fill.price - p0) * (1 if q0 > 0 else -1) - fill.fee
            if q1 == 0:
                avg = 0.0
            elif q0 == 0 or q0 * delta >= 0:
                avg = (abs(q0) * p0 + abs(delta) * fill.price) / abs(q1)
            elif q0 * q1 > 0:
                avg = p0
            else:
                avg = fill.price
            if abs(q1) < 1e-10:
                positions.pop(fill.symbol, None)
            else:
                positions[fill.symbol] = Position(
                    symbol=fill.symbol,
                    quantity=q1,
                    average_cost=avg,
                    realized_pnl=old_pos["realized_pnl"] + realized,
                    strategy=fill.strategy or old_pos.get("strategy"),
                ).model_dump()
            cash = state["cash"] - delta * fill.price - fill.fee
            if cash < -1e-8:
                raise Conflict("fill would create negative cash")
            self.db.execute(
                "UPDATE account_state SET version=version+1,as_of=?,cash=?,realized_pnl=realized_pnl+?,positions=? WHERE singleton=1",
                (
                    fill.executed_at.isoformat(),
                    max(0.0, cash),
                    realized,
                    json.dumps(positions),
                ),
            )
            self.db.execute(
                "INSERT INTO fills VALUES (?,?,?,?)",
                (
                    fill.fill_id,
                    fill.proposal_id,
                    json.dumps(data, sort_keys=True),
                    realized,
                ),
            )
            self.db.execute(
                "UPDATE proposals SET status='superseded',reserved_cash=0 WHERE proposal_id!=? AND status IN ('pending_risk','approved')",
                (fill.proposal_id,),
            )
            if delta > 0:
                remaining = max(
                    0.0, proposal["reserved_cash"] - delta * fill.price - fill.fee
                )
                self.db.execute(
                    "UPDATE proposals SET reserved_cash=? WHERE proposal_id=?",
                    (remaining, fill.proposal_id),
                )
            return {
                "status": "applied",
                "realized_delta": realized,
                "cash": cash,
                "quantity": q1,
            }

    def allocation_history(self, limit=100):
        with self.lock:
            return [
                json.loads(r["payload"])
                for r in self.db.execute(
                    "SELECT payload FROM allocation_snapshots ORDER BY id DESC LIMIT ?",
                    (limit,),
                )
            ]

    def close(self):
        self.db.close()
