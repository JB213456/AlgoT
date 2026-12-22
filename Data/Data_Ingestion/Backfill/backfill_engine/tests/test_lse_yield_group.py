import pytest

from backfill_engine.groups.lse_yield import LSE_CODES, backfill_one, macro_records


def test_macro_records_maps_day_and_close_into_series_rows():
    rows = [{"day": "2024-01-01", "close": "4.25"}, {"day": "2024-01-02", "close": "4.30"}]
    records = macro_records("US10Y", rows)
    assert records == [
        {"series_id": "US10Y", "timestamp": "2024-01-01T00:00:00Z", "value": 4.25, "unit": "percent"},
        {"series_id": "US10Y", "timestamp": "2024-01-02T00:00:00Z", "value": 4.30, "unit": "percent"},
    ]


def test_macro_records_skips_rows_missing_day_or_close():
    rows = [
        {"day": "2024-01-01", "close": None},
        {"day": None, "close": "4.25"},
        {"day": "2024-01-03", "close": "4.5"},
    ]
    records = macro_records("US10Y", rows)
    assert len(records) == 1
    assert records[0]["timestamp"] == "2024-01-03T00:00:00Z"


def test_macro_records_empty_input():
    assert macro_records("US10Y", []) == []


class _FakeProvider:
    def __init__(self, rows):
        self._rows = rows
        self.calls: list[dict] = []

    async def _get_json(self, path, params):
        self.calls.append(params)
        return {"rows": self._rows}


class _FakeClient:
    def __init__(self):
        self.capacity_checks = 0
        self.writes: list[tuple] = []

    async def assert_backfill_capacity(self):
        self.capacity_checks += 1

    async def _write(self, dataset, records, provider_key):
        self.writes.append((dataset, records, provider_key))


@pytest.mark.asyncio
async def test_backfill_one_uses_the_right_provider_code_and_writes_macro_dataset():
    provider = _FakeProvider([{"day": "2024-01-01", "close": "4.25"}])
    client = _FakeClient()
    count = await backfill_one(provider, client, "US10Y", "2024-02-01")
    assert count == 1
    assert provider.calls[0]["code"] == LSE_CODES["US10Y"]
    assert provider.calls[0]["kind"] == "yield"
    assert client.capacity_checks == 1
    dataset, records, provider_key = client.writes[0]
    assert dataset == "macro"
    assert provider_key == "lse_bond_yields"
    assert len(records) == 1


@pytest.mark.asyncio
async def test_backfill_one_batches_writes_in_groups_of_500():
    rows = [{"day": "2024-01-01", "close": "4.0"}] * 1200
    provider = _FakeProvider(rows)
    client = _FakeClient()
    count = await backfill_one(provider, client, "US02Y", "2024-02-01")
    assert count == 1200
    assert len(client.writes) == 3  # 500 + 500 + 200
    assert sum(len(w[1]) for w in client.writes) == 1200


@pytest.mark.asyncio
async def test_backfill_one_returns_zero_for_no_data():
    provider = _FakeProvider([])
    client = _FakeClient()
    count = await backfill_one(provider, client, "US30Y", "2024-02-01")
    assert count == 0
    assert client.writes == []
