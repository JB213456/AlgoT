"""Single-writer SQLite operational journal; never writes to the market lake."""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS signals (
          signal_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, symbol TEXT NOT NULL,
          emitted_at TEXT NOT NULL, expires_at TEXT NOT NULL, action TEXT NOT NULL,
          payload TEXT NOT NULL, status TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS signals_active ON signals(status, symbol, expires_at);
        CREATE TABLE IF NOT EXISTS outcomes (
          signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id), observed_at TEXT NOT NULL,
          realized_return REAL NOT NULL, sample TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots (
          snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
          payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS market_context (
          symbol TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS file_cursors (
          path TEXT PRIMARY KEY, inode INTEGER NOT NULL, offset INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS worker_state (
          key TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS availability (
          strategy TEXT PRIMARY KEY, available INTEGER NOT NULL);
        ''')

    def add(self, signal):
        data = signal.model_dump(mode='json')
        try:
            self.db.execute('INSERT INTO signals VALUES (?,?,?,?,?,?,?,?)',
                (signal.signal_id, signal.strategy, signal.symbol, signal.emitted_at.isoformat(),
                 signal.expires_at.isoformat(), signal.action, json.dumps(data, sort_keys=True), 'active'))
            return True
        except sqlite3.IntegrityError:
            old = self.db.execute('SELECT payload FROM signals WHERE signal_id=?', (signal.signal_id,)).fetchone()
            if old and json.loads(old['payload']) == data:
                return False
            raise ValueError('signal_id reused with different payload') from None

    def add_outcome(self, outcome):
        signal = self.db.execute('SELECT * FROM signals WHERE signal_id=?', (outcome.signal_id,)).fetchone()
        if signal is None:
            raise ValueError('unknown signal')
        if outcome.observed_at < datetime.fromisoformat(signal['expires_at']):
            raise ValueError('outcome has not matured')
        try:
            self.db.execute('INSERT INTO outcomes VALUES (?,?,?,?)',
                            (outcome.signal_id, outcome.observed_at.isoformat(), outcome.realized_return, outcome.sample))
            return True
        except sqlite3.IntegrityError:
            old = self.db.execute('SELECT * FROM outcomes WHERE signal_id=?', (outcome.signal_id,)).fetchone()
            if old['observed_at'] == outcome.observed_at.isoformat() and old['realized_return'] == outcome.realized_return and old['sample'] == outcome.sample:
                return False
            raise ValueError('outcome already recorded') from None

    def active(self, now):
        self.db.execute("UPDATE signals SET status='expired' WHERE status='active' AND expires_at<=?", (now.isoformat(),))
        return [json.loads(row['payload']) for row in self.db.execute(
            "SELECT payload FROM signals WHERE status='active' AND expires_at>? ORDER BY signal_id", (now.isoformat(),))]

    def history(self, cutoff):
        return [dict(r) for r in self.db.execute('''SELECT s.strategy,s.symbol,s.action,s.emitted_at,s.expires_at,
          s.payload,o.realized_return,o.sample,o.observed_at FROM outcomes o JOIN signals s USING(signal_id)
          WHERE o.observed_at<=? ORDER BY o.observed_at DESC LIMIT 10000''', (cutoff.isoformat(),))]

    def set_market_context(self, context):
        data=context.model_dump(mode='json')
        self.db.execute('INSERT INTO market_context VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET observed_at=excluded.observed_at,payload=excluded.payload WHERE excluded.observed_at>=market_context.observed_at',
                        (context.symbol, context.observed_at.isoformat(), json.dumps(data, sort_keys=True)))

    def market_context(self, symbol, now):
        row=self.db.execute('SELECT payload FROM market_context WHERE symbol=? AND observed_at<=?',
                            (symbol, now.isoformat())).fetchone()
        return json.loads(row['payload']) if row else None

    def available(self, strategy):
        row = self.db.execute('SELECT available FROM availability WHERE strategy=?', (strategy,)).fetchone()
        return row is None or bool(row['available'])

    def set_available(self, strategy, available):
        self.db.execute('INSERT INTO availability VALUES (?,?) ON CONFLICT(strategy) DO UPDATE SET available=excluded.available',
                        (strategy, int(available)))

    def save_snapshot(self, now, payload):
        self.db.execute('INSERT INTO snapshots(created_at,payload) VALUES (?,?)', (now.isoformat(), json.dumps(payload)))

    def cursor(self, path):
        row = self.db.execute('SELECT inode,offset FROM file_cursors WHERE path=?', (str(path),)).fetchone()
        return (row['inode'], row['offset']) if row else None

    def set_cursor(self, path, inode, offset):
        self.db.execute('INSERT INTO file_cursors VALUES (?,?,?) ON CONFLICT(path) DO UPDATE SET inode=excluded.inode,offset=excluded.offset',
                        (str(path), inode, offset))

    def pending_outcomes(self, now, limit=10000):
        return [dict(r) for r in self.db.execute('''SELECT s.signal_id,s.payload,s.expires_at FROM signals s
          LEFT JOIN outcomes o USING(signal_id) WHERE o.signal_id IS NULL AND s.action IN ('buy','sell')
          AND s.expires_at<=? ORDER BY s.expires_at LIMIT ?''', (now.isoformat(), limit))]

    def worker_position(self):
        row = self.db.execute("SELECT value FROM worker_state WHERE key='outcome_position'").fetchone()
        return row['value'] if row else 0

    def set_worker_position(self, value):
        self.db.execute("INSERT INTO worker_state VALUES ('outcome_position',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))

    def signal_arrived_at(self):
        row = self.db.execute("SELECT value FROM worker_state WHERE key='signal_arrived_at'").fetchone()
        return row['value'] if row else None

    def mark_signal_arrived(self, when):
        self.db.execute("INSERT INTO worker_state VALUES ('signal_arrived_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (int(when.timestamp()),))

    def latest_expiry(self, now):
        """Unix time of the most recent signal expiry at or before now."""
        row = self.db.execute("SELECT MAX(expires_at) FROM signals WHERE expires_at<=?", (now.isoformat(),)).fetchone()
        return int(datetime.fromisoformat(row[0]).timestamp()) if row and row[0] else None

    def rebalance_triggered_at(self):
        row = self.db.execute("SELECT value FROM worker_state WHERE key='rebalance_triggered_at'").fetchone()
        return row['value'] if row else None

    def mark_rebalance_triggered(self, when):
        self.db.execute("INSERT INTO worker_state VALUES ('rebalance_triggered_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (int(when.timestamp()),))

    def close(self):
        self.db.close()
