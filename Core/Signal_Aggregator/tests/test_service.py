from datetime import datetime, timezone, timedelta
from tempfile import TemporaryDirectory
import pytest
from signal_aggregator.api import create_app
from signal_aggregator.config import Settings
from signal_aggregator.contracts import SignalV1, LegacySignal
from signal_aggregator.engine import Engine
from signal_aggregator.store import Store

NOW = datetime.now(timezone.utc)

def signal(i, strategy='CatalystDrift', action='buy', emitted=None, expiry=None):
    emitted = emitted or NOW - timedelta(minutes=2)
    return SignalV1(signal_id=str(i), strategy=strategy, symbol='AAPL', action=action,
                    emitted_at=emitted, expires_at=expiry or emitted+timedelta(days=1),
                    horizon_days=1, confidence=.9, expected_return=.02, risk=.2,
                    estimated_cost=.001, liquidity_usd=10_000_000,
                    provenance={'test': True})

def test_contract_and_legacy():
    with pytest.raises(ValueError):
        SignalV1.model_validate({**signal(1).model_dump(), 'symbol':'bad symbol'})
    legacy = LegacySignal(as_of='2026-11-30', symbol='AAPL', strategy='CatalystDrift',
        action='buy', emitted_at=NOW, expected_return=.02, confidence=.8, risk=.2,
        estimated_cost=.001, horizon_days=2)
    assert legacy.to_v1().signal_id == legacy.to_v1().signal_id

def test_api_restart_idempotency_and_conflict():
    import asyncio
    import httpx
    async def run():
        with TemporaryDirectory() as directory:
            settings = Settings(api_key='key', db_path=f'{directory}/state.db')
            payload = signal(1).model_dump(mode='json')
            h={'X-API-Key':'key'}
            app=create_app(settings)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                assert (await client.get('/v1/opportunities')).status_code == 401
                assert (await client.post('/v1/signals', json=payload, headers=h)).json()['status']=='created'
                assert (await client.post('/v1/signals', json=payload, headers=h)).json()['status']=='duplicate'
                assert (await client.get('/v1/opportunities', headers=h)).json()['opportunities']==[]
                assert (await client.get('/health/ready')).status_code==200
            app.state.store.close()
            app=create_app(settings)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                assert (await client.post('/v1/signals', json=payload, headers=h)).json()['status']=='duplicate'
                assert (await client.post('/v1/signals', json={**payload,'symbol':'MSFT'},headers=h)).status_code==409
                assert (await client.put('/v1/strategies/CatalystDrift/availability',json={'available':False},headers=h)).status_code==200
                assert (await client.post('/v1/signals',json=signal(2).model_dump(mode='json'),headers=h)).status_code==409
            app.state.store.close()
    asyncio.run(run())

def test_signal_arrival_marked_only_for_new_signals():
    import asyncio
    import httpx
    async def run():
        with TemporaryDirectory() as directory:
            settings = Settings(api_key='key', db_path=f'{directory}/state.db')
            payload = signal(1).model_dump(mode='json')
            h = {'X-API-Key': 'key'}
            app = create_app(settings)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                assert app.state.store.signal_arrived_at() is None
                assert (await client.post('/v1/signals', json=payload, headers=h)).json()['status'] == 'created'
                arrived = app.state.store.signal_arrived_at()
                assert arrived is not None
                # A duplicate of the same signal must not bump the arrival marker.
                assert (await client.post('/v1/signals', json=payload, headers=h)).json()['status'] == 'duplicate'
                assert app.state.store.signal_arrived_at() == arrived
            app.state.store.close()
    asyncio.run(run())

def test_bootstrap_mode_trades_on_self_reported_edge_with_no_history():
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')
        settings = Settings(db_path=f'{directory}/state.db', min_samples=30, min_confidence=.5,
                            trading_mode='paper', bootstrap_mode=True)
        store.add(signal('bootstrapped'))
        engine = Engine(store, settings)
        result = engine.evaluate(NOW)
        assert len(result['opportunities']) == 1
        assert result['opportunities'][0]['bootstrap'] is True
        assert result['opportunities'][0]['contributions'][0]['sample_count'] == 0
        store.close()

def test_bootstrap_mode_still_enforces_confidence_and_edge_floors():
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')
        settings = Settings(db_path=f'{directory}/state.db', min_samples=30, min_confidence=.95,
                            trading_mode='paper', bootstrap_mode=True)
        store.add(signal('under-confident'))  # confidence=.9 < min_confidence=.95
        engine = Engine(store, settings)
        exclusions = engine.evaluate(NOW)['excluded']
        assert any(e['signal_id'] == 'under-confident' and 'below_calibrated_confidence_threshold' in e['reasons']
                   for e in exclusions)
        store.close()

