import tempfile
from pathlib import Path

import pytest

from backfill_engine.config import Settings
from backfill_engine.engine import BackfillEngine
from backfill_engine.groups.standard import run_phase


@pytest.fixture
def engine():
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(db_path=str(Path(tmp) / "test.sqlite3"))
        eng = BackfillEngine(settings)
        eng.providers["alpaca"] = object()
        eng.providers["lse"] = object()
        try:
            yield eng
        finally:
            eng.conn.close()


@pytest.mark.asyncio
async def test_bars_phase_narrows_to_preferred_provider_when_configured(engine, monkeypatch):
    seen: list[list[str]] = []

    async def fake_run(symbol, providers, datasets, start, end, resolutions=None):
        seen.append(list(providers))
        return []

    monkeypatch.setattr(engine, "run", fake_run)
    await run_phase(engine, "t", ["AAPL", "VOD"], "bars",
                    preferred_providers={"AAPL": "alpaca"})
    assert seen == [["alpaca"], ["alpaca", "lse"]]


@pytest.mark.asyncio
async def test_preference_is_ignored_for_non_bars_datasets(engine, monkeypatch):
    seen: list[list[str]] = []

    async def fake_run(symbol, providers, datasets, start, end, resolutions=None):
        seen.append(list(providers))
        return []

    monkeypatch.setattr(engine, "run", fake_run)
    await run_phase(engine, "t", ["AAPL"], "fundamentals",
                    preferred_providers={"AAPL": "alpaca"})
    assert seen == [["alpaca", "lse"]]


@pytest.mark.asyncio
async def test_preference_ignored_when_preferred_provider_not_configured(engine, monkeypatch):
    del engine.providers["alpaca"]
    seen: list[list[str]] = []

    async def fake_run(symbol, providers, datasets, start, end, resolutions=None):
        seen.append(list(providers))
        return []

    monkeypatch.setattr(engine, "run", fake_run)
    await run_phase(engine, "t", ["AAPL"], "bars", preferred_providers={"AAPL": "alpaca"})
    assert seen == [["alpaca", "lse"]]
