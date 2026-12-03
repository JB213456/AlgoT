from datetime import date, datetime, timezone

import pandas as pd

from market_data_db.timestamps import now_utc, parse_utc_series, partition_date, to_utc, utc_series


def test_to_utc_localizes_naive_as_utc():
    result = to_utc(datetime(2024, 1, 1, 12, 0, 0))
    assert result == pd.Timestamp("2024-01-01T12:00:00Z")
    assert str(result.tzinfo) == "UTC"


def test_to_utc_converts_aware_timestamp():
    eastern = pd.Timestamp("2024-01-01T12:00:00-05:00")
    assert to_utc(eastern) == pd.Timestamp("2024-01-01T17:00:00Z")


def test_parse_utc_series_handles_mixed_precision_iso_strings():
    # The whole point of ISO8601 parsing: a batch mixing whole-second and
    # sub-second timestamps must not fail just because the first element's
    # precision differs from a later one's.
    series = parse_utc_series(["2024-01-01T00:00:00Z", "2024-01-01T00:00:00.123456Z"])
    assert series.iloc[0] == pd.Timestamp("2024-01-01T00:00:00Z")
    assert series.iloc[1] == pd.Timestamp("2024-01-01T00:00:00.123456Z")


def test_parse_utc_series_handles_numeric_epoch_values():
    series = parse_utc_series(pd.Series([1704067200000000000], dtype="int64"))
    assert series.iloc[0] == pd.Timestamp("2024-01-01T00:00:00Z")


def test_parse_utc_series_handles_already_parsed_datetimes():
    series = parse_utc_series(pd.to_datetime(["2024-01-01"]))
    assert series.iloc[0] == pd.Timestamp("2024-01-01T00:00:00Z")


def test_parse_utc_series_empty_input():
    series = parse_utc_series([])
    assert series.empty


def test_utc_series_is_an_alias_for_parse_utc_series():
    assert utc_series(["2024-01-01T00:00:00Z"]).iloc[0] == parse_utc_series(["2024-01-01T00:00:00Z"]).iloc[0]


def test_partition_date_returns_date_in_utc():
    # 23:30 US/Eastern on 2023-12-31 is already 2024-01-01 in UTC -- this is
    # the exact boundary case a naive "just take .date()" would get wrong.
    eastern_late_night = pd.Timestamp("2023-12-31T23:30:00-05:00")
    assert partition_date(eastern_late_night) == date(2024, 1, 1)


def test_now_utc_is_tz_aware_utc():
    result = now_utc()
    assert result.tzinfo is not None
    assert result.utcoffset().total_seconds() == 0
    assert result.tzinfo == timezone.utc
