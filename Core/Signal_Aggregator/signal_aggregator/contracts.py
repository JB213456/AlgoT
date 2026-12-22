"""Version 1 operational contracts. Returns are gross of estimated costs."""
from datetime import datetime, timezone
from typing import Literal
import math
import re
from pydantic import BaseModel, Field, field_validator, model_validator

# Originally just the first 5 strategies written; Strategies/ has grown to
# eleven since (see AlgoT/CLAUDE.md's Repository shape). Missing a name here
# isn't a 4xx a caller can shrug off: strategy_common/daemon.py's POST to
# this service deliberately doesn't catch its own errors, so a strategy
# whose name isn't listed here crashes its live Deployment's process on
# every cycle that actually finds a signal -- confirmed 2026-12-15 for
# HighLow52W/SectorReversion before this list included them.
STRATEGIES = frozenset({
    'CatalystDrift', 'MomentumResidual', 'LiquidityReversion', 'QualityCompound', 'AdaptiveTrend',
    'LowVolBAB', 'HighLow52W', 'Accruals', 'MacroYieldCurve', 'CorporateActionDrift', 'SectorReversion',
})
SYMBOL = re.compile(r'^[A-Z][A-Z0-9.\-]{0,15}$')

class SignalV1(BaseModel):
    contract_version: Literal['1'] = '1'
    signal_id: str = Field(min_length=1, max_length=128)
    strategy: str
    symbol: str
    action: Literal['buy', 'sell', 'hold', 'exit']
    emitted_at: datetime
    expires_at: datetime
    # Fractional horizons are same-day signals (e.g. 0.05 days is about 72 minutes).
    horizon_days: int | float = Field(gt=0, le=365)
    confidence: float = Field(ge=0, le=1)
    expected_return: float | None = None
    risk: float | None = Field(default=None, ge=0)
    estimated_cost: float | None = Field(default=None, ge=0)
    liquidity_usd: float | None = Field(default=None, gt=0)
    market_regime: str | None = None
    provenance: dict = Field(default_factory=dict)

    @field_validator('emitted_at', 'expires_at')
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('timezone required')
        return value.astimezone(timezone.utc)

    @field_validator('expected_return', 'risk', 'estimated_cost', 'confidence', 'liquidity_usd')
    @classmethod
    def finite(cls, value):
        if value is not None and not math.isfinite(value):
            raise ValueError('finite number required')
        return value

    @model_validator(mode='after')
    def valid(self):
        if self.strategy not in STRATEGIES:
            raise ValueError('unknown strategy')
        if not SYMBOL.fullmatch(self.symbol):
            raise ValueError('invalid symbol')
        if self.expires_at <= self.emitted_at:
            raise ValueError('expiry must follow emission')
        return self

class LegacySignal(BaseModel):
    as_of: str
    symbol: str
    strategy: str
    action: Literal['buy', 'sell', 'hold', 'exit']
    emitted_at: datetime
    expected_return: float | None = None
    confidence: float
    risk: float | None = None
    estimated_cost: float | None = None
    liquidity_usd: float | None = Field(default=None, gt=0)
    horizon_days: int | float = Field(gt=0, le=365)
    rationale: str = ''
    metadata: dict = Field(default_factory=dict)

    def to_v1(self):
        from datetime import timedelta
        # The existing producer has no ID or expiry. A stable digest of the
        # original record makes retries idempotent; expiry is an adapter policy.
        import hashlib
        payload = self.model_dump(mode='json')
        digest = hashlib.sha256(__import__('json').dumps(payload, sort_keys=True).encode()).hexdigest()
        emitted = self.emitted_at
        if emitted.tzinfo is None:
            raise ValueError('legacy emitted_at requires timezone')
        return SignalV1(signal_id=digest, strategy=self.strategy, symbol=self.symbol,
                        action=self.action, emitted_at=emitted,
                        expires_at=emitted + timedelta(days=min(self.horizon_days, 7)),
                        horizon_days=self.horizon_days, confidence=self.confidence,
                        expected_return=self.expected_return, risk=self.risk,
                        estimated_cost=self.estimated_cost, liquidity_usd=self.liquidity_usd,
                        provenance={'source': 'strategy_jsonl_v1', 'as_of': self.as_of,
                                    'rationale': self.rationale, 'metadata': self.metadata})

class MarketContextV1(BaseModel):
    symbol: str
    observed_at: datetime
    liquidity_usd: float = Field(gt=0)
    market_regime: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator('symbol')
    @classmethod
    def symbol_valid(cls, value):
        if not SYMBOL.fullmatch(value):
            raise ValueError('invalid symbol')
        return value

    @field_validator('observed_at')
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('timezone required')
        return value.astimezone(timezone.utc)

    @field_validator('liquidity_usd')
    @classmethod
    def finite(cls, value):
        if not math.isfinite(value):
            raise ValueError('finite number required')
        return value

class OutcomeV1(BaseModel):
    signal_id: str
    observed_at: datetime
    realized_return: float
    sample: Literal['live', 'out_of_sample', 'backtest'] = 'live'

    @field_validator('observed_at')
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('timezone required')
        return value.astimezone(timezone.utc)

    @field_validator('realized_return')
    @classmethod
    def finite(cls, value):
        if not math.isfinite(value):
            raise ValueError('finite number required')
        return value