def test_bootstrap_mode_off_by_default_keeps_strict_gate():
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')
        settings = Settings(db_path=f'{directory}/state.db', min_samples=30, min_confidence=.5)
        store.add(signal('no-history'))
        engine = Engine(store, settings)
        exclusions = engine.evaluate(NOW)['excluded']
        assert any(e['signal_id'] == 'no-history' and 'insufficient_out_of_sample_history' in e['reasons']
                   for e in exclusions)
        store.close()

def test_from_env_refuses_non_paper_trading_mode(monkeypatch):
    monkeypatch.setenv('AGGREGATOR_TRADING_MODE', 'live')
    with pytest.raises(ValueError):
        Settings.from_env()

def test_empirical_rank_and_conflicts():
    with TemporaryDirectory() as directory:
        store=Store(f'{directory}/state.db')
        settings=Settings(db_path=f'{directory}/state.db', min_samples=30, min_confidence=.5)
        # Thirty matured, truly positive outcomes; backtests are ignored.
        past=NOW-timedelta(days=100)
        for i in range(30):
            s=signal(i, emitted=past+timedelta(days=i), expiry=past+timedelta(days=i+1))
            store.add(s)
            from signal_aggregator.contracts import OutcomeV1
            store.add_outcome(OutcomeV1(signal_id=s.signal_id, observed_at=s.expires_at,
                                        realized_return=.02+i*.00001, sample='out_of_sample'))
        store.add(signal('current'))
        engine=Engine(store,settings)
        result=engine.evaluate(NOW)
        assert len(result['opportunities'])==1
        assert result['opportunities'][0]['score']>0
        store.add(signal('opposite',action='sell'))
        assert engine.evaluate(NOW)['opportunities']==[]
        from signal_aggregator.contracts import MarketContextV1
        store.set_market_context(MarketContextV1(symbol='AAPL', observed_at=NOW-timedelta(days=6),
                                                  liquidity_usd=10_000_000))
        store.add(SignalV1.model_validate({**signal('no-liquidity').model_dump(), 'liquidity_usd': None}))
        exclusions = engine.evaluate(NOW)['excluded']
        assert any(e['signal_id']=='no-liquidity' and 'unknown_or_low_liquidity' in e['reasons']
                   for e in exclusions)
        store.close()

def test_expiry_outcome_and_market_context():
    from signal_aggregator.contracts import MarketContextV1, OutcomeV1
    with TemporaryDirectory() as directory:
        store=Store(f'{directory}/state.db')
        old=NOW-timedelta(days=5)
        s=signal('old', emitted=old, expiry=old+timedelta(days=1))
        store.add(s)
        assert store.active(NOW)==[]
        assert store.db.execute("SELECT status FROM signals WHERE signal_id='old'").fetchone()['status']=='expired'
        with pytest.raises(ValueError):
            store.add_outcome(OutcomeV1(signal_id='old', observed_at=old, realized_return=.02))
        observed=OutcomeV1(signal_id='old', observed_at=old+timedelta(days=2), realized_return=.02)
        assert store.add_outcome(observed)
        assert not store.add_outcome(observed)
        store.set_market_context(MarketContextV1(symbol='AAPL', observed_at=NOW,
                                                  liquidity_usd=2_000_000, market_regime='calm'))
        assert store.market_context('AAPL', NOW)['market_regime']=='calm'
        store.close()


def test_stale_rejected_and_legacy_endpoint():
    import asyncio
    import httpx
    async def run():
        with TemporaryDirectory() as directory:
            app=create_app(Settings(api_key='key', db_path=f'{directory}/state.db'))
            h={'X-API-Key':'key'}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                old=signal('stale',emitted=NOW-timedelta(days=4),expiry=NOW+timedelta(days=1))
                assert (await client.post('/v1/signals',json=old.model_dump(mode='json'),headers=h)).status_code==422
                legacy={'as_of':'2026-12-01','symbol':'AAPL','strategy':'CatalystDrift','action':'buy',
                        'emitted_at':NOW.isoformat(),'expected_return':.02,'confidence':.8,
                        'risk':.2,'estimated_cost':.001,'horizon_days':2,'rationale':'test','metadata':{}}
                assert (await client.post('/v1/signals/legacy',json=legacy,headers=h)).status_code==200
                assert (await client.post('/v1/signals/legacy',json=legacy,headers=h)).json()['status']=='duplicate'
            app.state.store.close()
    asyncio.run(run())

@pytest.mark.parametrize('strategy', ['OrderFlowImbalance', 'RateShock', 'SectorReversion'])
def test_live_strategy_names_are_accepted(strategy):
    # An unlisted name 500s the legacy POST and crashes that strategy's live cycle.
    assert signal(1, strategy=strategy).strategy == strategy

def test_unknown_strategy_is_rejected():
    with pytest.raises(ValueError):
        signal(1, strategy='NotAStrategy')
