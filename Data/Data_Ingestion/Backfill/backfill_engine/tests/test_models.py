import dataclasses

import pytest

from backfill_engine.models import (
    Bar,
    CorporateAction,
    Dataset,
    FundamentalRecord,
    OptionBar,
    OptionContract,
    Quote,
    Trade,
)


def test_dataset_enum_values_match_market_data_db_dataset_names():
    # These string values are the wire-format dataset names market_db_client
    # and the server both key off of -- a drift here breaks every write.
    assert Dataset.BARS == "bars"
    assert Dataset.TRADES == "trades"
    assert Dataset.QUOTES == "quotes"
    assert Dataset.OPTION_CHAIN == "option_chain"
    assert Dataset.OPTION_BARS == "option_bars"
    assert Dataset.FUNDAMENTALS == "fundamentals"
    assert Dataset.CORPORATE_ACTIONS == "corporate_actions"


@pytest.mark.parametrize("cls,kwargs", [
    (Bar, dict(provider="alpaca", feed="iex", symbol="AAPL", resolution="1Day",
               timestamp="2024-01-01T00:00:00Z", open=1, high=2, low=0.5, close=1.5, volume=100)),
    (Trade, dict(provider="alpaca", feed="iex", symbol="AAPL", timestamp="2024-01-01T00:00:00Z",
                 price=1.0, size=1.0)),
    (Quote, dict(provider="alpaca", feed="iex", symbol="AAPL", timestamp="2024-01-01T00:00:00Z",
                 bid_price=1.0, bid_size=1.0, ask_price=1.1, ask_size=1.0)),
    (OptionContract, dict(provider="lse", feed="indicative", underlying="AAPL",
                          contract_symbol="AAPL240101C00100000", expiry="2024-01-01",
                          strike=100.0, option_type="call", as_of="2024-01-01T00:00:00Z")),
    (OptionBar, dict(provider="lse", feed="indicative", contract_symbol="AAPL240101C00100000",
                     resolution="1Day", timestamp="2024-01-01T00:00:00Z",
                     open=1, high=2, low=0.5, close=1.5, volume=10)),
    (FundamentalRecord, dict(provider="sec_edgar", feed="xbrl/companyfacts", symbol="AAPL",
                             as_of="2024-01-01T00:00:00Z", statement_type="balance_sheet",
                             period="2024-FY", fields_json="{}")),
    (CorporateAction, dict(provider="alpaca", feed="iex", symbol="AAPL", action_type="dividend",
                           ex_date="2024-01-01")),
])
def test_every_model_is_frozen_and_constructs_from_required_fields(cls, kwargs):
    instance = cls(**kwargs)
    with pytest.raises(dataclasses.FrozenInstanceError):
        instance.provider = "someone-else"  # type: ignore[misc]


def test_bar_optional_fields_default_sensibly():
    bar = Bar(provider="alpaca", feed="iex", symbol="AAPL", resolution="1Day",
              timestamp="2024-01-01T00:00:00Z", open=1, high=2, low=0.5, close=1.5, volume=100)
    assert bar.trade_count is None
    assert bar.vwap is None
    assert bar.adjustment == "raw"


def test_fundamental_record_period_end_defaults_to_none():
    rec = FundamentalRecord(provider="alpaca", feed="estimates", symbol="AAPL", as_of="2024-01-01T00:00:00Z",
                            statement_type="earnings", period="2024-Q1", fields_json="{}")
    assert rec.period_end is None


def test_trade_conditions_defaults_to_empty_string_not_none():
    trade = Trade(provider="alpaca", feed="iex", symbol="AAPL", timestamp="2024-01-01T00:00:00Z",
                  price=1.0, size=1.0)
    assert trade.conditions == ""
