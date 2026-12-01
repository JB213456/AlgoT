import pytest

from backfill_engine.groups import full


@pytest.mark.asyncio
async def test_sec_edgar_group_skipped_in_full_run_when_disabled(monkeypatch):
    monkeypatch.delenv("SEC_EDGAR_ENABLED", raising=False)
    ran: list[str] = []

    async def fake_run():
        return {"group": "x", "symbols": 0, "failures": []}

    for name, module in full.GROUP_MODULES.items():
        async def _tracked(name=name):
            ran.append(name)
            return await fake_run()
        monkeypatch.setattr(module, "run", _tracked)

    await full.run(None)
    assert "sec_edgar" not in ran
    assert set(ran) == {"standard", "lse_spot", "lse_yield"}


@pytest.mark.asyncio
async def test_sec_edgar_group_runs_in_full_run_when_enabled(monkeypatch):
    monkeypatch.setenv("SEC_EDGAR_ENABLED", "true")
    ran: list[str] = []

    async def fake_run():
        return {"group": "x", "symbols": 0, "failures": []}

    for name, module in full.GROUP_MODULES.items():
        async def _tracked(name=name):
            ran.append(name)
            return await fake_run()
        monkeypatch.setattr(module, "run", _tracked)

    await full.run(None)
    assert "sec_edgar" in ran


@pytest.mark.asyncio
async def test_explicit_group_selection_ignores_sec_edgar_enabled_flag(monkeypatch):
    monkeypatch.delenv("SEC_EDGAR_ENABLED", raising=False)
    ran: list[str] = []

    async def fake_run():
        ran.append("sec_edgar")
        return {"group": "sec_edgar", "symbols": 0, "failures": []}

    monkeypatch.setattr(full.sec_edgar, "run", fake_run)
    await full.run("sec_edgar")
    assert ran == ["sec_edgar"]
