from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, constr, root_validator, validator

from backend.domain.finn_v2_contract import normalize_interaction_mode

FINN_V2_REASONING_PROMPT_VERSION = "2026-08-21.context-repair"
FINN_V2_REASONING_SCHEMA_VERSION = "2026-08-17.block6"
FINN_V2_REASONING_VERSION = "2026-08-17.block6"


class ReasoningClaimType(str, Enum):
    FACT = "fact"
    INFERENCE = "inference"
    EVALUATION = "evaluation"
    RECOMMENDATION = "recommendation"
    UNCERTAINTY = "uncertainty"


class ReasoningConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ProposalOperationType(str, Enum):
    SAVE_TRADER_PROFILE = "save_trader_profile"
    SELECT_ASSET = "select_asset"
    CREATE_INDICATOR_CONFIGURATION = "create_indicator_configuration"
    UPDATE_INDICATOR_CONFIGURATION = "update_indicator_configuration"
    DELETE_INDICATOR_CONFIGURATION = "delete_indicator_configuration"
    CREATE_SETUP = "create_setup"
    CREATE_STRATEGY = "create_strategy"
    UPDATE_SETUP = "update_setup"
    DELETE_SETUP = "delete_setup"
    UPDATE_STRATEGY = "update_strategy"
    DELETE_STRATEGY = "delete_strategy"
    CREATE_BOT = "create_bot"
    UPDATE_BOT = "update_bot"
    DELETE_BOT = "delete_bot"
    DEACTIVATE_BOT = "deactivate_bot"
    WATCHLIST_ADD = "watchlist_add"
    WATCHLIST_REMOVE = "watchlist_remove"
    SAVE_TRADE_PLAN = "save_trade_plan"
    CREATE_MANUAL_TRADE_PLAN = "create_manual_trade_plan"
    ACTIVATE_PAPER_BOT = "activate_paper_bot"
    ACTIVATE_LIVE_BOT = "activate_live_bot"
    PORTFOLIO_REBALANCE = "portfolio_rebalance"
    MANUAL_ORDER = "manual_order"


class ReasoningClaim(BaseModel):
    claim_id: str
    claim_type: ReasoningClaimType
    text: constr(min_length=1, max_length=600)
    evidence_refs: List[str] = Field(default_factory=list)
    confidence: ReasoningConfidence

    class Config:
        extra = "forbid"


class ReasoningSupportingPoint(BaseModel):
    title: constr(min_length=1, max_length=120)
    explanation: constr(min_length=1, max_length=500)
    evidence_refs: List[str] = Field(default_factory=list)

    class Config:
        extra = "forbid"


class ReasoningNextStep(BaseModel):
    title: constr(min_length=1, max_length=120)
    instruction: constr(min_length=1, max_length=400)
    operation_type: Optional[str] = None
    target_entity_type: Optional[str] = None
    target_entity_id: Optional[str] = None
    requires_confirmation: bool = False

    class Config:
        extra = "forbid"


class ProposalCandidate(BaseModel):
    operation_type: ProposalOperationType
    target_type: str
    target_id: Optional[str] = None
    asset: Optional[str] = None
    proposed_changes: Dict[str, Any] = Field(default_factory=dict)
    evidence_refs: List[str] = Field(default_factory=list)
    impact_summary: str
    risk_summary: str
    confirmation_required: bool

    @validator("proposed_changes", pre=True)
    def _normalize_proposed_changes(cls, value: Any) -> Dict[str, Any]:
        if value in (None, ""):
            return {}
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid_proposed_changes_json") from exc
            if parsed is None:
                return {}
            if not isinstance(parsed, dict):
                raise ValueError("invalid_proposed_changes_type")
            return parsed
        if isinstance(value, dict):
            return value
        raise ValueError("invalid_proposed_changes_type")

    class Config:
        extra = "forbid"


