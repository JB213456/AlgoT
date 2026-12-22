from datetime import datetime, timezone
from reconciler.service import (
    State, attach_strategy_tags, build_account_snapshot, build_instrument, build_risk_snapshot,
)

ACCOUNT = {"cash": "1000.0", "equity": "2000.0", "last_equity": "1950.0"}
POSITIONS = [
    {"symbol": "AAPL", "qty": "2", "side": "long", "avg_entry_price": "100.0", "current_price": "110.0"},
    {"symbol": "MSFT", "qty": "3", "side": "short", "avg_entry_price": "50.0", "current_price": "48.0"},
]
AS_OF = datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_attach_strategy_tags_preserves_known_and_defaults_unknown():
    tagged = attach_strategy_tags(POSITIONS, {"AAPL": "QualityCompound"})
    by_symbol = {p["symbol"]: p["strategy"] for p in tagged}
    assert by_symbol == {"AAPL": "QualityCompound", "MSFT": "unassigned"}


def test_build_account_snapshot_signs_short_quantity_negative_and_maps_unassigned_to_none():
    tagged = attach_strategy_tags(POSITIONS, {"AAPL": "QualityCompound"})
    snap = build_account_snapshot(ACCOUNT, tagged, "r1", AS_OF)
    by_symbol = {p["symbol"]: p for p in snap["positions"]}
    assert by_symbol["AAPL"]["quantity"] == 2.0
    assert by_symbol["AAPL"]["strategy"] == "QualityCompound"
    assert by_symbol["MSFT"]["quantity"] == -3.0
    assert by_symbol["MSFT"]["strategy"] is None
    assert snap["cash"] == 1000.0
    assert snap["realized_pnl_total"] == 0.0


def test_build_risk_snapshot_tracks_equity_history_and_strategy_peak_across_calls():
    tagged = attach_strategy_tags(POSITIONS, {"AAPL": "QualityCompound"})
    state = State()
    instruments = [
        build_instrument("AAPL", 110.0, AS_OF, "equity", "AAPL", 1_000_000.0, 0.001, 1.1, [0.01] * 61),
        build_instrument("MSFT", 48.0, AS_OF, "equity", "MSFT", 2_000_000.0, 0.001, 1.2, [0.01] * 61),
    ]
    # equity is cash + sum(quantity * instrument price), not account["equity"]
    # -- see build_risk_snapshot's comment: Risk Management independently
    # recomputes it the same way and 422s if the two disagree by more than
    # ~1bp, so this Reconciler must use that same formula to agree with
    # itself. 1000 + 2*110 + (-3)*48 = 1076.0.
    snap1 = build_risk_snapshot(ACCOUNT, tagged, [], instruments, state, "r1", AS_OF, portfolio_account_version=1)
    assert snap1["equity_history"] == [1076.0, 1076.0]
    assert snap1["daily_start_equity"] == 1950.0
    assert snap1["weekly_start_equity"] == 1076.0
    assert snap1["portfolio_account_version"] == 1
    assert snap1["strategy_equity"]["QualityCompound"] == 220.0  # 2 * 110
    assert snap1["strategy_equity"]["unassigned"] == -144.0  # -3 * 48
    assert snap1["strategy_peak_equity"]["QualityCompound"] == 220.0

    # account["equity"] changing (e.g. Alpaca's own mark moving) must NOT
    # move equity_history when positions/instrument prices didn't.
    account2 = {**ACCOUNT, "equity": "2500.0"}
    snap2 = build_risk_snapshot(account2, tagged, [], instruments, state, "r2", AS_OF, portfolio_account_version=2)
    assert snap2["equity_history"] == [1076.0, 1076.0]
    # strategy market value unchanged (same prices/positions) so peak stays the same
    assert snap2["strategy_peak_equity"]["QualityCompound"] == 220.0


def test_build_instrument_uses_single_factor_market_beta_model():
    inst = build_instrument("AAPL", 110.0, AS_OF, "equity", "AAPL", 1_000_000.0, None, 1.3, [0.0] * 61)
    assert inst["factors"] == {"market": 1.3}
    assert inst["sector"] == "AAPL"
    assert len(inst["returns"]) == 61


def test_state_weekly_start_equity_resets_on_new_iso_week():
    state = State()
    state.observe_equity(100.0, datetime(2026, 12, 7, tzinfo=timezone.utc))  # a Monday
    assert state.weekly_start_equity == 100.0
    state.observe_equity(110.0, datetime(2026, 12, 9, tzinfo=timezone.utc))  # same week
    assert state.weekly_start_equity == 100.0
    state.observe_equity(90.0, datetime(2026, 12, 14, tzinfo=timezone.utc))  # next Monday
    assert state.weekly_start_equity == 90.0
