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
    # How often the worker checks for new/expired signals to trigger a
    # rebalance (local SQLite only, cheap).
    worker_interval_seconds: float = 10
    # Market-context and outcome reads hit the shared DB (~one read per
    # pending signal and active symbol), so they keep their own slower clock.
    observation_interval_seconds: float = 60
    portfolio_manager_url: str = ''
    portfolio_manager_api_key: str = ''
    # Minimum gap between signal-driven rebalance triggers (see worker.py's
    # maybe_trigger_rebalance): the worker loop still only checks once per
    # worker_interval_seconds, so this is a *floor* on top of that, not a
    # separate clock -- it protects the optimizer/DB from being triggered on
    # every single signal once higher-frequency strategies land.
    rebalance_cooldown_seconds: float = 30
    # Mirrors Execution_Engine/config.py's fail-closed EXECUTION_MODE check:
    # this service has no live-trading capability either, and 'paper' is the
    # only value accepted below -- a deliberate, auditable statement of that,
    # not a toggle anyone can flip to go live.
    trading_mode: str = 'paper'
    # While a strategy has fewer than min_samples matured outcomes, the
    # calibration gate below would reject every signal it ever emits
    # (engine.py's insufficient_out_of_sample_history), which is correct for
    # real capital but means a brand-new strategy can never accumulate the
    # live/paper outcomes needed to someday pass that gate on its own merit.
    # In paper mode only, this lets such a strategy trade on its own
    # self-reported edge/confidence until it has enough real history, at
    # which point engine.py automatically switches it to the full
    # statistically-calibrated path -- see engine.py's evaluate(). Fail-closed
    # with trading_mode: refused below unless trading_mode == 'paper'.
    bootstrap_mode: bool = False

    @classmethod
    def from_env(cls):
        trading_mode = os.getenv('AGGREGATOR_TRADING_MODE', 'paper')
        if trading_mode != 'paper':
            raise ValueError("live trading is unavailable: AGGREGATOR_TRADING_MODE must be 'paper'")
        bootstrap_mode = os.getenv('AGGREGATOR_BOOTSTRAP_MODE', 'false').lower() == 'true'
        if bootstrap_mode and trading_mode != 'paper':
            raise ValueError('bootstrap_mode is only permitted in paper trading mode')
        return cls(trading_mode=trading_mode, bootstrap_mode=bootstrap_mode,
                   api_key=os.getenv('AGGREGATOR_API_KEY', ''),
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
                   worker_interval_seconds=float(os.getenv('AGGREGATOR_WORKER_INTERVAL_SECONDS', '10')),
                   observation_interval_seconds=float(os.getenv('AGGREGATOR_OBSERVATION_INTERVAL_SECONDS', '60')),
                   portfolio_manager_url=os.getenv('PORTFOLIO_MANAGER_URL', ''),
                   portfolio_manager_api_key=os.getenv('PORTFOLIO_MANAGER_API_KEY', ''),
                   rebalance_cooldown_seconds=float(os.getenv('AGGREGATOR_REBALANCE_COOLDOWN_SECONDS', '30')))
