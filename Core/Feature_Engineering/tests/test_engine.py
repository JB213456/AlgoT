from datetime import datetime, timezone
import math
import pandas as pd

from feature_engineering.cache import FeatureCache
from feature_engineering.engine import FeatureEngine, FeatureRequest


AS_OF = datetime(2026, 1, 17, tzinfo=timezone.utc)
SNAP = datetime(2026, 1, 20, tzinfo=timezone.utc)


def test_trailing_beta_returns_and_cache(reader, tmp_path):
    cache = FeatureCache(str(tmp_path / "cache.db"))
    engine = FeatureEngine(reader, cache)
    req = FeatureRequest(("ABC",), AS_OF, SNAP,
                         ("return_1d", "log_return_1d", "beta_126", "residual_return",
                          "realized_vol_20", "relative_volume_20", "cross_sectional_rank"))
    result = engine.compute(req)
    values = result["rows"][0]["values"]
    bars = reader.tables["bars"]
    abc = bars[(bars.symbol == "ABC") & (bars.timestamp < AS_OF)].sort_values("timestamp")
    assert math.isclose(values["return_1d"], abc.close.iloc[-1] / abc.close.iloc[-2] - 1)
    assert math.isclose(values["log_return_1d"], math.log(abc.close.iloc[-1] / abc.close.iloc[-2]))
    assert values["beta_126"] is not None and values["residual_return"] is not None
    assert values["relative_volume_20"] == 1.0
    assert values["cross_sectional_rank"] == 1.0
    assert engine.compute(req) == result
    assert len(reader.calls) == 3
    cache.close()


def test_future_and_late_ingestion_excluded(reader):
    bars = reader.tables["bars"]
    future = bars[(bars.symbol == "ABC") & (bars.timestamp == pd.Timestamp("2026-01-16", tz="UTC"))].copy()
    future["close"] = 999999.0
    future["ingested_at"] = pd.Timestamp("2026-02-01", tz="UTC")
    reader.tables["bars"] = pd.concat([bars, future], ignore_index=True)
    req = FeatureRequest(("ABC",), AS_OF, SNAP, ("return_1d",))
    got = FeatureEngine(reader).compute(req)["rows"][0]["values"]["return_1d"]
    original = bars[(bars.symbol == "ABC") & (bars.timestamp < AS_OF)]
    assert math.isclose(got, original.close.iloc[-1] / original.close.iloc[-2] - 1)
    assert all(call[2] == AS_OF for call in reader.calls)


def test_no_reference_fails_closed(reader):
    reader.tables["reference"] = reader.tables["reference"].iloc[0:0]
    row = FeatureEngine(reader).compute(FeatureRequest(("ABC",), AS_OF, SNAP, ("return_1d",)))["rows"][0]
    assert row["values"]["return_1d"] is None
    assert "reference" in row["missing"]["return_1d"]


def test_unavailable_optional_feature_remains_null(reader):
    row = FeatureEngine(reader).compute(FeatureRequest(("ABC",), AS_OF, SNAP,
        ("option_iv_atm", "bid_ask_spread_bps", "gross_profit_to_assets", "sector_relative_return")))["rows"][0]
    assert all(value is None for value in row["values"].values())
    assert len(row["missing"]) == 4


def test_observed_quote_cost_and_filed_statement_alignment(reader):
    stamp = pd.Timestamp("2026-01-15", tz="UTC")
    ingest = pd.Timestamp("2026-01-18", tz="UTC")
    reader.tables["quotes"] = pd.DataFrame([{"symbol": "ABC", "timestamp": stamp,
        "bid_price": 99.0, "ask_price": 101.0, "ingested_at": ingest}])
    items = [
        (2025, "Q4", "Assets", 100.0), (2025, "Q4", "GrossProfit", 25.0),
        (2025, "Q3", "Assets", 500.0), (2025, "Q3", "GrossProfit", 100.0),
    ]
    reader.tables["financial_statements"] = pd.DataFrame([{
        "symbol": "ABC", "timestamp": stamp, "filed_date": "2026-01-15",
        "fiscal_year": year, "fiscal_period": period, "line_item": item,
        "value": value, "ingested_at": ingest} for year, period, item, value in items])
    values = FeatureEngine(reader).compute(FeatureRequest(("ABC",), AS_OF, SNAP,
        ("bid_ask_spread_bps", "estimated_cost_bps", "gross_profit_to_assets")))["rows"][0]["values"]
    assert values["bid_ask_spread_bps"] == 200.0
    assert values["estimated_cost_bps"] == 100.0
    assert values["gross_profit_to_assets"] == 0.25


