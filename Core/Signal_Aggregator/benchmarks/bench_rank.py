"""Bounded ranking benchmark with calibrated history and 1,000 candidates."""
from datetime import datetime, timezone, timedelta
from tempfile import TemporaryDirectory
from time import perf_counter
from signal_aggregator.config import Settings
from signal_aggregator.contracts import OutcomeV1, SignalV1
from signal_aggregator.engine import Engine
from signal_aggregator.store import Store

with TemporaryDirectory() as directory:
    store = Store(f'{directory}/state.db')
    now = datetime.now(timezone.utc)
    for i in range(30):
        start = now - timedelta(days=100-i)
        signal = SignalV1(signal_id=f'history-{i}', strategy='AdaptiveTrend', symbol='SPY',
            action='buy', emitted_at=start, expires_at=start+timedelta(days=1),
            horizon_days=1, confidence=.9, risk=.2, estimated_cost=.001,
            liquidity_usd=10_000_000)
        store.add(signal)
        store.add_outcome(OutcomeV1(signal_id=signal.signal_id,
                                   observed_at=start+timedelta(days=2),
                                   realized_return=.02+i*.00001, sample='out_of_sample'))
    for i in range(1000):
        store.add(SignalV1(signal_id=str(i), strategy='AdaptiveTrend', symbol=f'S{i}',
            action='buy', emitted_at=now-timedelta(minutes=1), expires_at=now+timedelta(days=1),
            horizon_days=1, confidence=.9, risk=.2, estimated_cost=.001,
            liquidity_usd=10_000_000))
    start = perf_counter()
    result = Engine(store, Settings(db_path=f'{directory}/state.db', min_confidence=.5)).evaluate(now)
    elapsed = perf_counter()-start
    print(f'1000 calibrated opportunities ranked in {elapsed:.3f}s')
    assert len(result['opportunities']) == 1000
    assert elapsed < 5
    store.close()
