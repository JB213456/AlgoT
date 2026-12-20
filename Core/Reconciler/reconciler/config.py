"""Environment configuration for the broker/risk reconciler."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    alpaca_key: str = ""
    alpaca_secret: str = ""
    alpaca_url: str = "https://paper-api.alpaca.markets"
    portfolio_url: str = ""
    portfolio_api_key: str = ""
    market_data_url: str = ""
    market_data_api_key: str = ""
    feature_url: str = ""
    feature_api_key: str = ""
    risk_url: str = ""
    risk_api_key: str = ""
    # Optional: when set, run_cycle also builds instrument data for symbols
    # Signal Aggregator currently has an opportunity for, not only symbols
    # already held. Without this, Risk Management can never approve a
    # brand-new position -- its instruments snapshot only ever covered
    # symbols the broker already reports a position in, so every first buy
    # of a symbol 422'd/rejected as UNSUPPORTED_INSTRUMENT, structurally,
    # regardless of anything upstream (observed live, 2026-12-15: the
    # first real sized order this system ever produced was rejected this
    # way). Left empty, behavior is unchanged from before this existed.
    aggregator_url: str = ""
    aggregator_api_key: str = ""
    hedge_symbol: str = "SPY"
    poll_seconds: int = 60
    min_history: int = 61
    max_data_age_days: int = 5

    @classmethod
    def from_env(cls):
        env = {
            "alpaca_key": "ALPACA_TRADING_KEY",
            "alpaca_secret": "ALPACA_TRADING_SECRET",
            "alpaca_url": "ALPACA_TRADING_URL",
            "portfolio_url": "PORTFOLIO_URL",
            "portfolio_api_key": "PORTFOLIO_API_KEY",
            "market_data_url": "MARKET_DATA_URL",
            "market_data_api_key": "MARKET_DATA_API_KEY",
            "feature_url": "FEATURE_URL",
            "feature_api_key": "FEATURE_API_KEY",
            "risk_url": "RISK_URL",
            "risk_api_key": "RISK_RECONCILER_KEY",
            "aggregator_url": "AGGREGATOR_URL",
            "aggregator_api_key": "AGGREGATOR_API_KEY",
            "hedge_symbol": "RECONCILER_HEDGE_SYMBOL",
            "poll_seconds": "RECONCILER_POLL_SECONDS",
            "min_history": "RECONCILER_MIN_HISTORY",
            "max_data_age_days": "RECONCILER_MAX_DATA_AGE_DAYS",
        }
        values = {}
        for field_name, var in env.items():
            raw = os.getenv(var)
            if raw is None:
                continue
            default = getattr(cls, field_name)
            values[field_name] = int(raw) if isinstance(default, int) else raw
        return cls(**values)

    def validate(self):
        required = (
            self.alpaca_key, self.alpaca_secret,
            self.portfolio_url, self.portfolio_api_key,
            self.market_data_url, self.market_data_api_key,
            self.feature_url, self.feature_api_key,
            self.risk_url, self.risk_api_key,
        )
        if not all(required):
            raise ValueError("alpaca, portfolio, market, feature and risk endpoints/keys are required")
        if self.poll_seconds < 15:
            raise ValueError("poll_seconds must be at least 15")
        if self.min_history < 61:
            raise ValueError("min_history must cover Risk Management's 61-day return requirement")
        if self.max_data_age_days < 1:
            raise ValueError("max_data_age_days must be positive")
