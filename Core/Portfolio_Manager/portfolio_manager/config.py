"""Environment configuration; no broker credentials are accepted or used."""

from dataclasses import dataclass
import os
import math


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    db_path: str = "/tmp/algot-portfolio.sqlite3"
    aggregator_url: str = ""
    aggregator_api_key: str = ""
    market_data_url: str = ""
    market_data_api_key: str = ""
    feature_url: str = ""
    feature_api_key: str = ""
    risk_url: str = ""
    risk_api_key: str = ""
    execution_url: str = ""
    execution_api_key: str = ""
    execution_style: str = "limit"  # or "marketable_limit" (Execution Engine checks the NBBO first)
    outbox_interval_seconds: float = 5.0  # risk + execution outbox cycle
    min_cash_fraction: float = 0.10
    max_symbol_weight: float = 0.05
    max_strategy_weight: float = 0.25
    max_sector_weight: float = 0.30
    max_asset_class_weight: float = 0.80
    max_gross: float = 0.90
    max_net: float = 0.90
    max_beta: float = 0.70
    max_turnover: float = 0.20
    max_factor_exposure: float = 0.50
    max_hedge_weight: float = 0.20
    max_adv_participation: float = 0.01
    min_trade_usd: float = 25
    fixed_fraction: float = 0.02
    risk_budget_fraction: float = 0.01
    target_annual_vol: float = 0.12
    kelly_fraction: float = 0.25
    risk_aversion: float = 5.0
    max_data_age_days: int = 5
    min_history: int = 60
    max_symbols: int = 30
    hedge_symbol: str = "SPY"
    allow_hedging: bool = False
    rebalance_interval_hours: int = 24
    rebalance_threshold: float = 0.005
    # Paper experiments that haven't passed the research bar (comma list of
    # strategy names); each is held to experimental_strategy_weight instead
    # of max_strategy_weight.
    experimental_strategies: str = ""
    experimental_strategy_weight: float = 0.05
    # Fail-closed, mirrors Execution_Engine's own config.py and Signal
    # Aggregator's bootstrap_mode gate: only "paper" is accepted. Lets
    # optimise() trust an opportunity's bootstrap=True contributions (edge
    # from a strategy's own self-reported claim, not yet statistically
    # calibrated) without this service's own trading_mode independently
    # confirming paper-only first.
    trading_mode: str = "paper"

    @classmethod
    def from_env(cls):
        values = {}
        for field in cls.__dataclass_fields__.values():
            key = "PORTFOLIO_" + field.name.upper()
            if field.name in (
                "aggregator_url",
                "aggregator_api_key",
                "market_data_url",
                "market_data_api_key",
                "feature_url",
                "feature_api_key",
                "risk_url",
                "risk_api_key",
                "execution_url",
                "execution_api_key",
            ):
                key = {
                    "aggregator_url": "AGGREGATOR_URL",
                    "aggregator_api_key": "AGGREGATOR_API_KEY",
                    "market_data_url": "MARKET_DATA_DB_URL",
                    "market_data_api_key": "MARKET_DATA_DB_API_KEY",
                    "feature_url": "FEATURE_URL",
                    "feature_api_key": "FEATURE_API_KEY",
                    "risk_url": "RISK_URL",
                    "risk_api_key": "RISK_API_KEY",
                    "execution_url": "EXECUTION_URL",
                    "execution_api_key": "EXECUTION_API_KEY",
                }[field.name]
            raw = os.getenv(key)
            if raw is None:
                continue
            default = field.default
            values[field.name] = (
                raw.lower() in ("1", "true", "yes")
                if isinstance(default, bool)
                else int(raw)
                if isinstance(default, int)
                else float(raw)
                if isinstance(default, float)
                else raw
            )
        if values.get("trading_mode", cls.trading_mode) != "paper":
            raise ValueError(
                "live trading is unavailable: PORTFOLIO_TRADING_MODE must be 'paper'"
            )
        return cls(**values)

    def strategy_cap(self, name: str) -> float:
        experimental = {s.strip() for s in self.experimental_strategies.split(",") if s.strip()}
        if name in experimental:
            return min(self.max_strategy_weight, self.experimental_strategy_weight)
        return self.max_strategy_weight

    def validate(self):
        for field in self.__dataclass_fields__.values():
            value = getattr(self, field.name)
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"{field.name} must be finite")
        for name in (
            "min_cash_fraction",
            "max_symbol_weight",
            "max_strategy_weight",
            "max_sector_weight",
            "max_asset_class_weight",
            "max_adv_participation",
            "fixed_fraction",
            "risk_budget_fraction",
            "kelly_fraction",
            "max_factor_exposure",
            "max_hedge_weight",
            "rebalance_threshold",
            "experimental_strategy_weight",
        ):
            value = getattr(self, name)
            if not 0 < value <= 1:
                raise ValueError(f"{name} must be in (0,1]")
        if self.max_gross > 1 - self.min_cash_fraction or self.max_net > self.max_gross:
            raise ValueError("exposure limits exceed investible capital")
        for name in ("max_gross", "max_net", "max_beta", "max_turnover"):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in (0,1]")
        if (
            self.min_trade_usd <= 0
            or self.risk_aversion <= 0
            or self.target_annual_vol <= 0
        ):
            raise ValueError(
                "trade size, risk aversion and target volatility must be positive"
            )
        if self.execution_style not in ("limit", "marketable_limit") or self.outbox_interval_seconds <= 0:
            raise ValueError("execution_style must be limit or marketable_limit; outbox interval must be positive")
        if self.rebalance_interval_hours < 1 or self.max_data_age_days < 1:
            raise ValueError("invalid rebalance interval or data age")
        if self.min_history < 30 or self.max_symbols < 1 or self.min_trade_usd <= 0:
            raise ValueError("invalid history, symbols or trade limit")
