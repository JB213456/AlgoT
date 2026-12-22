"""Single-writer risk ledger. Every approval and reservation shares one SQLite transaction."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from pathlib import Path
import hmac
import json
import logging
import sqlite3
import threading
import uuid

from .contracts import Snapshot, Proposal, Limits, Fill, Control
from .models import metrics, exposure

log = logging.getLogger("risk_management.audit")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


class RiskService:
    def __init__(self, path, limits: Limits, signing_key: str):
        if len(signing_key) < 32:
            raise ValueError("signing key must contain at least 32 characters")
        self.limits = limits
        self.signing_key = signing_key.encode()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY CHECK(id=1), hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, payload TEXT NOT NULL, hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS controls (scope TEXT NOT NULL, key TEXT NOT NULL, suspended INTEGER NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(scope,key));
        CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, proposal_id TEXT UNIQUE NOT NULL, payload_hash TEXT NOT NULL, state_version INTEGER NOT NULL, status TEXT NOT NULL, expires_at TEXT NOT NULL, token TEXT NOT NULL, reserved_cash REAL NOT NULL, orders TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions (seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, previous_hash TEXT NOT NULL, hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS consumed_orders (order_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, consumed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fills (fill_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, order_id TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS heartbeats (service TEXT PRIMARY KEY, at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cancel_requests (id TEXT PRIMARY KEY, at TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
        """)
        self.db.execute("INSERT OR IGNORE INTO controls VALUES ('global','',1,'initial safe state')")
        policy_hash = digest(limits.model_dump(mode="json"))
        old_policy = self.db.execute("SELECT hash FROM policy WHERE id=1").fetchone()
        if old_policy and old_policy[0] != policy_hash:
            with self.transaction():
                self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
                self.db.execute("UPDATE controls SET suspended=1,reason='policy changed' WHERE scope='global' AND key=''")
                self.audit("policy_change", {"hash": policy_hash})
        self.db.execute("INSERT INTO policy(id,hash) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET hash=excluded.hash", (policy_hash,))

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

    def audit(self, kind, payload):
        previous = self.db.execute("SELECT hash FROM decisions ORDER BY seq DESC LIMIT 1").fetchone()
        prior = previous[0] if previous else "0" * 64
        at = datetime.now(timezone.utc).isoformat()
        body = canonical(payload)
        current = sha256((prior + at + kind + body).encode()).hexdigest()
        self.db.execute("INSERT INTO decisions(at,kind,payload,previous_hash,hash) VALUES (?,?,?,?,?)", (at, kind, body, prior, current))
        log.info(canonical({"at": at, "kind": kind, "payload": payload, "previous_hash": prior, "hash": current}))

    def verify_audit(self):
        prior = "0" * 64
        for row in self.db.execute("SELECT at,kind,payload,previous_hash,hash FROM decisions ORDER BY seq"):
            expected = sha256((prior + row["at"] + row["kind"] + row["payload"]).encode()).hexdigest()
            if row["previous_hash"] != prior or row["hash"] != expected:
                raise ValueError("risk audit chain corrupt")
            prior = row["hash"]
        return True

    def state(self):
        row = self.db.execute("SELECT * FROM state WHERE id=1").fetchone()
        if not row or digest(json.loads(row["payload"])) != row["hash"]:
            raise ValueError("risk state unavailable or corrupt")
        return row["version"], Snapshot.model_validate_json(row["payload"])

    def set_state(self, snapshot: Snapshot):
        snapshot = Snapshot.model_validate(snapshot.model_dump())
        with self.transaction():
            previous = self.db.execute("SELECT version,payload FROM state WHERE id=1").fetchone()
            if snapshot.as_of > datetime.now(timezone.utc) + timedelta(seconds=5):
                raise ValueError("future snapshot")
            if previous:
                old = Snapshot.model_validate_json(previous["payload"])
                if snapshot.as_of <= old.as_of or snapshot.report_id == old.report_id or snapshot.broker_report_id == old.broker_report_id:
                    raise ValueError("snapshot and broker report must advance")
                previous_instruments = {i.symbol: i for i in old.instruments}
                for current_instrument in snapshot.instruments:
                    prior = previous_instruments.get(current_instrument.symbol)
                    if prior and current_instrument.daily_volume < prior.daily_volume * self.limits.min_volume_ratio:
                        self.db.execute("INSERT INTO controls VALUES ('symbol',?,1,'liquidity deterioration') ON CONFLICT(scope,key) DO UPDATE SET suspended=1,reason=excluded.reason", (current_instrument.symbol,))
                        self.audit("alert", {"reason": "LIQUIDITY_DETERIORATION", "symbol": current_instrument.symbol})
                old_positions = {p.symbol: p.quantity for p in old.positions}
                new_positions = {p.symbol: p.quantity for p in snapshot.positions}
                expected = dict(old_positions)
                for row in self.db.execute("SELECT payload FROM fills"):
                    fill = Fill.model_validate_json(row[0])
                    if fill.executed_at > old.as_of:
                        expected[fill.symbol] = expected.get(fill.symbol, 0) + (1 if fill.side == "buy" else -1) * fill.quantity
                if any(abs(expected.get(symbol, 0) - new_positions.get(symbol, 0)) > 1e-7 for symbol in set(expected) | set(new_positions)):
                    self.db.execute("UPDATE controls SET suspended=1,reason='unexpected position change' WHERE scope='global' AND key=''")
                    self.audit("alert", {"reason": "UNEXPECTED_POSITION_CHANGE", "report_id": snapshot.report_id})
            known_open = {row[0] for row in self.db.execute("SELECT order_id FROM consumed_orders")}
            if set(snapshot.broker_open_order_ids) - known_open:
                self.db.execute("UPDATE controls SET suspended=1,reason='unknown broker order' WHERE scope='global' AND key=''")
                self.audit("alert", {"reason": "UNKNOWN_BROKER_ORDER", "report_id": snapshot.report_id})
            version = (previous["version"] + 1) if previous else 1
            data = snapshot.model_dump(mode="json")
            self.db.execute("INSERT INTO state(id,version,payload,hash) VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,payload=excluded.payload,hash=excluded.hash", (version, canonical(data), digest(data)))
            self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
            assessed = metrics(snapshot)
            equity = assessed["equity"]
            breach = []
            if (snapshot.daily_start_equity - equity) / snapshot.daily_start_equity > self.limits.max_daily_loss_fraction:
                breach.append("DAILY_LOSS")
            if (snapshot.weekly_start_equity - equity) / snapshot.weekly_start_equity > self.limits.max_weekly_loss_fraction:
                breach.append("WEEKLY_LOSS")
            if assessed["max_drawdown_fraction"] > self.limits.max_drawdown_fraction:
                breach.append("PORTFOLIO_DRAWDOWN")
            if assessed["annual_volatility"] > self.limits.max_annual_volatility:
                breach.append("PORTFOLIO_VOLATILITY")
            if abs(assessed["beta"]) > self.limits.max_abs_beta:
                breach.append("MARKET_BETA")
            if assessed["var_95_fraction"] > self.limits.max_var_fraction:
                breach.append("VALUE_AT_RISK")
            if assessed["expected_shortfall_95_fraction"] > self.limits.max_expected_shortfall_fraction:
                breach.append("EXPECTED_SHORTFALL")
            if assessed["gross_fraction"] > self.limits.max_gross_fraction or abs(assessed["net_fraction"]) > self.limits.max_net_fraction:
                breach.append("EXPOSURE")
            if assessed["max_abs_correlation"] > self.limits.max_correlation:
                breach.append("CORRELATION")
            if any(abs(value) > self.limits.max_factor_exposure for value in assessed["factor_exposure"].values()):
                breach.append("FACTOR_EXPOSURE")
            if any(-loss / equity > self.limits.max_stress_loss_fraction for loss in assessed["stress_pnl"].values()):
                breach.append("STRESS_LOSS")
            for strategy, peak in snapshot.strategy_peak_equity.items():
                current = snapshot.strategy_equity.get(strategy)
                if current is None or peak <= 0 or (peak - current) / peak > self.limits.max_strategy_drawdown_fraction:
                    self.db.execute("INSERT INTO controls VALUES ('strategy',?,1,'strategy drawdown') ON CONFLICT(scope,key) DO UPDATE SET suspended=1,reason=excluded.reason", (strategy,))
                    self.audit("alert", {"reason": "STRATEGY_DRAWDOWN", "strategy": strategy})
            if breach:
                self.db.execute("UPDATE controls SET suspended=1,reason=? WHERE scope='global' AND key=''", (",".join(breach),))
                self.audit("alert", {"reasons": breach, "report_id": snapshot.report_id})
            self.audit("state", {"version": version, "report_id": snapshot.report_id, "hash": digest(data), "metrics": assessed})
            return {"version": version, "metrics": assessed, "alerts": breach}

    def enable_reduction_mode(self, reason):
        if self.limits.reduction_policy != "manual_reduce_only":
            raise ValueError("reduction mode prohibited by policy")
        with self.transaction():
            _, snapshot = self.state()
            now = datetime.now(timezone.utc)
            if now - snapshot.as_of > timedelta(seconds=self.limits.max_account_age_seconds):
                raise ValueError("stale broker state")
            current = self.db.execute("SELECT suspended,reason FROM controls WHERE scope='global' AND key=''").fetchone()
            allowed = ("DAILY_LOSS", "WEEKLY_LOSS", "PORTFOLIO_DRAWDOWN", "EXPOSURE", "PORTFOLIO_VOLATILITY", "MARKET_BETA", "VALUE_AT_RISK", "EXPECTED_SHORTFALL", "FACTOR_EXPOSURE", "STRESS_LOSS")
            if not current or current[0] != 1 or not any(code in current[1] for code in allowed):
                raise ValueError("reduction mode requires a financial breach")
            if self.db.execute("SELECT 1 FROM approvals WHERE status IN ('active','consumed') LIMIT 1").fetchone():
                raise ValueError("outstanding orders require reconciliation")
            self.db.execute("UPDATE controls SET suspended=2,reason=? WHERE scope='global' AND key=''", (reason,))
            self.audit("reduction_mode", {"reason": reason})
            return {"status": "reduce_only"}

    def control(self, item: Control):
        key = item.key if item.scope != "global" else ""
        if item.scope != "global" and not key:
            raise ValueError("control key required")
        with self.transaction():
            if not item.suspended:
                self.state()  # recovery requires a valid reconciled state
            self.db.execute("INSERT INTO controls VALUES (?,?,?,?) ON CONFLICT(scope,key) DO UPDATE SET suspended=excluded.suspended,reason=excluded.reason", (item.scope, key, int(item.suspended), item.reason))
            self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
            self.audit("control", item.model_dump())
        return {"status": "suspended" if item.suspended else "resumed"}

    def monitor_once(self):
        now = datetime.now(timezone.utc)
        reasons = []
        with self.transaction():
            self._expire(now)
            try:
                _, snapshot = self.state()
                if snapshot.as_of > now or now - snapshot.as_of > timedelta(seconds=self.limits.max_account_age_seconds):
                    reasons.append("STALE_ACCOUNT")
                if any(i.as_of > now or now - i.as_of > timedelta(seconds=self.limits.max_market_age_seconds) for i in snapshot.instruments):
                    reasons.append("STALE_MARKET")
                for name in self.limits.required_services:
                    row = self.db.execute("SELECT at FROM heartbeats WHERE service=?", (name,)).fetchone()
                    if not row or now - datetime.fromisoformat(row[0]) > timedelta(seconds=self.limits.max_heartbeat_age_seconds):
                        reasons.append("SERVICE_HEARTBEAT_STALE")
            except (ValueError, sqlite3.Error):
                reasons.append("STATE_UNAVAILABLE")
            if reasons:
                reason = ",".join(sorted(set(reasons)))
                current = self.db.execute("SELECT suspended,reason FROM controls WHERE scope='global' AND key=''").fetchone()
                if not current or not current[0] or current[1] != reason:
                    self.db.execute("INSERT INTO controls VALUES ('global','',1,?) ON CONFLICT(scope,key) DO UPDATE SET suspended=1,reason=excluded.reason", (reason,))
                    self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
                    self.audit("alert", {"reasons": sorted(set(reasons))})
            return {"healthy": not reasons, "reasons": sorted(set(reasons))}

    def heartbeat(self, name):
        if name not in self.limits.required_services:
            raise ValueError("unknown service")
        with self.transaction():
            at = datetime.now(timezone.utc).isoformat()
            self.db.execute("INSERT INTO heartbeats VALUES (?,?) ON CONFLICT(service) DO UPDATE SET at=excluded.at", (name, at))
        return {"service": name, "at": at}

    def trip(self, reason):
        with self.transaction():
            self.db.execute("UPDATE controls SET suspended=1,reason=? WHERE scope='global' AND key=''", (reason,))
            self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
            self.audit("alert", {"reason": reason})
        return {"status": "suspended"}

    def request_cancellation(self, reason):
        with self.transaction():
            ident = uuid.uuid4().hex
            at = datetime.now(timezone.utc).isoformat()
            self.db.execute("INSERT INTO cancel_requests(id,at,reason,status) VALUES (?,?,?,'pending')", (ident, at, reason))
            self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
            self.db.execute("UPDATE controls SET suspended=1,reason=? WHERE scope='global' AND key=''", (reason,))
            self.audit("cancel_request", {"id": ident, "reason": reason})
            return {"request_id": ident, "status": "requested"}

    def cancellation_requests(self):
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM cancel_requests WHERE status='pending' ORDER BY at")]

    def acknowledge_cancellation(self, request_id):
        with self.transaction():
            row = self.db.execute("SELECT status FROM cancel_requests WHERE id=?", (request_id,)).fetchone()
            if not row or row[0] != "pending":
                raise ValueError("unknown or already acknowledged cancellation")
            self.db.execute("UPDATE cancel_requests SET status='acknowledged' WHERE id=?", (request_id,))
            self.audit("cancel_ack", {"request_id": request_id})
            return {"status": "acknowledged"}

    def release_consumed(self, approval_id, broker_report_id, reason):
        with self.transaction():
            _, snapshot = self.state()
            if broker_report_id != snapshot.broker_report_id or not snapshot.broker_reconciled:
                raise ValueError("fresh broker reconciliation required")
            row = self.db.execute("SELECT orders,status FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not row or row["status"] != "consumed":
                raise ValueError("consumed approval required")
            consumed_at = self.db.execute("SELECT MAX(consumed_at) FROM consumed_orders WHERE approval_id=?", (approval_id,)).fetchone()[0]
            if not consumed_at or snapshot.as_of <= datetime.fromisoformat(consumed_at):
                raise ValueError("broker report must postdate approval consumption")
            if any(order[0] in snapshot.broker_open_order_ids for order in json.loads(row["orders"])):
                raise ValueError("broker order still open")
            self.db.execute("UPDATE approvals SET status='released',reserved_cash=0 WHERE id=?", (approval_id,))
            self.audit("manual_release", {"approval_id": approval_id, "broker_report_id": broker_report_id, "reason": reason})
            return {"status": "released"}

    def _blocked(self, order, reduction_allowed=False):
        subjects = [("global", ""), ("symbol", order.symbol)]
        subjects.extend(("strategy", strategy) for strategy in ({order.strategy} | set(order.strategy_contributions)))
        for scope, key in subjects:
            row = self.db.execute("SELECT suspended FROM controls WHERE scope=? AND key=?", (scope, key)).fetchone()
            if row and row[0] and not (scope == "global" and row[0] == 2 and reduction_allowed):
                return True
        return False

    def _expire(self, now):
        self.db.execute("UPDATE approvals SET status='expired',reserved_cash=0 WHERE status='active' AND expires_at<=?", (now.isoformat(),))

    def decide(self, proposal: Proposal):
        now = datetime.now(timezone.utc)
        data = proposal.model_dump(mode="json")
        payload_hash = digest(data)
        with self.transaction():
            self.verify_audit()
            self._expire(now)
            old = self.db.execute("SELECT * FROM approvals WHERE proposal_id=?", (proposal.proposal_id,)).fetchone()
            if old:
                if old["payload_hash"] != payload_hash:
                    raise ValueError("proposal ID reused with changed payload")
                return self._decision(old)
            reasons = []
            try:
                version, snapshot = self.state()
                instruments = {i.symbol: i for i in snapshot.instruments}
                assessed = metrics(snapshot)
                projected = assessed
                equity = assessed["equity"]
                if now - snapshot.as_of > timedelta(seconds=self.limits.max_account_age_seconds) or snapshot.as_of > now:
                    reasons.append("STALE_ACCOUNT")
                if any(now - instrument.as_of > timedelta(seconds=self.limits.max_market_age_seconds) or instrument.as_of > now for instrument in snapshot.instruments):
                    reasons.append("STALE_MARKET")
                if not snapshot.broker_reconciled:
                    reasons.append("BROKER_UNRECONCILED")
                for name in self.limits.required_services:
                    heartbeat = self.db.execute("SELECT at FROM heartbeats WHERE service=?", (name,)).fetchone()
                    if not heartbeat or now - datetime.fromisoformat(heartbeat[0]) > timedelta(seconds=self.limits.max_heartbeat_age_seconds):
                        reasons.append("SERVICE_HEARTBEAT_STALE")
                if proposal.account_report_id != snapshot.report_id or proposal.account_version != snapshot.portfolio_account_version:
                    reasons.append("ACCOUNT_VERSION_MISMATCH")
                if proposal.expires_at <= now or proposal.created_at > now + timedelta(seconds=5):
                    reasons.append("EXPIRED_PROPOSAL")
                positions = {p.symbol: p.quantity for p in snapshot.positions}
                available_to_sell = dict(positions)
                if any(q < 0 for q in positions.values()):
                    reasons.append("SHORT_RESTRICTED")
                for pending in self.db.execute("SELECT orders FROM approvals WHERE status IN ('active','consumed')"):
                    for prior in json.loads(pending[0]):
                        if prior[2] == "buy":
                            positions[prior[1]] = positions.get(prior[1], 0) + prior[3]
                        else:
                            available_to_sell[prior[1]] = available_to_sell.get(prior[1], 0) - prior[3]
                reserved = self.db.execute("SELECT COALESCE(SUM(reserved_cash),0) FROM approvals WHERE status IN ('active','consumed')").fetchone()[0]
                buys = 0.0
                active_ids = {o[0] for row in self.db.execute("SELECT orders FROM approvals") for o in json.loads(row[0])}
                seen_symbols = set()
                global_control = self.db.execute("SELECT suspended FROM controls WHERE scope='global' AND key='' ").fetchone()
                reduction_allowed = bool(global_control and global_control[0] == 2 and all(o.side == "sell" and o.quantity <= max(0, available_to_sell.get(o.symbol, 0)) for o in proposal.orders))
                if reduction_allowed and self.db.execute("SELECT 1 FROM approvals WHERE status IN ('active','consumed') LIMIT 1").fetchone():
                    reduction_allowed = False
                for order in proposal.orders:
                    if order.symbol in seen_symbols or order.idempotency_id in active_ids:
                        reasons.append("DUPLICATE_ORDER")
                    seen_symbols.add(order.symbol)
                    if self._blocked(order, reduction_allowed):
                        reasons.append("TRADING_SUSPENDED")
                    instrument = instruments.get(order.symbol)
                    if instrument is None or not instrument.tradable or order.symbol not in self.limits.allowed_symbols:
                        reasons.append("UNSUPPORTED_INSTRUMENT")
                        continue
                    if instrument.asset_class not in self.limits.allowed_asset_classes or order.strategy not in self.limits.allowed_strategies or any(strategy not in self.limits.allowed_strategies for strategy in order.strategy_contributions):
                        reasons.append("UNSUPPORTED_INSTRUMENT")
                    if now - instrument.as_of > timedelta(seconds=self.limits.max_market_age_seconds) or instrument.as_of > now:
                        reasons.append("STALE_MARKET")
                    if abs(order.reference_price / instrument.price - 1) > self.limits.max_slippage_fraction:
                        reasons.append("PRICE_DEVIATION")
                    notional = order.quantity * max(instrument.price, order.reference_price) * (1 + self.limits.max_slippage_fraction)
                    if notional + order.estimated_cost > self.limits.max_order_value:
                        reasons.append("MAX_ORDER_VALUE")
                    if instrument.daily_volume < self.limits.min_daily_volume:
                        reasons.append("MIN_VOLUME")
                    if order.quantity / instrument.daily_volume > self.limits.max_participation_fraction:
                        reasons.append("MAX_PARTICIPATION")
                    if instrument.spread_fraction is not None and instrument.spread_fraction > self.limits.max_spread_fraction:
                        reasons.append("MAX_SPREAD")
                    if instrument.spread_fraction is None:
                        reasons.append("SPREAD_UNAVAILABLE")
                    if order.estimated_cost / notional > self.limits.max_slippage_fraction:
                        reasons.append("MAX_SLIPPAGE")
                    sign = 1 if order.side == "buy" else -1
                    if sign > 0:
                        positions[order.symbol] = positions.get(order.symbol, 0) + order.quantity
                    else:
                        available_to_sell[order.symbol] = available_to_sell.get(order.symbol, 0) - order.quantity
                        if available_to_sell[order.symbol] < -1e-8:
                            reasons.append("SHORT_RESTRICTED")
                    if abs(positions[order.symbol]) / (instrument.daily_volume * self.limits.max_participation_fraction) > self.limits.max_liquidation_days:
                        reasons.append("LIQUIDATION_TIME")
                    if sign > 0:
                        buys += notional + order.estimated_cost
                if buys + reserved > snapshot.cash:
                    reasons.append("INSUFFICIENT_CASH_OR_RESERVATION")
                if all(s in instruments for s in positions):
                    by_symbol, groups = exposure(positions, instruments, equity)
                    if any(abs(q) > self.limits.max_position_quantity for q in positions.values()):
                        reasons.append("MAX_POSITION_QUANTITY")
                    if any(abs(v) > self.limits.max_position_value for v in by_symbol.values()):
                        reasons.append("MAX_POSITION_VALUE")
                    if any(abs(v) / equity > self.limits.max_symbol_fraction for v in by_symbol.values()):
                        reasons.append("SYMBOL_CONCENTRATION")
                    gross = sum(abs(v) for v in by_symbol.values()) / equity
                    net = abs(sum(by_symbol.values())) / equity
                    if gross > self.limits.max_gross_fraction:
                        reasons.append("GROSS_EXPOSURE")
                    if net > self.limits.max_net_fraction:
                        reasons.append("NET_EXPOSURE")
                    if gross > self.limits.max_leverage:
                        reasons.append("LEVERAGE")
                    for name, limit, reason in (("sector", self.limits.max_sector_fraction, "SECTOR_EXPOSURE"), ("asset_class", self.limits.max_asset_class_fraction, "ASSET_CLASS_EXPOSURE")):
                        if any(v / equity > limit for v in groups[name].values()):
                            reasons.append(reason)
                    projected = metrics(snapshot, positions)
                    strategy_values = {}
                    for p in snapshot.positions:
                        strategy_values[p.strategy] = strategy_values.get(p.strategy, 0) + abs(p.quantity * instruments[p.symbol].price)
                    for pending in self.db.execute("SELECT orders FROM approvals WHERE status IN ('active','consumed')"):
                        for prior in json.loads(pending[0]):
                            if prior[2] == "buy" and prior[1] in instruments:
                                for strategy, fraction in (prior[6] or {prior[5]: 1}).items():
                                    strategy_values[strategy] = strategy_values.get(strategy, 0) + fraction * prior[3] * instruments[prior[1]].price
                    for order in proposal.orders:
                        if order.symbol in instruments and order.side == "buy":
                            for strategy, fraction in (order.strategy_contributions or {order.strategy: 1}).items():
                                strategy_values[strategy] = strategy_values.get(strategy, 0) + fraction * order.quantity * instruments[order.symbol].price
                    if any(v / equity > self.limits.max_strategy_fraction for v in strategy_values.values()):
                        reasons.append("STRATEGY_EXPOSURE")
                if projected["annual_volatility"] > self.limits.max_annual_volatility:
                    reasons.append("PORTFOLIO_VOLATILITY")
                if abs(projected["beta"]) > self.limits.max_abs_beta:
                    reasons.append("MARKET_BETA")
                if projected["var_95_fraction"] > self.limits.max_var_fraction:
                    reasons.append("VALUE_AT_RISK")
                if projected["expected_shortfall_95_fraction"] > self.limits.max_expected_shortfall_fraction:
                    reasons.append("EXPECTED_SHORTFALL")
                if projected["max_abs_correlation"] > self.limits.max_correlation:
                    reasons.append("CORRELATION")
                if any(abs(v) > self.limits.max_factor_exposure for v in projected["factor_exposure"].values()):
                    reasons.append("FACTOR_EXPOSURE")
                if any(-loss / equity > self.limits.max_stress_loss_fraction for loss in projected["stress_pnl"].values()):
                    reasons.append("STRESS_LOSS")
                if (snapshot.daily_start_equity - equity) / snapshot.daily_start_equity > self.limits.max_daily_loss_fraction:
                    reasons.append("DAILY_LOSS")
                if (snapshot.weekly_start_equity - equity) / snapshot.weekly_start_equity > self.limits.max_weekly_loss_fraction:
                    reasons.append("WEEKLY_LOSS")
                if assessed["max_drawdown_fraction"] > self.limits.max_drawdown_fraction:
                    reasons.append("PORTFOLIO_DRAWDOWN")
                if any((peak - snapshot.strategy_equity.get(s, 0)) / peak > self.limits.max_strategy_drawdown_fraction for s, peak in snapshot.strategy_peak_equity.items()):
                    reasons.append("STRATEGY_DRAWDOWN")
                if reduction_allowed:
                    reduced = {p.symbol: p.quantity for p in snapshot.positions}
                    for order in proposal.orders:
                        reduced[order.symbol] -= order.quantity
                    after = metrics(snapshot, reduced)
                    before = assessed
                    comparisons = [
                        (after["annual_volatility"], before["annual_volatility"]),
                        (abs(after["beta"]), abs(before["beta"])),
                        (after["var_95_fraction"], before["var_95_fraction"]),
                        (after["expected_shortfall_95_fraction"], before["expected_shortfall_95_fraction"]),
                        (after["gross_fraction"], before["gross_fraction"]),
                        (abs(after["net_fraction"]), abs(before["net_fraction"])),
                        (after["max_abs_correlation"], before["max_abs_correlation"]),
                    ]
                    comparisons += [(abs(after["factor_exposure"].get(k, 0)), abs(v)) for k, v in before["factor_exposure"].items()]
                    comparisons += [(-after["stress_pnl"][k], -v) for k, v in before["stress_pnl"].items()]
                    if any(new > old + 1e-9 for new, old in comparisons):
                        reasons.append("REDUCTION_NOT_CONSERVATIVE")
                    else:
                        reducible = {"MAX_POSITION_VALUE", "MAX_POSITION_QUANTITY", "SYMBOL_CONCENTRATION", "GROSS_EXPOSURE", "NET_EXPOSURE", "LEVERAGE", "SECTOR_EXPOSURE", "ASSET_CLASS_EXPOSURE", "STRATEGY_EXPOSURE", "PORTFOLIO_VOLATILITY", "MARKET_BETA", "VALUE_AT_RISK", "EXPECTED_SHORTFALL", "CORRELATION", "FACTOR_EXPOSURE", "STRESS_LOSS", "DAILY_LOSS", "WEEKLY_LOSS", "PORTFOLIO_DRAWDOWN", "STRATEGY_DRAWDOWN"}
                        reasons = [reason for reason in reasons if reason not in reducible]
            except (ValueError, KeyError, TypeError, sqlite3.Error):
                version = 0
                reasons.append("STATE_UNAVAILABLE")
                buys = 0
            status = "rejected" if reasons else "active"
            approval_id = uuid.uuid4().hex
            expires = min(proposal.expires_at, now + timedelta(seconds=self.limits.max_approval_seconds))
            token_body = f"{approval_id}:{proposal.proposal_id}:{payload_hash}:{version}:{expires.isoformat()}"
            token = hmac.new(self.signing_key, token_body.encode(), sha256).hexdigest()
            order_ids = [[o.idempotency_id, o.symbol, o.side, o.quantity, o.reference_price, o.strategy, o.strategy_contributions] for o in proposal.orders]
            self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?)", (approval_id, proposal.proposal_id, payload_hash, version, status, expires.isoformat(), token, buys if status == "active" else 0, canonical(order_ids)))
            self.audit("decision", {"approval_id": approval_id, "proposal_id": proposal.proposal_id, "status": status, "reasons": sorted(set(reasons)), "payload_hash": payload_hash})
            return {"contract_version": "1", "proposal_id": proposal.proposal_id, "decision_id": approval_id, "status": "approved" if status == "active" else "rejected", "reasons": sorted(set(reasons)), "approval": {"token": token, "expires_at": expires.isoformat(), "payload_hash": payload_hash, "orders": order_ids, "execution_policy": "limit_only"} if status == "active" else None}

    def get_approval(self, proposal_id):
        with self.transaction():
            self.verify_audit()
            self._expire(datetime.now(timezone.utc))
            row = self.db.execute("SELECT * FROM approvals WHERE proposal_id=?", (proposal_id,)).fetchone()
            if not row:
                raise ValueError("unknown proposal")
            return self._decision(row)

    def _decision(self, row):
        status = "approved" if row["status"] == "active" and datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc) else "rejected"
        return {"contract_version": "1", "proposal_id": row["proposal_id"], "decision_id": row["id"], "status": status, "reasons": [] if status == "approved" else [row["status"].upper()], "approval": {"token": row["token"], "expires_at": row["expires_at"], "payload_hash": row["payload_hash"], "orders": json.loads(row["orders"]), "execution_policy": "limit_only"} if status == "approved" else None}

    def consume(self, approval_id, token, order_id, exact_order):
        with self.transaction():
            self.verify_audit()
            self._expire(datetime.now(timezone.utc))
            row = self.db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not row or row["status"] != "active":
                raise ValueError("approval invalid or revoked")
            token_body = f"{row['id']}:{row['proposal_id']}:{row['payload_hash']}:{row['state_version']}:{row['expires_at']}"
            expected_token = hmac.new(self.signing_key, token_body.encode(), sha256).hexdigest()
            if not hmac.compare_digest(token, row["token"]) or not hmac.compare_digest(token, expected_token):
                raise ValueError("approval invalid or revoked")
            version, snapshot = self.state()
            now = datetime.now(timezone.utc)
            if now - snapshot.as_of > timedelta(seconds=self.limits.max_account_age_seconds) or any(now - i.as_of > timedelta(seconds=self.limits.max_market_age_seconds) for i in snapshot.instruments):
                raise ValueError("risk state stale")
            for name in self.limits.required_services:
                heartbeat = self.db.execute("SELECT at FROM heartbeats WHERE service=?", (name,)).fetchone()
                if not heartbeat or now - datetime.fromisoformat(heartbeat[0]) > timedelta(seconds=self.limits.max_heartbeat_age_seconds):
                    raise ValueError("service heartbeat stale")
            if version != row["state_version"]:
                raise ValueError("risk state changed")
            orders = json.loads(row["orders"])
            if self.db.execute("SELECT 1 FROM consumed_orders WHERE order_id=?", (order_id,)).fetchone():
                raise ValueError("approval replay")
            if exact_order not in orders or exact_order[0] != order_id:
                raise ValueError("order parameters differ")
            if self.db.execute("SELECT 1 FROM controls WHERE suspended=1 LIMIT 1").fetchone():
                raise ValueError("trading suspended")
            self.db.execute("INSERT INTO consumed_orders VALUES (?,?,?)", (order_id, approval_id, datetime.now(timezone.utc).isoformat()))
            remaining = [o for o in orders if not self.db.execute("SELECT 1 FROM consumed_orders WHERE order_id=?", (o[0],)).fetchone()]
            self.db.execute("UPDATE approvals SET status=? WHERE id=?", ("active" if remaining else "consumed", approval_id))
            self.audit("consume", {"approval_id": approval_id, "order_id": order_id})
            return {"status": "consumed", "approval_id": approval_id, "order_id": order_id}

    def fill(self, fill: Fill):
        with self.transaction():
            _, snapshot = self.state()
            if fill.executed_at.tzinfo is None or fill.executed_at < snapshot.as_of - timedelta(seconds=self.limits.max_account_age_seconds):
                raise ValueError("stale or undated execution")
            if self.db.execute("SELECT 1 FROM fills WHERE fill_id=?", (fill.fill_id,)).fetchone():
                raise ValueError("duplicate execution")
            row = self.db.execute("SELECT orders FROM approvals WHERE id=?", (fill.approval_id,)).fetchone()
            if not self.db.execute("SELECT 1 FROM consumed_orders WHERE order_id=? AND approval_id=?", (fill.order_id, fill.approval_id)).fetchone():
                raise ValueError("execution lacks consumed approval")
            approved = next((o for o in json.loads(row[0]) if o[0] == fill.order_id and o[1] == fill.symbol and o[2] == fill.side), None) if row else None
            if not approved:
                raise ValueError("execution differs from approval")
            if (fill.side == "buy" and fill.price > approved[4] + 1e-8) or (fill.side == "sell" and fill.price < approved[4] - 1e-8):
                raise ValueError("execution price violates approved limit")
            filled = sum(Fill.model_validate_json(prior[0]).quantity for prior in self.db.execute("SELECT payload FROM fills WHERE order_id=?", (fill.order_id,)))
            if filled + fill.quantity > approved[3] + 1e-8:
                raise ValueError("execution exceeds approved quantity")
            self.db.execute("INSERT INTO fills VALUES (?,?,?,?)", (fill.fill_id, fill.approval_id, fill.order_id, canonical(fill.model_dump(mode="json"))))
            self.db.execute("UPDATE approvals SET status='revoked',reserved_cash=0 WHERE status='active'")
            self.audit("fill", fill.model_dump(mode="json"))
            return {"status": "recorded"}

    def get_fill(self, fill_id):
        with self.lock:
            self.verify_audit()
            row = self.db.execute("SELECT payload FROM fills WHERE fill_id=?", (fill_id,)).fetchone()
            if not row:
                raise ValueError("unknown execution")
            return {"status": "recorded", "fill": json.loads(row[0])}

    def close(self):
        self.db.close()
