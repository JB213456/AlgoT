"""Fail-closed configuration. Live host is deliberately not configurable."""
import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class Settings:
    broker_key: str
    broker_secret: str
    risk_key: str
    inbound_key: str
    risk_url: str
    db_path: str = "/data/execution.sqlite3"
    paper_url: str = "https://paper-api.alpaca.markets"
    trading_enabled: bool = False
    account_id: str = ""
    market_data_url: str = ""
    market_data_key: str = ""
    max_slippage_bps: float = 20.0
    operator_key: str = ""

    @classmethod
    def from_env(cls):
        if os.getenv("EXECUTION_MODE", "paper") != "paper" or os.getenv("EXECUTION_LIVE_ENABLED", "false").lower() != "false":
            raise ValueError("live trading is unavailable")
        values = {k: os.getenv(v, "") for k, v in (("broker_key", "ALPACA_TRADING_KEY"), ("broker_secret", "ALPACA_TRADING_SECRET"), ("risk_key", "RISK_EXECUTION_KEY"), ("inbound_key", "EXECUTION_API_KEY"), ("risk_url", "RISK_URL"), ("operator_key", "EXECUTION_OPERATOR_KEY"))}
        # broker_key is issued by Alpaca, which uses short, fixed-format key
        # IDs (~20-26 chars) we have no control over -- only the secrets we
        # generate ourselves are length-gated. All five must still be
        # present and pairwise distinct.
        keys = ("broker_key", "broker_secret", "risk_key", "inbound_key", "operator_key")
        generated_keys = ("broker_secret", "risk_key", "inbound_key", "operator_key")
        if not values["broker_key"] or any(len(values[k]) < 32 for k in generated_keys) or len(set(values[k] for k in keys)) != len(keys):
            raise ValueError("five distinct injected credentials required (broker_key non-empty, others at least 32 characters)")
        parsed = urlparse(values["risk_url"])
        if parsed.scheme not in ("http", "https") or parsed.hostname != "algot-risk-management.algot-core.svc" or parsed.port not in (None, 8080) or parsed.username or parsed.password or parsed.path not in ("", "/"):
            raise ValueError("risk endpoint must be the cluster Risk service")
        if os.getenv("ALPACA_TRADING_URL", "https://paper-api.alpaca.markets").rstrip("/") != "https://paper-api.alpaca.markets":
            raise ValueError("only Alpaca paper trading endpoint allowed")
        market_url = os.getenv("MARKET_DATA_URL", "")
        market_key = os.getenv("MARKET_DATA_API_KEY", "")
        if market_url and market_url.rstrip("/") != "http://market-data-db-unified.algot-data.svc:8001":
            raise ValueError("market data must come from the unified database")
        if market_url and (len(market_key) < 32 or market_key in values.values()):
            raise ValueError("dedicated market data credential required")
        slippage = float(os.getenv("EXECUTION_MAX_SLIPPAGE_BPS", "20"))
        if not 0 < slippage <= 100:
            raise ValueError("invalid slippage protection")
        return cls(**values, db_path=os.getenv("EXECUTION_DB_PATH", "/data/execution.sqlite3"), trading_enabled=os.getenv("EXECUTION_PAPER_ENABLED", "false").lower() == "true", account_id=os.getenv("ALPACA_ACCOUNT_ID", ""), market_data_url=market_url, market_data_key=market_key, max_slippage_bps=slippage)