def test_split_guard_invalidates_raw_price_features(reader):
    reader.tables["corporate_actions"] = pd.DataFrame([{
        "symbol": "ABC", "timestamp": pd.Timestamp("2026-01-14", tz="UTC"),
        "action_type": "split", "ratio": 2.0, "ingested_at": pd.Timestamp("2026-01-18", tz="UTC")}])
    row = FeatureEngine(reader).compute(FeatureRequest(("ABC",), AS_OF, SNAP,
        ("return_1d", "beta_126", "volume", "split_ratio")))["rows"][0]
    assert row["values"]["return_1d"] is None
    assert row["values"]["beta_126"] is None
    assert row["missing"]["return_1d"] == "unadjusted split-contaminated lookback"
    assert row["values"]["volume"] == 1000000.0
    assert row["values"]["split_ratio"] == 2.0


def test_history_reuses_one_bars_read(reader):
    dates = [datetime(2026, 1, d, tzinfo=timezone.utc) for d in (15, 16, 17)]
    req = FeatureRequest(("ABC",), dates[-1], SNAP, ("return_1d",))
    snapshots = FeatureEngine(reader).history(req, dates)
    assert len(snapshots) == 3
    assert snapshots[0]["rows"][0]["values"]["return_1d"] != snapshots[1]["rows"][0]["values"]["return_1d"]
    assert snapshots[1]["rows"][0]["values"]["return_1d"] == snapshots[2]["rows"][0]["values"]["return_1d"]
    assert sum(call[0] == "bars" for call in reader.calls) == 1


def test_earnings_event_features_use_prior_history_and_completed_bars(reader):
    days = ["2025-04-15", "2025-07-15", "2025-10-15", "2026-01-15"]
    surprises = [0.1, 0.2, -0.1, 0.5]
    reader.tables["earnings"] = pd.DataFrame([{
        "symbol": "ABC", "timestamp": pd.Timestamp(day, tz="UTC"),
        "eps_actual": 1.0 + surprise, "eps_estimate": 1.0,
        "revenue_actual": 10.0 + surprise, "revenue_estimate": 10.0,
        "ingested_at": pd.Timestamp("2026-01-18", tz="UTC")}
        for day, surprise in zip(days, surprises)])
    row = FeatureEngine(reader).compute(FeatureRequest(("ABC",), AS_OF, SNAP,
        ("earnings_surprise_z", "earnings_surprise_acceleration", "revenue_surprise_z",
         "earnings_car_3d", "days_since_earnings")))["rows"][0]
    assert math.isclose(row["values"]["earnings_surprise_acceleration"], 0.5 - (0.1 + 0.2 - 0.1) / 3)
    assert row["values"]["earnings_surprise_z"] is not None
    assert row["values"]["revenue_surprise_z"] is not None
    assert row["values"]["earnings_car_3d"] is not None


def test_observed_iv_surface_uses_matching_provider_and_snapshot(reader):
    stamp = pd.Timestamp("2026-01-15", tz="UTC")
    before = pd.Timestamp("2026-01-18", tz="UTC")
    late = pd.Timestamp("2026-01-21", tz="UTC")
    reader.tables["options_greeks"] = pd.DataFrame([
        {"symbol": "ABC", "underlying_symbol": "ABC", "option_symbol": "ABC_C100",
         "timestamp": stamp, "provider": "lse", "implied_volatility": 0.25,
         "ingested_at": before},
        {"symbol": "ABC", "underlying_symbol": "ABC", "option_symbol": "ABC_C110",
         "timestamp": stamp, "provider": "lse", "implied_volatility": 0.3,
         "ingested_at": late},
    ])
    reader.tables["options_quotes"] = pd.DataFrame([
        {"symbol": "ABC", "underlying_symbol": "ABC", "option_symbol": "ABC_C100",
         "timestamp": stamp, "provider": "lse", "strike": 100.0,
         "expiration": "2026-02-20", "option_type": "call", "bid_price": 2.0,
         "ask_price": 2.2, "ingested_at": before},
        {"symbol": "ABC", "underlying_symbol": "ABC", "option_symbol": "ABC_C100",
         "timestamp": stamp, "provider": "other", "strike": 999.0,
         "expiration": "2026-02-20", "option_type": "call", "bid_price": 9.0,
         "ask_price": 9.2, "ingested_at": before},
    ])
    result = FeatureEngine(reader).observed_iv_surface("ABC", AS_OF, SNAP)
    assert len(result["points"]) == 1
    assert result["points"][0]["provider"] == "lse"
    assert result["points"][0]["strike"] == 100.0
    assert result["points"][0]["implied_volatility"] == 0.25
    assert all(call[3] == SNAP for call in reader.calls)
