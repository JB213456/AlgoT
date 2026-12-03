import pytest

from backfill_engine.registry import LSE_SPOT, LSE_YIELD, STANDARD, symbol_names_for_group, symbols_for_group


class _FakeClient:
    def __init__(self, rows):
        self._rows = rows

    async def read(self, dataset, **filters):
        assert dataset == "reference"
        return self._rows


@pytest.mark.asyncio
async def test_symbols_for_group_filters_by_group_and_active():
    client = _FakeClient([
        {"symbol": "AAPL", "backfill_group": STANDARD, "active": True},
        {"symbol": "MSFT", "backfill_group": STANDARD, "active": False},
        {"symbol": "VOD", "backfill_group": LSE_SPOT, "active": True},
    ])
    rows = await symbols_for_group(client, STANDARD)
    assert [r["symbol"] for r in rows] == ["AAPL"]


@pytest.mark.asyncio
async def test_symbols_for_group_defaults_missing_active_to_true():
    # REFERENCE rows written before `active` existed have no such column --
    # they must still be treated as active, not silently dropped.
    client = _FakeClient([{"symbol": "AAPL", "backfill_group": STANDARD}])
    rows = await symbols_for_group(client, STANDARD)
    assert [r["symbol"] for r in rows] == ["AAPL"]


@pytest.mark.asyncio
async def test_symbols_for_group_rejects_unknown_group():
    client = _FakeClient([])
    with pytest.raises(ValueError):
        await symbols_for_group(client, "not_a_real_group")


@pytest.mark.asyncio
async def test_symbol_names_for_group_returns_just_the_symbol_strings():
    client = _FakeClient([
        {"symbol": "AAPL", "backfill_group": LSE_YIELD, "active": True},
        {"symbol": "US10Y", "backfill_group": LSE_YIELD, "active": True},
    ])
    assert await symbol_names_for_group(client, LSE_YIELD) == ["AAPL", "US10Y"]
