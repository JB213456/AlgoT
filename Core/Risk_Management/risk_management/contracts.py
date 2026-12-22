from datetime import datetime
from typing import Literal
import math
from pydantic import BaseModel, Field, model_validator


class Strict(BaseModel):
    model_config = {"extra": "forbid"}


class Limits(Strict):
    max_order_value: float = Field(gt=0)
    max_position_value: float = Field(gt=0)
    max_position_quantity: float = Field(gt=0)
    max_gross_fraction: float = Field(gt=0)
    max_net_fraction: float = Field(gt=0)
    max_symbol_fraction: float = Field(gt=0)
    max_sector_fraction: float = Field(gt=0)
    max_asset_class_fraction: float = Field(gt=0)
    max_strategy_fraction: float = Field(gt=0)
    max_leverage: float = Field(ge=1)
    max_daily_loss_fraction: float = Field(gt=0, le=1)
    max_weekly_loss_fraction: float = Field(gt=0, le=1)
    max_drawdown_fraction: float = Field(gt=0, le=1)
    max_strategy_drawdown_fraction: float = Field(gt=0, le=1)
    min_daily_volume: float = Field(gt=0)
    min_volume_ratio: float = Field(gt=0, le=1)
    max_participation_fraction: float = Field(gt=0, le=1)
    max_spread_fraction: float = Field(gt=0, le=1)
    max_slippage_fraction: float = Field(gt=0, le=1)
    max_liquidation_days: float = Field(gt=0)
    max_market_age_seconds: int = Field(gt=0)
    max_account_age_seconds: int = Field(gt=0)
    max_approval_seconds: int = Field(gt=0, le=300)
    max_heartbeat_age_seconds: int = Field(gt=0)
    required_services: list[str] = Field(min_length=1)
    max_annual_volatility: float = Field(gt=0)
    max_abs_beta: float = Field(gt=0)
    max_var_fraction: float = Field(gt=0)
    max_expected_shortfall_fraction: float = Field(gt=0)
    max_correlation: float = Field(gt=0, le=1)
    max_factor_exposure: float = Field(gt=0)
    max_stress_loss_fraction: float = Field(gt=0, le=1)
    allowed_asset_classes: list[str] = Field(min_length=1)
    allowed_symbols: list[str] = Field(min_length=1)
    allowed_strategies: list[str] = Field(min_length=1)
    allow_short: Literal[False]
    reduction_policy: Literal["block_all", "manual_reduce_only"]
    allow_emergency_liquidation: Literal[False] = False

    @model_validator(mode="after")
    def coherent(self):
        if any(not math.isfinite(value) for value in self.model_dump().values() if isinstance(value, float)):
            raise ValueError("financial limits must be finite")
        for name in ("max_gross_fraction", "max_net_fraction", "max_symbol_fraction", "max_sector_fraction", "max_asset_class_fraction", "max_strategy_fraction", "max_var_fraction", "max_expected_shortfall_fraction"):
            if getattr(self, name) > self.max_leverage:
                raise ValueError(f"{name} exceeds max_leverage")
        if not {"broker-reconciler", "market-data-db"}.issubset(set(self.required_services)):
            raise ValueError("broker reconciler and market database heartbeats are mandatory")
        for name in ("allowed_asset_classes", "allowed_symbols", "allowed_strategies"):
            values = getattr(self, name)
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate {name}")
        return self


class Position(Strict):
    symbol: str = Field(min_length=1)
    quantity: float
    strategy: str = Field(min_length=1)


class Instrument(Strict):
    symbol: str = Field(min_length=1)
    price: float = Field(gt=0)
    as_of: datetime
    asset_class: str = Field(min_length=1)
    sector: str = Field(min_length=1)
    daily_volume: float = Field(gt=0)
    spread_fraction: float | None = Field(default=None, ge=0)
    beta: float
    factors: dict[str, float] = Field(min_length=1)
    returns: list[float] = Field(min_length=61)
    tradable: bool


