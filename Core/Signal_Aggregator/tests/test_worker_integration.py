"""JSONL-to-market-observation integration using the unified HTTP shape."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import httpx
from signal_aggregator.store import Store
from signal_aggregator.worker import MarketReader, ingest_files, maybe_trigger_rebalance, observe_pending


def test_jsonl_restart_and_observed_outcome():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    signal_day = now - timedelta(days=100)
    dates = [signal_day + timedelta(days=i) for i in range(35)]
    dates += [now - timedelta(days=i) for i in range(25, 0, -1)]
    bars = [{'timestamp': day.replace(hour=0).isoformat(), 'timeframe': '1Day', 'close': 100 + i,
             'volume': 100_000} for i, day in enumerate(dates)]
    # Enough recent 1Min bars to trip the reader's 1200-row cap if it ever stops asking for 1Day only.
    bars += [{'timestamp': (now - timedelta(minutes=m)).isoformat(), 'timeframe': '1Min', 'close': 1,
              'volume': 1} for m in range(1, 2000)]
    calls = []
    def api(request):
        assert request.headers['X-API-Key'] == 'db-key'
        data = json.loads(request.content)
        calls.append((request.url.path, data))
        if request.url.path.endswith('/bars/point-in-time'):
            start = datetime.fromisoformat(data['start'])
            end = datetime.fromisoformat(data['end'])
            wanted = data.get('timeframes')
            return httpx.Response(200, json={'rows': [b for b in bars
                if start <= datetime.fromisoformat(b['timestamp']) <= end
                and (not wanted or b['timeframe'] in wanted)]})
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
        assert all(body.get('timeframes') == ['1Day'] for path, body in calls if path.endswith('/bars/point-in-time'))
        assert not any('timeframes' in body for path, body in calls if 'corporate_actions' in path)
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


def test_maybe_trigger_rebalance_debounces_and_cools_down():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')

        class Portfolio:
            def __init__(self):
                self.calls = []

            def rebalance(self, when):
                self.calls.append(when)
                return {'status': 'proposed'}

        portfolio = Portfolio()
        # No signal has arrived yet -- nothing to trigger.
        maybe_trigger_rebalance(store, portfolio, 300, now)
        assert portfolio.calls == []

        store.mark_signal_arrived(now)
        maybe_trigger_rebalance(store, portfolio, 300, now)
        assert portfolio.calls == [now]

        # Same arrival, called again immediately: already handled, no-op.
        maybe_trigger_rebalance(store, portfolio, 300, now + timedelta(seconds=1))
        assert portfolio.calls == [now]

        # A new signal arrives, but within the cooldown window: no-op.
        later = now + timedelta(seconds=60)
        store.mark_signal_arrived(later)
        maybe_trigger_rebalance(store, portfolio, 300, later)
        assert portfolio.calls == [now]

        # Cooldown elapsed since the last trigger: fires again.
        after_cooldown = now + timedelta(seconds=301)
        maybe_trigger_rebalance(store, portfolio, 300, after_cooldown)
        assert portfolio.calls == [now, after_cooldown]
        store.close()


def test_maybe_trigger_rebalance_does_not_mark_triggered_on_http_error():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')

        class FailingPortfolio:
            def rebalance(self, when):
                raise httpx.ConnectTimeout('down')

        store.mark_signal_arrived(now)
        maybe_trigger_rebalance(store, FailingPortfolio(), 300, now)
        assert store.rebalance_triggered_at() is None
        store.close()


def _intraday_signal(emitted, horizon_days=0.05):
    from signal_aggregator.contracts import LegacySignal
    return LegacySignal(as_of=emitted.date().isoformat(), symbol='SPY', strategy='CatalystDrift', action='buy',
                        emitted_at=emitted, confidence=0.6, horizon_days=horizon_days).to_v1()


def test_fractional_horizon_expires_the_same_day_and_integral_ids_are_unchanged():
    emitted = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    signal = _intraday_signal(emitted)
    assert signal.expires_at == emitted + timedelta(minutes=72)
    # Whole-day horizons still serialize as integers, so existing signal IDs don't change.
    assert isinstance(_intraday_signal(emitted, horizon_days=1).horizon_days, int)


def test_intraday_outcome_uses_minute_bars_over_the_holding_window():
    from signal_aggregator.worker import observe_signal
    emitted = datetime(2026, 12, 1, 15, 0, 30, tzinfo=timezone.utc)
    signal = _intraday_signal(emitted)
    bars = [{'timestamp': (datetime(2026, 12, 1, 15, tzinfo=timezone.utc) + timedelta(minutes=m)).isoformat(),
             'timeframe': '1Min', 'open': 100 + m, 'close': 100.5 + m} for m in range(0, 120)]

    class Reader:
        def rows(self, dataset, symbol, start, end, now, timeframe='1Day'):
            assert timeframe == '1Min'
            return [b for b in bars if start <= datetime.fromisoformat(b['timestamp']) <= end]

    assert observe_signal(signal, Reader(), signal.expires_at) is None  # last bar not complete yet
    outcome = observe_signal(signal, Reader(), signal.expires_at + timedelta(minutes=2))
    # entry: open of the 15:01 bar (101); exit: close of the 16:11 bar, the last to finish by 16:12:30 (171.5)
    assert abs(outcome.realized_return - (171.5 / 101 - 1)) < 1e-12


def test_a_signal_expiry_triggers_a_rebalance():
    now = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    with TemporaryDirectory() as directory:
        store = Store(f'{directory}/state.db')
        signal = _intraday_signal(now)
        store.add(signal)
        store.mark_signal_arrived(now)

        class Portfolio:
            calls = []

            def rebalance(self, when):
                self.calls.append(when)
                return {'status': 'proposed'}

        maybe_trigger_rebalance(store, Portfolio(), 30, now)
        expiry = signal.expires_at + timedelta(seconds=1)
        maybe_trigger_rebalance(store, Portfolio(), 30, expiry)
        assert Portfolio.calls == [now, expiry]
        store.close()