class ReasoningResult(BaseModel):
    reasoning_result_id: str
    run_id: str
    user_id: int
    mode: Literal[
        "CAPABILITY",
        "READ",
        "EVALUATE",
        "CREATE_PROPOSAL",
        "ACTION_PROPOSAL",
        "CLARIFICATION",
        "CONFIRMATION",
        "EXECUTION",
        "UNAVAILABLE",
    ]
    direct_answer: constr(min_length=1, max_length=1200)
    main_observation: constr(min_length=1, max_length=500)
    supporting_points: List[ReasoningSupportingPoint] = Field(default_factory=list, max_items=4)
    claims: List[ReasoningClaim] = Field(default_factory=list)
    uncertainty_summary: Optional[str] = None
    uncertainty_codes: List[str] = Field(default_factory=list)
    next_step: Optional[ReasoningNextStep] = None
    follow_up_question: Optional[constr(min_length=1, max_length=300)] = None
    proposal_candidate: Optional[ProposalCandidate] = None
    evidence_refs_used: List[str] = Field(default_factory=list)
    prompt_version: str = FINN_V2_REASONING_PROMPT_VERSION
    reasoning_version: str = FINN_V2_REASONING_VERSION
    model: str
    reasoning_provenance: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    @validator("supporting_points")
    def _limit_points(cls, value: List[ReasoningSupportingPoint]) -> List[ReasoningSupportingPoint]:
        if len(value) > 4:
            raise ValueError("too_many_supporting_points")
        return value

    @validator("mode", pre=True)
    def _normalize_mode(cls, value: str) -> str:
        return normalize_interaction_mode(value)

    @root_validator
    def _validate_proposal_candidate_mode(cls, values):
        mode = values.get("mode")
        proposal_candidate = values.get("proposal_candidate")
        if proposal_candidate is not None and mode not in {"CREATE_PROPOSAL", "ACTION_PROPOSAL"}:
            raise ValueError("proposal_candidate_not_allowed")
        return values

    class Config:
        extra = "forbid"


class ReasoningRepairIssue(BaseModel):
    """Sanitized verifier feedback supplied to the single bounded model repair."""

    path: str
    code: str
    missing_scopes: List[str] = Field(default_factory=list)
    grounding_values: Dict[str, Any] = Field(default_factory=dict)

    class Config:
        extra = "forbid"


class ReasoningRepairClaimContext(BaseModel):
    """The evidence available to one rejected model claim."""

    claim_id: Optional[str] = None
    path: str
    text: str
    evidence_refs: List[str] = Field(default_factory=list)

    class Config:
        extra = "forbid"


class ReasoningRepairContract(BaseModel):
    """Bounded, auditable input for one Block 6 repair attempt."""

    operation_id: Optional[str] = None
    contract_version: Optional[str] = None
    original_user_question: str
    verifier_issues: List[ReasoningRepairIssue] = Field(default_factory=list)
    rejected_claims: List[ReasoningRepairClaimContext] = Field(default_factory=list)
    forbidden_claim_relationships: List[str] = Field(default_factory=list)
    allowed_actions: List[Literal[
        "remove_claim",
        "narrow_claim",
        "convert_causality_to_observation",
        "replace_with_supported_claim",
        "state_evidence_limitation",
    ]] = Field(default_factory=list)

    class Config:
        extra = "forbid"


class PersistedReasoningRecord(BaseModel):
    reasoning_result_id: str
    run_id: str
    user_id: int
    orchestrator_result_id: str
    policy_decision_id: str
    snapshot_id: str
    validation_id: str
    status: Literal["pending", "generating", "ready", "unavailable", "failed"]
    mode: Literal[
        "CAPABILITY",
        "READ",
        "EVALUATE",
        "CREATE_PROPOSAL",
        "ACTION_PROPOSAL",
        "CLARIFICATION",
        "CONFIRMATION",
        "EXECUTION",
        "UNAVAILABLE",
    ]
    context_version: str
    evidence_set_hash: str
    input_hash: str
    prompt_version: str
    schema_version: str = FINN_V2_REASONING_SCHEMA_VERSION
    reasoning_version: str = FINN_V2_REASONING_VERSION
    model: Optional[str] = None
    result: Optional[ReasoningResult] = None
    error_codes: List[str] = Field(default_factory=list)
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    latency_ms: Optional[int] = None
    retry_count: int = 0
    created_at: datetime
    completed_at: Optional[datetime] = None

    @validator("mode", pre=True)
    def _normalize_mode(cls, value: str) -> str:
        return normalize_interaction_mode(value)

    class Config:
        extra = "forbid"
