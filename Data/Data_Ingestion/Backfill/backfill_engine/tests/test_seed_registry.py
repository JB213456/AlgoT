import pytest

from backfill_engine.groups.seed_registry import _row, run
from backfill_engine.registry import LSE_SPOT, LSE_YIELD, STANDARD


def test_row_shape_has_every_reference_field():
    row = _row("AAPL", "equity", STANDARD, preferred_provider="alpaca")
    assert row["symbol"] == "AAPL"
    assert row["asset_class"] == "equity"
    assert row["backfill_group"] == STANDARD
    assert row["preferred_provider"] == "alpaca"
    assert row["active"] is True
    assert row["coverage_start"] is None
    assert row["timestamp"]


def test_row_preferred_provider_defaults_to_none():
    row = _row("VOD", "forex", LSE_SPOT)
    assert row["preferred_provider"] is None


class _FakeClient:
    def __init__(self):
        self.written: list[dict] = []
        self.closed = False

    async def _write(self, dataset, records, provider, source):
        assert dataset == "reference"
        assert provider == "algot"
        assert source == "reference"
        self.written = records
        return len(records)

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_run_seeds_standard_symbols_with_alpaca_preference_and_lse_groups_without(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr("backfill_engine.groups.seed_registry.build_market_db_client", lambda: client)

    written = await run()

    assert written == len(client.written)
    assert client.closed is True

    by_symbol = {row["symbol"]: row for row in client.written}
    assert by_symbol["AAPL"]["backfill_group"] == STANDARD
    assert by_symbol["AAPL"]["preferred_provider"] == "alpaca"
    assert by_symbol["VIX"]["backfill_group"] == LSE_SPOT
    assert by_symbol["VIX"]["preferred_provider"] is None
    assert by_symbol["US10Y"]["backfill_group"] == LSE_YIELD
    assert by_symbol["US10Y"]["asset_class"] == "yield"
    assert by_symbol["AAPL"]["sector"] == "Technology"
    assert by_symbol["VIX"]["sector"] is None


@pytest.mark.asyncio
async def test_run_raises_when_market_db_client_is_not_configured(monkeypatch):
    monkeypatch.setattr("backfill_engine.groups.seed_registry.build_market_db_client", lambda: None)
    with pytest.raises(RuntimeError):
        await run()
