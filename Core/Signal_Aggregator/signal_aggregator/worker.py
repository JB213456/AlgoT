"""Optional local JSONL bridge and read-only observed-outcome worker."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import logging
import math
import threading
import time
import httpx
from .contracts import LegacySignal, MarketContextV1, OutcomeV1, SignalV1
from .store import Store

log = logging.getLogger('signal_aggregator.worker')
FILES = ('catalyst_drift.jsonl', 'momentum_residual.jsonl', 'liquidity_reversion.jsonl',
         'quality_compound.jsonl', 'adaptive_trend.jsonl')
STRATEGY_BY_FILE = dict(zip(FILES, ('CatalystDrift', 'MomentumResidual', 'LiquidityReversion',
                                    'QualityCompound', 'AdaptiveTrend')))

class MarketReader:
    def __init__(self, url, key, client=None):
        self.client = client or httpx.Client(base_url=url.rstrip('/'), timeout=15,
                                               headers={'X-API-Key': key})
        self.owned = client is None

    def rows(self, dataset, symbol, start, end, snapshot, timeframe='1Day'):
        body = {'symbols': [symbol], 'start': start.isoformat(), 'end': end.isoformat(),
                'as_of': snapshot.isoformat(), 'dedup': 'canonical', 'limit': 1200}
        if dataset == 'bars':
            # Always one timeframe: without it the DB's 1Min bars (~400/day)
            # fill the 1200-row cap and every context/outcome read is deferred.
            body['timeframes'] = [timeframe]
        response = self.client.post(f'/v1/datasets/{dataset}/point-in-time', json=body)
        response.raise_for_status()
        result = response.json()['rows']
        if len(result) >= 1200:
            raise ValueError('market data row limit reached')
        return sorted(result, key=lambda row: row['timestamp'])

    def close(self):
        if self.owned:
            self.client.close()


class PortfolioManagerClient:
    def __init__(self, url, key, client=None):
        self.client = client or httpx.Client(base_url=url.rstrip('/'), timeout=30,
                                               headers={'X-API-Key': key})
        self.owned = client is None

    def rebalance(self, now):
        body = {'contract_version': '1', 'request_id': f'signal-{int(now.timestamp())}',
                'as_of': now.isoformat(), 'reason': 'signal'}
        response = self.client.post('/v1/rebalances', json=body)
        response.raise_for_status()
        return response.json()

    def close(self):
        if self.owned:
            self.client.close()


def maybe_trigger_rebalance(store, portfolio, cooldown_seconds, now):
    """Fire at most one signal-driven rebalance per cooldown window, and only
    when a signal has arrived since the last trigger -- this coalesces every
    signal that lands between worker ticks (or during the cooldown) into a
    single /v1/rebalances call instead of one per signal."""
    # A signal arriving or expiring both change the target portfolio; an
    # expiry is what closes a same-day position.
    changes = [t for t in (store.signal_arrived_at(), store.latest_expiry(now)) if t is not None]
    if not changes:
        return
    changed = max(changes)
    triggered = store.rebalance_triggered_at()
    if triggered is not None and changed <= triggered:
        return
    if triggered is not None and now.timestamp() - triggered < cooldown_seconds:
        return
    try:
        result = portfolio.rebalance(now)
    except httpx.HTTPError as exc:
        log.warning('rebalance trigger failed: %s', exc)
        return
    store.mark_rebalance_triggered(now)
    log.info('signal-driven rebalance triggered: %s', result.get('status', result))


def ingest_files(directory, store, now=None, max_lines=1000):
    """Cursor advances after each complete line; replay is safe after a crash."""
    now = now or datetime.now(timezone.utc)
    stats = {'created': 0, 'duplicate': 0, 'rejected': 0}
    for name in FILES:
        path = Path(directory) / name
        if not path.is_file():
            continue
        stat = path.stat()
        saved = store.cursor(path)
        offset = saved[1] if saved and saved[0] == stat.st_ino and saved[1] <= stat.st_size else 0
        with path.open('rb') as stream:
            stream.seek(offset)
            for _ in range(max_lines):
                line = stream.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    break
                new_offset = stream.tell()
                try:
                    legacy = LegacySignal.model_validate_json(line)
                    signal = legacy.to_v1()
                    if signal.strategy != STRATEGY_BY_FILE[name]:
                        raise ValueError('invalid strategy or action')
                    if store.add(signal):
                        stats['created'] += 1
                    else:
                        stats['duplicate'] += 1
                except (ValueError, UnicodeDecodeError) as exc:
                    stats['rejected'] += 1
                    log.warning('rejected %s offset %s: %s', name, offset, exc)
                store.set_cursor(path, stat.st_ino, new_offset)
                offset = new_offset
    return stats


def _bar_time(row):
    return datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).astimezone(timezone.utc)


def observe_intraday_signal(signal, reader, now):
    """Same-day signal (horizon < 1 day): entry at the open of the first 1Min
    bar starting at or after emission, exit at the close of the last bar that
    completes by expiry."""
    if now < signal.expires_at + timedelta(minutes=1):
        return None
    bars = reader.rows('bars', signal.symbol, signal.emitted_at, signal.expires_at, now, timeframe='1Min')
    entry = next((b for b in bars if _bar_time(b) >= signal.emitted_at), None)
    done = [b for b in bars if _bar_time(b) + timedelta(minutes=1) <= signal.expires_at]
    if entry is None or not done or _bar_time(done[-1]) < _bar_time(entry):
        return None
    start, end = float(entry['open']), float(done[-1]['close'])
    if not all(math.isfinite(v) and v > 0 for v in (start, end)):
        return None
    return OutcomeV1(signal_id=signal.signal_id, observed_at=now, realized_return=end / start - 1, sample='live')


def observe_signal(signal, reader, now):
    """Return a gross directional-horizon outcome only from complete bars."""
    if signal.horizon_days < 1:
        return observe_intraday_signal(signal, reader, now)
    horizon = math.ceil(signal.horizon_days)
    as_of_text = signal.provenance.get('as_of')
    start_day = datetime.fromisoformat(as_of_text).date() if as_of_text else signal.emitted_at.date()
    start = datetime.combine(start_day - timedelta(days=10), datetime.min.time(), timezone.utc)
    end = min(now, start + timedelta(days=horizon * 2 + 45))
    bars = reader.rows('bars', signal.symbol, start, end, now)
    eligible = [b for b in bars if _bar_time(b).date() <= start_day]
    if not eligible:
        return None
    first = eligible[-1]
    later = [b for b in bars if _bar_time(b) > _bar_time(first)]
    if len(later) < horizon:
        return None
    last = later[horizon - 1]
    first_time, last_time = _bar_time(first), _bar_time(last)
    if last_time + timedelta(days=1) > now:
        return None  # daily bar is only complete after the following UTC midnight
    actions = reader.rows('corporate_actions', signal.symbol, first_time, last_time, now)
    if any(first_time < _bar_time(a) <= last_time for a in actions):
        return None  # unadjusted price; split/dividend would bias the return
    start_close, end_close = float(first['close']), float(last['close'])
    if not all(math.isfinite(v) and v > 0 for v in (start_close, end_close)):
        return None
    return OutcomeV1(signal_id=signal.signal_id, observed_at=now,
                     realized_return=end_close / start_close - 1, sample='live')


def observe_pending(store, reader, now=None):
    now = now or datetime.now(timezone.utc)
    stats = {'outcomes': 0, 'contexts': 0, 'deferred': 0}
    all_pending = store.pending_outcomes(now)
    position = store.worker_position() % len(all_pending) if all_pending else 0
    pending = (all_pending[position:position+100] +
               all_pending[:max(0, position+100-len(all_pending))])[:min(100, len(all_pending))]
    if all_pending:
        store.set_worker_position((position + len(pending)) % len(all_pending))
    for row in pending:
        signal = SignalV1.model_validate(json.loads(row['payload']))
        try:
            outcome = observe_signal(signal, reader, now)
            if outcome and store.add_outcome(outcome):
                stats['outcomes'] += 1
            else:
                stats['deferred'] += 1
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            stats['deferred'] += 1
            log.warning('outcome deferred for %s: %s', signal.signal_id, exc)
    symbols = {SignalV1.model_validate(json.loads(r['payload'])).symbol for r in pending}
    symbols.update(s['symbol'] for s in store.active(now))
    for symbol in sorted(symbols):
        try:
            bars = reader.rows('bars', symbol, now-timedelta(days=45), now, now)
            recent = [b for b in bars if _bar_time(b) + timedelta(days=1) <= now][-20:]
            if len(recent) < 20:
                continue
            if now - _bar_time(recent[-1]) > timedelta(days=5):
                continue
            dollars = [float(b['close']) * float(b['volume']) for b in recent]
            if not all(math.isfinite(v) and v > 0 for v in dollars):
                continue
            store.set_market_context(MarketContextV1(symbol=symbol, observed_at=now,
                                                       liquidity_usd=sum(dollars)/20))
            stats['contexts'] += 1
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning('market context deferred for %s: %s', symbol, exc)
    return stats


class Worker:
    def __init__(self, settings):
        self.settings = settings
        self.stop = threading.Event()
        self.thread = None

    def start(self):
        if not self.settings.signal_dir and not self.settings.market_data_url and not self.settings.portfolio_manager_url:
            return
        self.thread = threading.Thread(target=self.run, name='aggregator-worker', daemon=True)
        self.thread.start()

    def run(self):
        store = Store(self.settings.db_path)
        reader = MarketReader(self.settings.market_data_url, self.settings.market_data_api_key) if self.settings.market_data_url else None
        portfolio = PortfolioManagerClient(self.settings.portfolio_manager_url, self.settings.portfolio_manager_api_key) if self.settings.portfolio_manager_url else None
        observed_at = None
        try:
            while not self.stop.is_set():
                try:
                    if self.settings.signal_dir:
                        log.info('signal import %s', ingest_files(self.settings.signal_dir, store))
                    now = time.monotonic()
                    if reader and (observed_at is None or now - observed_at >= self.settings.observation_interval_seconds):
                        observed_at = now
                        log.info('market observation %s', observe_pending(store, reader))
                    if portfolio:
                        maybe_trigger_rebalance(store, portfolio, self.settings.rebalance_cooldown_seconds,
                                                 datetime.now(timezone.utc))
                except Exception:
                    log.exception('worker cycle failed')
                self.stop.wait(self.settings.worker_interval_seconds)
        finally:
            if reader:
                reader.close()
            if portfolio:
                portfolio.close()
            store.close()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=20)
