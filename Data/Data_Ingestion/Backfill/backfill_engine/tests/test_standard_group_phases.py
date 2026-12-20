import pytest

from backfill_engine.groups import standard
from backfill_engine.groups.standard import PHASE_NAMES, _parse_phases, run


def test_parse_phases_none_means_all():
    assert _parse_phases(None) is None
    assert _parse_phases("") is None


def test_parse_phases_accepts_numbers():
    assert _parse_phases("4,5") == {4, 5}


def test_parse_phases_accepts_names():
    assert _parse_phases("hourly-bars,intraday-bars") == {4, 5}


def test_parse_phases_accepts_mixed_numbers_and_names():
    assert _parse_phases("1,hourly-bars") == {1, 4}


def test_parse_phases_strips_whitespace():
    assert _parse_phases(" 4 , 5 ") == {4, 5}


def test_parse_phases_rejects_unknown_token():
    with pytest.raises(SystemExit):
        _parse_phases("not-a-real-phase")


def test_parse_phases_rejects_out_of_range_number():
    with pytest.raises(SystemExit):
        _parse_phases("99")


def test_every_phase_name_round_trips():
    for num in PHASE_NAMES:
        assert _parse_phases(str(num)) == {num}
        assert _parse_phases(PHASE_NAMES[num]) == {num}


class _FakeClient:
    async def close(self):
        pass


@pytest.fixture
def no_real_backend(monkeypatch):
    monkeypatch.setattr(standard, "build_market_db_client", lambda: _FakeClient())

    async def fake_symbols_for_group(client, group):
        return [{"symbol": "AAPL", "asset_class": "equity", "preferred_provider": "alpaca"}]
    monkeypatch.setattr(standard, "symbols_for_group", fake_symbols_for_group)

    ran_phases: list[str] = []
    phase_kwargs: list[dict] = []

    async def fake_run_phase(engine, title, symbols, dataset, **kwargs):
        ran_phases.append(title)
        phase_kwargs.append(kwargs)
        return []
    monkeypatch.setattr(standard, "run_phase", fake_run_phase)

    class _FakeEngine:
        async def close(self):
            pass
    monkeypatch.setattr(standard, "BackfillEngine", lambda settings: _FakeEngine())

    return ran_phases, phase_kwargs


@pytest.mark.asyncio
async def test_run_with_no_phases_argument_runs_all_five(no_real_backend):
    ran_phases, _ = no_real_backend
    await run()
    assert len(ran_phases) == 5


@pytest.mark.asyncio
async def test_run_passes_start_end_override_to_daily_bars_phase_only(no_real_backend):
    ran_phases, phase_kwargs = no_real_backend
    await run(phases={1, 4}, start="2026-12-01", end="2026-12-11")
    assert ran_phases == ["PHASE 1: Daily OHLCV Bars", "PHASE 4: Hourly Bars, 5yr ({} -> {})".format(standard.FIVE_YEARS_AGO, standard.TODAY)]
    phase1_kwargs, phase4_kwargs = phase_kwargs
    assert phase1_kwargs["start"] == "2026-12-01"
    assert phase1_kwargs["end"] == "2026-12-11"
    assert phase4_kwargs["start"] == standard.FIVE_YEARS_AGO
    assert phase4_kwargs["end"] == standard.TODAY


@pytest.mark.asyncio
async def test_run_with_explicit_phases_skips_the_rest(no_real_backend):
    ran_phases, _ = no_real_backend
    await run(phases={4, 5})
    assert len(ran_phases) == 2
    assert all("PHASE 4" in t or "PHASE 5" in t for t in ran_phases)


@pytest.mark.asyncio
async def test_run_with_no_phases_argument_does_not_run_trades_or_quotes(no_real_backend):
    ran_phases, _ = no_real_backend
    await run()
    assert not any("PHASE 6" in t or "PHASE 7" in t for t in ran_phases)


@pytest.mark.asyncio
async def test_trades_and_quotes_phases_run_only_when_explicitly_requested(no_real_backend):
    ran_phases, phase_kwargs = no_real_backend
    await run(phases={6, 7})
    assert len(ran_phases) == 2
    assert any("PHASE 6: Trades" in t for t in ran_phases)
    assert any("PHASE 7: Quotes" in t for t in ran_phases)
    for kwargs in phase_kwargs:
        assert kwargs["start"] == standard.THIRTY_DAYS_AGO
        assert kwargs["end"] == standard.TODAY


@pytest.mark.asyncio
async def test_trades_and_quotes_phases_honor_explicit_start_end(no_real_backend, capsys):
    # Found live 2026-12-18: --start/--end silently did nothing for phases
    # 6/7 (always used the 30-day default), which looked scoped but wasn't
    # -- this is the regression test for that fix.
    _, phase_kwargs = no_real_backend
    await run(phases={6, 7}, start="2026-11-10", end="2026-12-18")
    for kwargs in phase_kwargs:
        assert kwargs["start"] == "2026-11-10"
        assert kwargs["end"] == "2026-12-18"
    assert "WARNING" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_trades_and_quotes_phases_warn_when_start_end_omitted(no_real_backend, capsys):
    await run(phases={6, 7})
    out = capsys.readouterr().out
    assert out.count("WARNING") == 2
    assert "duplicate" in out
