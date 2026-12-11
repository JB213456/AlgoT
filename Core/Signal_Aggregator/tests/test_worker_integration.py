"""JSONL-to-market-observation integration using the unified HTTP shape."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import httpx
from signal_aggregator.store import Store
from signal_aggregator.worker import MarketReader, ingest_files, observe_pending


def test_jsonl_restart_and_observed_outcome():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    signal_day = now - timedelta(days=100)
    dates = [signal_day + timedelta(days=i) for i in range(35)]
    dates += [now - timedelta(days=i) for i in range(25, 0, -1)]
    bars = [{'timestamp': day.replace(hour=0).isoformat(), 'close': 100 + i,
             'volume': 100_000} for i, day in enumerate(dates)]
    calls = []
    def api(request):
        assert request.headers['X-API-Key'] == 'db-key'
        data = json.loads(request.content)
        calls.append((request.url.path, data))
        if request.url.path.endswith('/bars/point-in-time'):
            start = datetime.fromisoformat(data['start'])
            end = datetime.fromisoformat(data['end'])
            return httpx.Response(200, json={'rows': [b for b in bars
                if start <= datetime.fromisoformat(b['timestamp']) <= end]})
        return httpx.Response(200, json={'rows': []})
    client = httpx.Client(base_url='http://market.test', transport=httpx.MockTransport(api),
                          headers={'X-API-Key': 'db-key'})
    reader = MarketReader('http://market.test', 'db-key', client=client)
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'catalyst_drift.jsonl'
        signal = {'as_of': signal_day.date().isoformat(), 'symbol': 'AAPL',
                  'strategy': 'CatalystDrift', 'action': 'buy', 'emitted_at': signal_day.isoformat(),
                  'expected_return': .03, 'confidence': .8, 'risk': .2,
                  'estimated_cost': .001, 'horizon_days': 2, 'rationale': 'integration', 'metadata': {}}
        with path.open('wb') as stream:
            stream.write((json.dumps(signal) + '\n').encode())
            stream.write(b'{"partial":')
        store = Store(f'{directory}/state.db')
        assert ingest_files(directory, store, now)['created'] == 1
        assert ingest_files(directory, store, now)['created'] == 0
        with path.open('ab') as stream:
            stream.write(b' true}\n')  # malformed complete record: cursor still advances
        assert ingest_files(directory, store, now)['rejected'] == 1
        result = observe_pending(store, reader, now)
        assert result['outcomes'] == 1
        assert result['contexts'] == 1
        outcome = store.db.execute('SELECT realized_return FROM outcomes').fetchone()[0]
        assert abs(outcome - .02) < 1e-10
        assert store.market_context('AAPL', now)['liquidity_usd'] > 1_000_000
        assert any('corporate_actions' in path for path, _ in calls)
        store.close()
        reopened = Store(f'{directory}/state.db')
        assert ingest_files(directory, reopened, now)['created'] == 0
        assert observe_pending(reopened, reader, now)['outcomes'] == 0
        reopened.close()
    client.close()


def test_split_affected_outcome_deferred():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'catalyst_drift.jsonl'
        emitted = now - timedelta(days=10)
        signal = {'as_of': emitted.date().isoformat(), 'symbol': 'AAPL',
                  'strategy': 'CatalystDrift', 'action': 'buy', 'emitted_at': emitted.isoformat(),
                  'confidence': .8, 'risk': .2, 'estimated_cost': .001, 'horizon_days': 1}
        path.write_text(json.dumps(signal) + '\n')
        store = Store(f'{directory}/state.db')
        ingest_files(directory, store, now)
        class Reader:
            def rows(self, dataset, symbol, start, end, snapshot):
                if dataset == 'corporate_actions':
                    return [{'timestamp': (emitted + timedelta(days=1)).replace(hour=0).isoformat(),
                             'action_type': 'split'}]
                return [{'timestamp': emitted.replace(hour=0).isoformat(), 'close': 100, 'volume': 100000},
                        {'timestamp': (emitted+timedelta(days=1)).replace(hour=0).isoformat(),
                         'close': 50, 'volume': 100000}]
        assert observe_pending(store, Reader(), now)['outcomes'] == 0
        store.close()
