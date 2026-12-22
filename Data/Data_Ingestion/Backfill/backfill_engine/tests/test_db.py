import tempfile
from pathlib import Path

import pytest

from backfill_engine import db


@pytest.fixture
def conn():
    with tempfile.TemporaryDirectory() as tmp:
        c = db.connect(str(Path(tmp) / "test.sqlite3"))
        yield c
        c.close()


def test_coverage_round_trip(conn):
    assert db.get_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day") is None
    db.update_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day", "2024-01-01", "2024-01-31", 20, "now")
    cov = db.get_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day")
    assert cov == ("2024-01-01", "2024-01-31")
    # Extending coverage widens the window rather than overwriting it.
    db.update_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day", "2024-02-01", "2024-02-28", 15, "later")
    cov = db.get_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day")
    assert cov == ("2024-01-01", "2024-02-28")


def test_coverage_report(conn):
    db.update_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day", "2024-01-01", "2024-01-31", 20, "now")
    rows = db.coverage_report(conn, "AAPL")
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["rows_fetched"] == 20


def test_covered_ranges_round_trip_and_merge(conn):
    assert db.get_covered_ranges(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day") == []
    db.record_covered_range(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day",
                             "2024-01-01", "2024-01-10", 10, "now")
    db.record_covered_range(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day",
                             "2024-01-10", "2024-01-20", 10, "later")
    ranges = db.get_covered_ranges(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day")
    # Touching ranges are coalesced into one, not kept as two adjacent rows.
    assert ranges == [("2024-01-01", "2024-01-20")]
    # The summary table stays in sync for the CLI coverage report.
    assert db.get_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day") == ("2024-01-01", "2024-01-20")


def test_covered_ranges_keeps_a_hole_when_not_contiguous(conn):
    db.record_covered_range(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day",
                             "2024-01-01", "2024-01-05", 5, "now")
    db.record_covered_range(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day",
                             "2024-01-20", "2024-01-25", 5, "now")
    ranges = db.get_covered_ranges(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day")
    assert len(ranges) == 2
    # The envelope summary still spans both, but the detailed ranges preserve
    # the gap in between -- that's what gap detection now reads.
    assert db.get_coverage(conn, "alpaca", "alpaca", "bars", "AAPL", "1Day") == ("2024-01-01", "2024-01-25")


def test_connect_does_not_create_raw_observation_tables(conn):
    """Regression guard for req 10: this checkpoint store must never grow a
    second full copy of observation data alongside the shared market_data_db.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert tables.isdisjoint({"bars", "trades", "quotes", "option_chain", "option_bars",
                              "fundamentals", "corporate_actions"})
    assert {"coverage", "coverage_ranges"}.issubset(tables)
