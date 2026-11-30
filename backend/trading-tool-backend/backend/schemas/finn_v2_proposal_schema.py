from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Literal, Optional, Union

from pydantic import BaseModel, Field, constr, root_validator, validator

from backend.schemas.finn_v2_policy_schema import OperationType


PROPOSAL_VERSION = "2026-08-17.block5"
ProposalStatus = Literal["draft", "pending_confirmation", "confirmed", "invalidated", "expired", "canceled"]


class ProposalTarget(BaseModel):
    target_type: Literal[
        "profile",
        "indicator_configuration",
        "asset",
        "setup",
        "strategy",
        "watchlist",
        "trade_plan",
        "manual_trade_plan",
        "bot",
        "portfolio",
        "order",
    ]
    target_id: Optional[str] = None
    asset: Optional[str] = None

    @validator("asset")
    def _normalize_asset(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = str(value).strip().upper()
        return normalized or None

    class Config:
        extra = "forbid"


class IndicatorConfigurationChange(BaseModel):
    indicator_id: str
    operation: Literal["add", "update", "remove"]
    before: Optional[dict] = None
    after: Optional[dict] = None

    class Config:
        extra = "forbid"


class AssetSelectionChange(BaseModel):
    asset: str

    @validator("asset")
    def _normalize_asset(cls, value: str) -> str:
        normalized = str(value).strip().upper()
        if not normalized:
            raise ValueError("asset_required")
        return normalized

    class Config:
        extra = "forbid"


class TraderProfileChange(BaseModel):
    profile_fields: Dict[str, Any]
    context_update_mode: str = "replace"

    @validator("context_update_mode")
    def _validate_context_update_mode(cls, value: str) -> str:
        if value not in {"replace", "append"}:
            raise ValueError("profile_context_update_mode_invalid")
        return value

    @validator("profile_fields")
    def _validate_fields(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        from backend.domain.finn_trader_profile_action_contract import validate_profile_fields
        return validate_profile_fields(value)

    class Config:
        extra = "forbid"


class SetupChange(BaseModel):
    setup_id: int
    changed_fields: Dict[str, Any]
    before: Optional[Dict[str, Any]] = None
    before_state: Optional[Dict[str, Any]] = None
    requested_state: Optional[Dict[str, Any]] = None
    target_revision: Optional[str] = None
    snapshot_timestamp: Optional[datetime] = None

    class Config:
        extra = "forbid"


class SetupDeleteChange(BaseModel):
    setup_id: int

    class Config:
        extra = "forbid"


class SetupCreateChange(BaseModel):
    setup_fields: Dict[str, Any]

    class Config:
        extra = "forbid"


class StrategyCreateChange(BaseModel):
    """Draft fields for a strategy that has not been persisted yet."""

    strategy_fields: Dict[str, Any]

    class Config:
        extra = "forbid"


class StrategyChange(BaseModel):
    strategy_id: int
    changed_fields: Dict[str, Any]
    before: Optional[Dict[str, Any]] = None
    before_state: Optional[Dict[str, Any]] = None
    requested_state: Optional[Dict[str, Any]] = None
    target_revision: Optional[str] = None
    snapshot_timestamp: Optional[datetime] = None

    class Config:
        extra = "forbid"


class StrategyDeleteChange(BaseModel):
    strategy_id: int

    class Config:
        extra = "forbid"


class WatchlistChange(BaseModel):
    asset: str
    operation: Literal["add", "remove"]
    quote_currency: Optional[str] = None
    legacy_market_only: bool = False

    @validator("quote_currency")
    def _normalize_quote(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = str(value).strip().upper()
        if normalized not in {"EUR", "USDT"}:
            raise ValueError("unsupported_watchlist_quote")
        return normalized

    @validator("asset")
    def _normalize_asset(cls, value: str) -> str:
        normalized = str(value).strip().upper()
        if not normalized:
            raise ValueError("asset_required")
        return normalized

    class Config:
        extra = "forbid"


class TradePlanChange(BaseModel):
    plan_id: Optional[str] = None
    changed_fields: Dict[str, Any]

    class Config:
        extra = "forbid"


class ManualTradePlanChange(BaseModel):
    plan_fields: Dict[str, Any]

    @validator("plan_fields")
    def _validate_plan(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        from backend.domain.finn_manual_trade_plan_contract import validate_manual_trade_plan

        # Derived risk is always recalculated; caller-supplied risk or
        # executable flags cannot enter the immutable proposal payload.
        return validate_manual_trade_plan(value)

    class Config:
        extra = "forbid"


class BotActivationChange(BaseModel):
    bot_id: int
    requested_mode: Literal["paper", "live"]
    current_is_live: bool

    class Config:
        extra = "forbid"


class BotCreateChange(BaseModel):
    bot_fields: Dict[str, Any]

    class Config:
        extra = "forbid"


class BotChange(BaseModel):
    bot_id: int
    changed_fields: Dict[str, Any]
    before: Optional[Dict[str, Any]] = None
    before_state: Optional[Dict[str, Any]] = None
    requested_state: Optional[Dict[str, Any]] = None
    target_revision: Optional[str] = None
    snapshot_timestamp: Optional[datetime] = None

    class Config:
        extra = "forbid"


class BotDeleteChange(BaseModel):
    bot_id: int

    class Config:
        extra = "forbid"


class PortfolioRebalanceChange(BaseModel):
    target_allocations: Dict[str, Decimal]

    class Config:
        extra = "forbid"


class ManualOrderChange(BaseModel):
    asset: str
    side: Literal["buy", "sell"]
    order_type: Literal["market", "limit"]
    quantity: Optional[Decimal] = None
    notional: Optional[Decimal] = None
    limit_price: Optional[Decimal] = None

    @validator("asset")
    def _normalize_asset(cls, value: str) -> str:
        normalized = str(value).strip().upper()
        if not normalized:
            raise ValueError("asset_required")
        return normalized

    @root_validator
    def _validate_order_shape(cls, values):
        quantity = values.get("quantity")
        notional = values.get("notional")
        order_type = values.get("order_type")
        limit_price = values.get("limit_price")
        if quantity is None and notional is None:
            raise ValueError("quantity_or_notional_required")
        if order_type == "limit" and limit_price is None:
            raise ValueError("limit_price_required")
        return values

    class Config:
        extra = "forbid"


ProposalChangeUnion = Union[
    TraderProfileChange,
    AssetSelectionChange,
    IndicatorConfigurationChange,
    SetupCreateChange,
    StrategyCreateChange,
    SetupChange,
    SetupDeleteChange,
    StrategyChange,
    StrategyDeleteChange,
    WatchlistChange,
    TradePlanChange,
    ManualTradePlanChange,
    BotActivationChange,
    BotCreateChange,
    BotChange,
    BotDeleteChange,
    PortfolioRebalanceChange,
    ManualOrderChange,
]


class ValidatedProposalInput(BaseModel):
    operation_type: OperationType
    target: ProposalTarget
    change: ProposalChangeUnion
    impact_summary: str
    risk_summary: str
    source_run_id: str
    source_snapshot_id: str
    source_validation_id: str
    evidence_set_hash: str
    action_envelope: Optional[Dict[str, Any]] = None
    idempotency_key: constr(min_length=16, max_length=128)
    expires_at: datetime

    @root_validator
    def _validate_change_matches_operation(cls, values):
        operation = values.get("operation_type")
        change = values.get("change")
        expected = {
            "save_trader_profile": TraderProfileChange,
            "select_asset": AssetSelectionChange,
            "create_indicator_configuration": IndicatorConfigurationChange,
            "update_indicator_configuration": IndicatorConfigurationChange,
            "delete_indicator_configuration": IndicatorConfigurationChange,
            "create_setup": SetupCreateChange,
            "create_strategy": StrategyCreateChange,
            "update_setup": SetupChange,
            "delete_setup": SetupDeleteChange,
            "update_strategy": StrategyChange,
            "delete_strategy": StrategyDeleteChange,
            "create_bot": BotCreateChange,
            "update_bot": BotChange,
            "delete_bot": BotDeleteChange,
            "deactivate_bot": BotChange,
            "watchlist_add": WatchlistChange,
            "watchlist_remove": WatchlistChange,
            "save_trade_plan": TradePlanChange,
            "create_manual_trade_plan": ManualTradePlanChange,
            "activate_paper_bot": BotActivationChange,
            "activate_live_bot": BotActivationChange,
            "portfolio_rebalance": PortfolioRebalanceChange,
            "manual_order": ManualOrderChange,
        }
        if operation and change and not isinstance(change, expected[operation]):
            raise ValueError("operation_change_mismatch")
        if operation == "activate_paper_bot" and isinstance(change, BotActivationChange) and change.requested_mode != "paper":
            raise ValueError("operation_change_mismatch")
        if operation == "activate_live_bot" and isinstance(change, BotActivationChange) and change.requested_mode != "live":
            raise ValueError("operation_change_mismatch")
        return values

    class Config:
        extra = "forbid"
        smart_union = True


class FinnV2ProposalRecord(BaseModel):
    proposal_id: str
    run_id: str
    user_id: int
    policy_decision_id: str
    status: ProposalStatus
    operation_type: OperationType
    target: ProposalTarget
    payload_json: dict
    payload_hash: str
    evidence_set_hash: str
    idempotency_key: str
    requires_step_up_auth: bool
    proposal_version: str = PROPOSAL_VERSION
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
