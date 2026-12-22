"""Small derived-value cache; market data remains in the database service."""
import json
import sqlite3
from threading import Lock


class FeatureCache:
    def __init__(self, path: str):
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.lock = Lock()
        with self.connection:
            self.connection.execute("CREATE TABLE IF NOT EXISTS features (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def get(self, key: str):
        with self.lock:
            row = self.connection.execute("SELECT value FROM features WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, value: dict):
        with self.lock, self.connection:
            self.connection.execute("INSERT OR REPLACE INTO features VALUES (?,?)", (key, json.dumps(value, allow_nan=False)))

    def close(self):
        self.connection.close()