class Snapshot(Strict):
    report_id: str = Field(min_length=1)
    portfolio_account_version: int = Field(ge=1)
    as_of: datetime
    cash: float = Field(ge=0)
    positions: list[Position]
    instruments: list[Instrument]
    equity_history: list[float] = Field(min_length=2)
    daily_start_equity: float = Field(gt=0)
    weekly_start_equity: float = Field(gt=0)
    strategy_peak_equity: dict[str, float]
    strategy_equity: dict[str, float]
    broker_reconciled: bool
    broker_report_id: str = Field(min_length=1)
    broker_open_order_ids: list[str]

    @model_validator(mode="after")
    def consistent(self):
        if len({p.symbol for p in self.positions}) != len(self.positions):
            raise ValueError("duplicate positions")
        if len(set(self.broker_open_order_ids)) != len(self.broker_open_order_ids):
            raise ValueError("duplicate broker open order")
        if len({i.symbol for i in self.instruments}) != len(self.instruments):
            raise ValueError("duplicate instruments")
        if any(p.symbol not in {i.symbol for i in self.instruments} for p in self.positions):
            raise ValueError("missing held instrument")
        instrument_map = {i.symbol: i for i in self.instruments}
        observed_equity = self.cash + sum(p.quantity * instrument_map[p.symbol].price for p in self.positions)
        if observed_equity <= 0 or abs(self.equity_history[-1] - observed_equity) > max(0.01, observed_equity * 1e-4):
            raise ValueError("equity history disagrees with positions and cash")
        if not self.broker_reconciled:
            raise ValueError("broker reconciliation required")
        values = self.equity_history + list(self.strategy_peak_equity.values()) + list(self.strategy_equity.values())
        values += [self.cash, self.daily_start_equity, self.weekly_start_equity] + [p.quantity for p in self.positions]
        for i in self.instruments:
            values += [i.price, i.daily_volume, i.beta] + i.returns + list(i.factors.values())
            if i.spread_fraction is not None:
                values.append(i.spread_fraction)
        if any(not math.isfinite(v) for v in values) or any(v <= 0 for v in self.equity_history):
            raise ValueError("invalid numeric state")
        if self.as_of.tzinfo is None or any(i.as_of.tzinfo is None for i in self.instruments):
            raise ValueError("timezone required")
        if any(i.as_of > self.as_of for i in self.instruments):
            raise ValueError("future market data")
        return self


class Order(Strict):
    symbol: str = Field(min_length=1)
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0)
    reference_price: float = Field(gt=0)
    estimated_cost: float = Field(ge=0)
    strategy: str = Field(min_length=1)
    idempotency_id: str = Field(min_length=1)
    strategy_contributions: dict[str, float] = Field(default_factory=dict)
    signal_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def finite(self):
        if not all(math.isfinite(v) for v in [self.quantity, self.reference_price, self.estimated_cost, *self.strategy_contributions.values()]):
            raise ValueError("nonfinite order")
        if any(v < 0 for v in self.strategy_contributions.values()) or (self.strategy_contributions and abs(sum(self.strategy_contributions.values()) - 1) > 1e-6):
            raise ValueError("strategy contributions must sum to one")
        return self


class Proposal(Strict):
    contract_version: Literal["1"]
    proposal_id: str = Field(min_length=1)
    created_at: datetime
    expires_at: datetime
    request: dict
    account_report_id: str
    account_version: int
    orders: list[Order] = Field(min_length=1)
    portfolio: dict
    risk_required: Literal[True]
    execution_authorized: Literal[False]

    @model_validator(mode="after")
    def valid(self):
        if self.created_at.tzinfo is None or self.expires_at.tzinfo is None or self.expires_at <= self.created_at:
            raise ValueError("invalid proposal times")
        if len({o.idempotency_id for o in self.orders}) != len(self.orders):
            raise ValueError("duplicate order ID")
        return self


class Fill(Strict):
    fill_id: str
    approval_id: str
    order_id: str
    symbol: str = Field(min_length=1)
    side: Literal["buy", "sell"]
    quantity: float = Field(gt=0)
    price: float = Field(gt=0)
    executed_at: datetime


class Control(Strict):
    scope: Literal["global", "strategy", "symbol"]
    key: str = ""
    suspended: bool
    reason: str = Field(min_length=1)
    authorizer: str = Field(min_length=1)
