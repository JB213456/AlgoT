import tempfile
from pathlib import Path

import pytest

from backfill_engine import db
from backfill_engine.groups.lse_spot import LSE_CODES, backfill_one
from backfill_engine.models import Bar
from backfill_engine.providers.base import DatasetUnavailable


def _bar(ts, close=1.0):
    return Bar(provider="lse", feed="indices", symbol="VIX", resolution="1d", timestamp=ts,
              open=close, high=close, low=close, close=close, volume=100)


@pytest.fixture
def coverage_conn():
    with tempfile.TemporaryDirectory() as tmp:
        conn = db.connect(str(Path(tmp) / "coverage.sqlite3"))
        yield conn
        conn.close()


class _FakeClient:
    def __init__(self):
        self.capacity_checks = 0
        self.writes: list[tuple] = []

    async def assert_backfill_capacity(self):
        self.capacity_checks += 1

    async def _write(self, dataset, records, provider_key):
        self.writes.append((dataset, records, provider_key))


class _FakeProvider:
    def __init__(self, pages):
        self._pages = pages

    def fetch_bars(self, symbol, resolution, start, stop, feed=None):
        pages = self._pages

        async def _gen():
            for page in pages:
                yield page
        return _gen()


@pytest.mark.asyncio
async def test_backfill_one_writes_valid_bars_and_updates_coverage(coverage_conn):
    # Within one 90-day chunk of START (2016-11-30), so the fake provider's
    # fixed page is only fetched once, not once per chunk across 7+ years.
    provider = _FakeProvider([[_bar("2024-01-01T00:00:00Z"), _bar("2024-01-02T00:00:00Z")]])
    client = _FakeClient()
    total = await backfill_one(provider, client, coverage_conn, "VIX", "index", "2017-01-15")
    assert total == 2
    assert client.capacity_checks >= 1
    assert len(client.writes) == 1
    dataset, records, provider_key = client.writes[0]
    assert dataset == "bars"
    assert provider_key == f"lse_{LSE_CODES['VIX'][1]}"
    assert len(records) == 2
    cov = db.get_coverage(coverage_conn, "lse", "lse", "bars", "VIX", "1d")
    assert cov is not None


@pytest.mark.asyncio
async def test_backfill_one_skips_chunks_that_raise_dataset_unavailable(coverage_conn):
    class _PartiallyUnavailableProvider(_FakeProvider):
        def __init__(self):
            super().__init__([])
            self.calls = 0

        def fetch_bars(self, symbol, resolution, start, stop, feed=None):
            self.calls += 1

            async def _gen():
                if self.calls == 1:
                    raise DatasetUnavailable("no data for this chunk")
                yield [_bar("2024-01-01T00:00:00Z")]
            return _gen()

    provider = _PartiallyUnavailableProvider()
    client = _FakeClient()
    # VIX's real coverage starts 2016-11-30, so this exercises more than one
    # 90-day chunk -- the first chunk's DatasetUnavailable must not abort
    # the whole symbol.
    total = await backfill_one(provider, client, coverage_conn, "VIX", "index", "2017-06-01")
    assert total >= 1
    assert provider.calls > 1


@pytest.mark.asyncio
async def test_backfill_one_does_not_update_coverage_when_nothing_was_written(coverage_conn):
    provider = _FakeProvider([])
    client = _FakeClient()
    total = await backfill_one(provider, client, coverage_conn, "VIX", "index", "2016-12-01")
    assert total == 0
    assert db.get_coverage(coverage_conn, "lse", "lse", "bars", "VIX", "1d") is None
