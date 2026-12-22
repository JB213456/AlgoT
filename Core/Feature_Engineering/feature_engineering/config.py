"""Environment configuration. Credentials are never logged."""
from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    market_data_url: str = "http://market-data-db-unified.algot-data.svc.cluster.local:8001"
    market_data_api_key: str = ""
    feature_api_key: str = ""
    cache_path: str = "/tmp/algot-features.sqlite3"
    max_symbols: int = 100
    max_lookback_days: int = 900
    max_rows: int = 250000
    freshness_days: int = 5

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            market_data_url=os.getenv("MARKET_DATA_DB_URL", cls.market_data_url),
            market_data_api_key=os.getenv("MARKET_DATA_DB_API_KEY", ""),
            feature_api_key=os.getenv("FEATURE_API_KEY", ""),
            cache_path=os.getenv("FEATURE_CACHE_PATH", cls.cache_path),
            max_symbols=int(os.getenv("FEATURE_MAX_SYMBOLS", "100")),
            max_lookback_days=int(os.getenv("FEATURE_MAX_LOOKBACK_DAYS", "900")),
            max_rows=int(os.getenv("FEATURE_MAX_ROWS", "250000")),
            freshness_days=int(os.getenv("FEATURE_FRESHNESS_DAYS", "5")),
        )
