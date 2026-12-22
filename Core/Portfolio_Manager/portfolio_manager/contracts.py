"""Versioned input and output contracts for a non-executing portfolio service."""

from datetime import datetime, timezone
from typing import Literal
import math
import re
from pydantic import BaseModel, Field, field_validator, model_validator

SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,15}$")


class StrictModel(BaseModel):
    model_config = {"extra": "forbid"}


class Position(StrictModel):
    symbol: str
    quantity: float
    average_cost: float = Field(ge=0)
    realized_pnl: float = 0
    strategy: str | None = None

    @field_validator("symbol")
    @classmethod
    def symbol_valid(cls, value):
        if not SYMBOL.fullmatch(value):
            raise ValueError("invalid symbol")
        return value

    @field_validator("quantity", "average_cost", "realized_pnl")
    @classmethod
    def finite(cls, value):
        if not math.isfinite(value):
            raise ValueError("finite number required")
        return value


class AccountSnapshot(StrictModel):
    contract_version: Literal["1"] = "1"
    report_id: str = Field(min_length=1, max_length=128)
    as_of: datetime
    cash: float = Field(ge=0)
    realized_pnl_total: float = 0
    positions: list[Position]
    allow_short: bool = False
    allow_fractional: bool = False
    allowed_asset_classes: list[str] = Field(default_factory=lambda: ["equity", "etf"])
    allowed_hedge_symbols: list[str] = Field(default_factory=list)
    broker_tradable_symbols: list[str] = Field(default_factory=list)
    hedge_borrow_rate_annual: dict[str, float] = Field(default_factory=dict)

    @field_validator("as_of")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)

    @field_validator("cash", "realized_pnl_total")
    @classmethod
    def finite_cash(cls, value):
        if not math.isfinite(value):
            raise ValueError("finite cash required")
        return value

    @model_validator(mode="after")
    def unique_positions(self):
        if len({p.symbol for p in self.positions}) != len(self.positions):
            raise ValueError("duplicate position symbol")
        if any(
            not math.isfinite(rate) or rate < 0
            for rate in self.hedge_borrow_rate_annual.values()
        ):
            raise ValueError("invalid hedge borrow rate")
        if not self.allow_short and any(p.quantity < 0 for p in self.positions):
            raise ValueError("short position requires account permission")
        if any(
            not SYMBOL.fullmatch(s)
            for s in self.allowed_hedge_symbols + self.broker_tradable_symbols
        ):
            raise ValueError("invalid account instrument symbol")
        return self


class AssetMetadata(StrictModel):
    contract_version: Literal["1"] = "1"
    symbol: str
    effective_at: datetime
    asset_class: str = Field(min_length=1)
    sector: str = Field(min_length=1)
    factors: dict[str, float] = Field(default_factory=dict)
    source: str = Field(min_length=1)

    @field_validator("symbol")
    @classmethod
    def symbol_valid(cls, value):
        if not SYMBOL.fullmatch(value):
            raise ValueError("invalid symbol")
        return value

    @field_validator("effective_at")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)

    @field_validator("factors")
    @classmethod
    def finite_factors(cls, value):
        if not all(math.isfinite(x) for x in value.values()):
            raise ValueError("finite factors required")
        return value


class OpportunityContribution(StrictModel):
    signal_id: str
    strategy: str
    horizon_days: int | float = Field(gt=0)  # fractional = same-day hold
    calibrated_confidence_lower_bound: float = Field(ge=0, le=1)
    reliability_lower_bound: float = Field(ge=0, le=1)
    empirical_mean_return: float
    conservative_net_edge: float
    estimated_cost: float = Field(ge=0)
    liquidity_usd: float = Field(gt=0)
    sample_count: int = Field(ge=0)
    provenance: dict = Field(default_factory=dict)
    # True when this contribution's edge/confidence came from the strategy's
    # own self-reported claim (Signal Aggregator's bootstrap_mode, paper
    # trading only) rather than from statistically-calibrated outcome
    # history -- see signal_aggregator/engine.py.
    bootstrap: bool = False
    # Signal Aggregator's /v1/opportunities repeats these at the per-
    # contribution level too (engine.py's candidates entries, same source
    # as the fields the 2026-12-11 fix already accepted at the batch level
    # above) -- unused here, but StrictModel's extra="forbid" rejects the
    # whole response over them the instant any real opportunity exists,
    # which never happened before bootstrap_mode (observed live 2026-12-15).
    symbol: str | None = None
    direction: Literal["buy", "sell"] | None = None
    score: float | None = None
    freshness: float | None = None
    expires_at: datetime | None = None
    market_regime: str | None = None
    expected_return_claim: float | None = None

    @field_validator(
        "empirical_mean_return",
        "conservative_net_edge",
        "estimated_cost",
        "liquidity_usd",
    )
    @classmethod
    def finite(cls, value):
        if not math.isfinite(value):
            raise ValueError("finite number required")
        return value


class Opportunity(StrictModel):
    symbol: str
    direction: Literal["buy", "sell"]
    score: float
    combined_confidence_lower_bound: float = Field(ge=0, le=1)
    expires_at: datetime
    contributions: list[OpportunityContribution] = Field(min_length=1)
    conflicts: list[dict] = Field(default_factory=list)
    bootstrap: bool = False
    # Same as OpportunityContribution's extra diagnostic fields above.
    explanation: str | None = None

    @field_validator("expires_at")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)

    @field_validator("symbol")
    @classmethod
    def symbol_valid(cls, value):
        if not SYMBOL.fullmatch(value):
            raise ValueError("invalid symbol")
        return value


class OpportunityBatch(StrictModel):
    contract_version: Literal["1"]
    as_of: datetime
    opportunities: list[Opportunity]
    # Signal Aggregator's /v1/opportunities already sends these diagnostic-only
    # fields (why a signal was excluded, batch-level conflict resolution, the
    # scoring method) -- unused here, but StrictModel's extra="forbid" rejected
    # the whole response over them (observed live, 2026-12-11).
    excluded: list[dict] = Field(default_factory=list)
    conflicts: list[dict] = Field(default_factory=list)
    method: str | None = None

    @field_validator("as_of")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)


class ExecutionFill(StrictModel):
    contract_version: Literal["1"] = "1"
    fill_id: str = Field(min_length=1)
    proposal_id: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0)
    price: float = Field(gt=0)
    fee: float = Field(ge=0)
    executed_at: datetime
    strategy: str | None = None

    @field_validator("executed_at")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)

    @field_validator("quantity", "price", "fee")
    @classmethod
    def finite(cls, value):
        if not math.isfinite(value):
            raise ValueError("finite number required")
        return value


class RebalanceRequest(StrictModel):
    contract_version: Literal["1"] = "1"
    request_id: str = Field(min_length=1, max_length=128)
    as_of: datetime
    reason: Literal["scheduled", "signal", "threshold"]
    method: Literal[
        "mean_variance", "minimum_variance", "risk_parity", "equal_risk_contribution"
    ] = "mean_variance"
    sizing: Literal[
        "fixed_fractional",
        "volatility",
        "risk_budget",
        "liquidity",
        "confidence",
        "fractional_kelly",
    ] = "risk_budget"

    @field_validator("as_of")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timezone required")
        return value.astimezone(timezone.utc)
