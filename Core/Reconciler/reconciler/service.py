"""Builds the AccountSnapshot (Portfolio Manager) and Snapshot (Risk
Management) payloads from live broker + market data. Pure functions over
already-fetched data, plus a small State object for the cross-cycle memory
neither upstream service tracks (equity history, week-start equity, and
per-strategy peak equity -- reset on pod restart; this is a stateless
service by design, see Core/Reconciler/README.md)."""

from dataclasses import dataclass, field
from datetime import timezone


def attach_strategy_tags(positions, strategy_by_symbol):
    """Alpaca reports no strategy attribution; copy it in from Portfolio
    Manager's own stored positions (by symbol). A symbol Portfolio Manager
    has no record of (e.g. a manually-opened position) is "unassigned"."""
    return [{**p, "strategy": strategy_by_symbol.get(p["symbol"], "unassigned")} for p in positions]


def build_account_snapshot(account, positions, report_id, as_of):
    return {
        "contract_version": "1",
        "report_id": report_id,
        "as_of": as_of.isoformat(),
        "cash": float(account["cash"]),
        # shortcut: Alpaca's /v2/account exposes no cumulative realized P&L;
        # computing it precisely needs the activities API. Reported as 0.0
        # until that's added -- Portfolio Manager's own fill bookkeeping
        # still accrues correctly between reconciles, this only affects the
        # absolute value a broker reconcile resets it to.
        "realized_pnl_total": 0.0,
        "positions": [
            {
                "symbol": p["symbol"],
                "quantity": float(p["qty"]) * (1 if p["side"] == "long" else -1),
                "average_cost": float(p["avg_entry_price"]),
                "realized_pnl": 0.0,
                "strategy": None if p["strategy"] == "unassigned" else p["strategy"],
            }
            for p in positions
        ],
        "allow_short": False,
        "allow_fractional": False,
    }


def build_risk_snapshot(account, positions, open_orders, instruments, state, report_id, as_of, portfolio_account_version):
    cash = float(account["cash"])
    instrument_price = {i["symbol"]: i["price"] for i in instruments}
    # Deliberately NOT Alpaca's own account["equity"]: Risk Management's
    # Snapshot.consistent() independently recomputes equity as
    # cash + sum(quantity * instrument price) from this same payload and
    # rejects the whole state update (422) if it disagrees by more than
    # ~1bp. Alpaca's equity field is marked from Alpaca's own feed at
    # Alpaca's own instant, not from the `instruments` prices this
    # Reconciler cycle already fetched, so the two almost never agreed
    # that closely -- confirmed 2026-12-15: every single cycle failed with
    # "equity history disagrees with positions and cash" until this used
    # the same cash/positions/instrument-price inputs the check itself
    # uses, which makes them agree exactly (modulo float rounding) by
    # construction instead of by coincidence.
    equity = cash + sum(
        float(p["qty"]) * (1 if p["side"] == "long" else -1) * instrument_price[p["symbol"]]
        for p in positions
    )
    equity_history = state.observe_equity(equity, as_of)
    strategy_market_value = {}
    for p in positions:
        qty = float(p["qty"]) * (1 if p["side"] == "long" else -1)
        strategy_market_value[p["strategy"]] = strategy_market_value.get(p["strategy"], 0.0) + qty * float(p["current_price"])
    strategy_peak_equity = state.observe_strategy_peak(strategy_market_value)
    return {
        "report_id": report_id,
        "portfolio_account_version": portfolio_account_version,
        "as_of": as_of.isoformat(),
        "cash": float(account["cash"]),
        "positions": [
            {
                "symbol": p["symbol"],
                "quantity": float(p["qty"]) * (1 if p["side"] == "long" else -1),
                "strategy": p["strategy"],
            }
            for p in positions
        ],
        "instruments": instruments,
        "equity_history": equity_history,
        # Alpaca's last_equity is the prior trading day's closing equity --
        # exactly daily_start_equity's definition.
        "daily_start_equity": float(account["last_equity"]),
        "weekly_start_equity": state.weekly_start_equity,
        "strategy_peak_equity": strategy_peak_equity,
        "strategy_equity": strategy_market_value,
        "broker_reconciled": True,
        "broker_report_id": report_id,
        "broker_open_order_ids": [o["id"] for o in open_orders],
    }


def build_instrument(symbol, price, as_of, asset_class, sector, volume, spread_fraction, beta, returns):
    return {
        "symbol": symbol,
        "price": price,
        "as_of": as_of.isoformat(),
        "asset_class": asset_class,
        "sector": sector,
        "daily_volume": volume,
        "spread_fraction": spread_fraction,
        "beta": beta,
        # shortcut: single-factor model (market beta only). A real
        # multi-factor model (size, value, momentum, ...) would replace
        # this dict with more entries once one exists in this codebase.
        "factors": {"market": beta},
        "returns": returns,
        "tradable": True,
    }


@dataclass
class State:
    equity_history: list = field(default_factory=list)
    weekly_start_equity: float | None = None
    strategy_peak_equity: dict = field(default_factory=dict)
    _week_key: str | None = None
    max_equity_history: int = 30

    def observe_equity(self, equity, as_of):
        self.equity_history.append(equity)
        if len(self.equity_history) > self.max_equity_history:
            self.equity_history = self.equity_history[-self.max_equity_history:]
        week_key = as_of.astimezone(timezone.utc).strftime("%G-W%V")
        if week_key != self._week_key:
            self._week_key = week_key
            self.weekly_start_equity = equity
        if len(self.equity_history) >= 2:
            return list(self.equity_history)
        return [equity, equity]

    def observe_strategy_peak(self, strategy_equity):
        for strategy, value in strategy_equity.items():
            self.strategy_peak_equity[strategy] = max(self.strategy_peak_equity.get(strategy, value), value)
        return dict(self.strategy_peak_equity)
