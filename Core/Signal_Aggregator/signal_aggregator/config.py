from dataclasses import dataclass
import os

@dataclass(frozen=True)
class Settings:
    api_key: str = ''
    db_path: str = '/tmp/algot-aggregator.sqlite3'
    max_signal_age_hours: float = 48
    min_samples: int = 30
    min_confidence: float = 0.55
    min_liquidity_usd: float = 1000000
    min_sharpe: float = 0.0
    correlation_threshold: float = 0.7
    allowed_symbols: frozenset[str] = frozenset()
    signal_dir: str = ''
    market_data_url: str = ''
    market_data_api_key: str = ''
    worker_interval_seconds: float = 60

    @classmethod
    def from_env(cls):
        return cls(api_key=os.getenv('AGGREGATOR_API_KEY', ''),
                   db_path=os.getenv('AGGREGATOR_DB_PATH', cls.db_path),
                   max_signal_age_hours=float(os.getenv('AGGREGATOR_MAX_SIGNAL_AGE_HOURS', '48')),
                   min_samples=int(os.getenv('AGGREGATOR_MIN_SAMPLES', '30')),
                   min_confidence=float(os.getenv('AGGREGATOR_MIN_CONFIDENCE', '0.55')),
                   min_liquidity_usd=float(os.getenv('AGGREGATOR_MIN_LIQUIDITY_USD', '1000000')),
                   min_sharpe=float(os.getenv('AGGREGATOR_MIN_SHARPE', '0')),
                   correlation_threshold=float(os.getenv('AGGREGATOR_CORRELATION_THRESHOLD', '0.7')),
                   allowed_symbols=frozenset(filter(None, os.getenv('AGGREGATOR_ALLOWED_SYMBOLS', '').split(','))),
                   signal_dir=os.getenv('AGGREGATOR_SIGNAL_DIR', ''),
                   market_data_url=os.getenv('MARKET_DATA_DB_URL', ''),
                   market_data_api_key=os.getenv('MARKET_DATA_DB_API_KEY', ''),
                   worker_interval_seconds=float(os.getenv('AGGREGATOR_WORKER_INTERVAL_SECONDS', '60')))
