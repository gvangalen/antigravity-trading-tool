"""Versioned, run-bound FINN V2 runtime contract.

New runs create this contract before any selector, resolver, tool, or reasoning
phase. Terminal delivery is a projection of persisted contract state, never a
second reconstruction from orchestration artifacts.
"""
from __future__ import annotations

from hashlib import sha256
import json
from datetime import datetime
from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, Field


FINN_RUNTIME_CONTRACT_VERSION = "2026-09-03.runtime-contract.v1"
FINN_PUBLIC_PROJECTION_VERSION = "2026-09-03.terminal-projection.v1"
# Persistent contracts use the same semantic version as the public projection,
# but retain a separate name for the repository boundary.
RUNTIME_CONTRACT_VERSION = "2026-09-04.runtime-contract.v1"
PENDING_STATUS = "pending"
_WORKFLOW_EVENTS = frozenset({
    "draft_created",
    "confirmation_issued",
    "confirmed",
    "execution_started",
    "execution_blocked",
    "execution_succeeded",
    "execution_failed",
    "cancelled",
})


def _json_safe(value: Any) -> Any:
    """Normalize typed domain values before the contract reaches JSONB."""
    # Keep this representation identical to the proposal persistence boundary:
    # Decimal/date-like domain values are canonical strings, not lossy floats.
    return json.loads(json.dumps(value, default=str))


class ResolvedActionEnvelope(BaseModel):
    """One revisioned action identity shared by projection and execution.

    The operation registry remains the schema authority. This envelope stores
    only the resolved values for one action, preventing later layers from
    independently re-deriving target, asset, lineage, or changed fields.
    """

    action_id: str
    conversation_id: Optional[str] = None
    user_id: int
    operation_id: str
    action_polarity: str
    target_mode: Literal["none", "single", "collection"] = "none"
    canonical_target: Dict[str, Any] = Field(default_factory=dict)
    canonical_targets: Dict[str, Any] = Field(default_factory=dict)
    asset: Optional[str] = None
    lineage: Dict[str, Any] = Field(default_factory=dict)
    known_inputs: Dict[str, Any] = Field(default_factory=dict)
    changed_fields: Dict[str, Any] = Field(default_factory=dict)
    resolution_source: Optional[str] = None
    proposal_status: str = "unsealed"
    revision: int = 1
    envelope_hash: str = ""

    class Config:
        extra = "forbid"

    def with_hash(self) -> "ResolvedActionEnvelope":
        payload = self.dict(exclude={"envelope_hash"})
        digest = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        return self.copy(update={"envelope_hash": digest})


def _resolved_action_envelope(state: Dict[str, Any], *, sealed: bool = False) -> Dict[str, Any]:
    identity = dict(state.get("identity") or {})
    operation_id = str(state.get("final_operation_id") or state.get("initial_operation_id") or "")
    if not operation_id:
        return {}
    from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

    contract = FinnV2OperationRegistry().require_supported(operation_id)
    supplied = _json_safe(dict(state.get("supplied_inputs") or {}))
    target = _json_safe(dict(state.get("canonical_entity_target") or {}))
    collection = _json_safe(dict(state.get("canonical_target_collection") or {}))
    previous = dict(state.get("resolved_action_envelope") or {})
    revision = int(previous.get("revision") or 0) + 1
    changed = supplied.get("changed_fields")
    if not isinstance(changed, dict):
        changed = {}
    relation = dict(target.get("relation") or {})
    relation_asset = (
        supplied.get("asset")
        or target.get("asset_symbol")
        or relation.get("asset_symbol")
        or relation.get("symbol")
        or state.get("canonical_target")
    )
    lineage: Dict[str, Any] = {}
    for entity_type in ("setup", "strategy", "bot"):
        entity_id = supplied.get(f"{entity_type}_id") or relation.get(f"{entity_type}_id")
        entity_name = supplied.get(f"{entity_type}_name") or relation.get(f"{entity_type}_name")
        if target.get("entity_type") == entity_type:
            entity_id = entity_id or target.get("entity_id")
            entity_name = entity_name or target.get("display_name")
        if entity_id is None and not entity_name:
            continue
        lineage[entity_type] = {
            "entity_id": entity_id,
            "display_name": entity_name,
            "owner_id": int(identity.get("user_id") or 0),
            "asset_symbol": str(relation_asset).upper() if relation_asset else None,
            "timeframe": relation.get("timeframe") or supplied.get("timeframe"),
        }
    asset = (
        supplied.get("asset")
        or target.get("asset_symbol")
        or relation.get("symbol")
        or state.get("canonical_target")
    )
    envelope = ResolvedActionEnvelope(
        action_id=str(previous.get("action_id") or state.get("contract_id") or identity.get("run_id") or ""),
        conversation_id=identity.get("conversation_id"),
        user_id=int(identity.get("user_id") or 0),
        operation_id=operation_id,
        action_polarity=contract.action_polarity.value,
        target_mode="collection" if collection else "single" if target else "none",
        canonical_target=target,
        canonical_targets=collection,
        asset=str(asset).upper() if asset else None,
        lineage=lineage,
        known_inputs=supplied,
        changed_fields=changed,
        resolution_source=(target.get("source") or state.get("target_source")),
        proposal_status="sealed" if sealed else str(previous.get("proposal_status") or "unsealed"),
        revision=revision,
    ).with_hash()
    return envelope.dict()


def refresh_resolved_action_envelope(state: Dict[str, Any], *, sealed: bool = False) -> Dict[str, Any]:
    state = dict(state)
    envelope = _resolved_action_envelope(state, sealed=sealed)
    if envelope:
        state["resolved_action_envelope"] = envelope
    return state


def seal_resolved_action_envelope(
    state: Dict[str, Any], *, proposal_target: Dict[str, Any], proposal_change: Dict[str, Any]
) -> Dict[str, Any]:
    """Seal the hydrated proposal target and typed change into one revision."""
    state = refresh_resolved_action_envelope(dict(state), sealed=True)
    envelope = dict(state.get("resolved_action_envelope") or {})
    if not envelope:
        raise RuntimeContractImmutableFieldError("resolved_action_envelope_missing")
    envelope["proposal_target"] = _json_safe(dict(proposal_target or {}))
    envelope["proposal_change"] = _json_safe(dict(proposal_change or {}))
    lineage = dict(envelope.get("lineage") or {})
    for entity_type in ("setup", "strategy", "bot"):
        fields = envelope["proposal_change"].get(f"{entity_type}_fields")
        if not isinstance(fields, dict):
            continue
        relation = dict(lineage.get(entity_type) or {})
        entity_id = fields.get(f"{entity_type}_id") or relation.get("entity_id")
        display_name = fields.get("name") or fields.get(f"{entity_type}_name") or relation.get("display_name")
        if entity_id is None and not display_name:
            continue
        relation.update({
            "entity_id": entity_id,
            "display_name": display_name,
            "owner_id": envelope.get("user_id"),
            "asset_symbol": fields.get("symbol") or fields.get("asset") or relation.get("asset_symbol"),
            "timeframe": fields.get("timeframe") or relation.get("timeframe"),
        })
        lineage[entity_type] = relation
    for fields in envelope["proposal_change"].values():
        if not isinstance(fields, dict):
            continue
        for entity_type in ("setup", "strategy", "bot"):
            entity_id = fields.get(f"{entity_type}_id")
            display_name = fields.get(f"{entity_type}_name")
            if entity_id is None and not display_name:
                continue
            relation = dict(lineage.get(entity_type) or {})
            relation.update({
                "entity_id": entity_id or relation.get("entity_id"),
                "display_name": display_name or relation.get("display_name"),
                "owner_id": envelope.get("user_id"),
                "asset_symbol": fields.get("symbol") or fields.get("asset") or relation.get("asset_symbol"),
                "timeframe": fields.get("timeframe") or relation.get("timeframe"),
            })
            lineage[entity_type] = relation
    envelope["lineage"] = lineage
    target_asset = envelope["proposal_target"].get("asset")
    if target_asset:
        envelope["asset"] = str(target_asset).upper()
    changed = envelope["proposal_change"].get("changed_fields")
    if isinstance(changed, dict):
        envelope["changed_fields"] = dict(changed)
    payload = {key: value for key, value in envelope.items() if key != "envelope_hash"}
    envelope["envelope_hash"] = sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    state["resolved_action_envelope"] = envelope
    return state


class RuntimeContractConflictError(RuntimeError):
    pass


class RuntimeContractImmutableFieldError(ValueError):
    pass


class FinnRuntimeContract(BaseModel):
    """Safe terminal provenance for exactly one FINN run."""

    contract_version: str = FINN_RUNTIME_CONTRACT_VERSION
    run_id: str
    conversation_id: Optional[str] = None
    identity: Dict[str, Any] = Field(default_factory=dict)
    immutable_intent: Dict[str, Any] = Field(default_factory=dict)
    initial_operation_id: Optional[str] = None
    requested_mode: Optional[str] = None
    canonical_target: Optional[str] = None
    canonical_entity_target: Dict[str, Any] = Field(default_factory=dict)
    target_type: Optional[str] = None
    target_source: Optional[str] = None
    original_target_text: Optional[str] = None
    conversation_reference: Optional[str] = None
    conversation_reference_kind: Optional[str] = None
    loaded_state_revision: Optional[int] = None
    execution_requirements: Dict[str, Any] = Field(default_factory=dict)
    validation_result: Dict[str, Any] = Field(default_factory=dict)
    policy_result: Dict[str, Any] = Field(default_factory=dict)
    provider_result: Dict[str, Any] = Field(default_factory=dict)
    verifier_result: Dict[str, Any] = Field(default_factory=dict)
    final_operation_id: Optional[str] = None
    final_mode: Optional[str] = None
    operation_change_reason: Optional[str] = None
    terminal_response_type: Optional[str] = None
    terminal_status: Optional[str] = None
    proposal_lifecycle: Dict[str, Any] = Field(default_factory=dict)
    lineage_state_update: Dict[str, Any] = Field(default_factory=dict)
    timings_ms: Dict[str, float] = Field(default_factory=dict)
    total_ms: Optional[float] = None
    public_projection_version: str = FINN_PUBLIC_PROJECTION_VERSION
    public_projection_hash: Optional[str] = None

    class Config:
        extra = "forbid"

    def public_projection(self) -> Dict[str, Any]:
        """Return the only transport-visible contract projection.

        No raw provider payload, evidence body, user message, or tool result is
        included here. These values can safely accompany every poll and SSE
        event without creating artifact fan-out or leaking sensitive context.
        """
        operation_id = self.final_operation_id or self.initial_operation_id
        try:
            from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

            action_contract = FinnV2OperationRegistry().require_supported(str(operation_id))
            action_polarity = action_contract.action_polarity.value
            required_inputs = list(action_contract.required_inputs_for(dict(self.execution_requirements.get("supplied_inputs") or {})))
        except (ValueError, AttributeError):
            action_polarity = None
            required_inputs = []
        return {
            "version": self.public_projection_version,
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "initial_operation_id": self.initial_operation_id,
            "final_operation_id": self.final_operation_id,
            "action_polarity": action_polarity,
            "required_inputs": required_inputs,
            "requested_mode": self.requested_mode,
            "final_mode": self.final_mode,
            "operation_change_reason": self.operation_change_reason,
            "canonical_target": self.canonical_target,
            "canonical_entity_target": dict(self.canonical_entity_target),
            "target_type": self.target_type,
            "target_source": self.target_source,
            "conversation_reference": self.conversation_reference,
            "conversation_reference_kind": self.conversation_reference_kind,
            "validation": self.validation_result,
            "policy": self.policy_result,
            "provider": self.provider_result,
            "verifier": self.verifier_result,
            "lineage": self.lineage_state_update,
            "terminal_response_type": self.terminal_response_type,
            "terminal_status": self.terminal_status,
            "proposal_lifecycle": self.proposal_lifecycle,
            "timings_ms": self.timings_ms,
            "total_ms": self.total_ms,
        }

    def with_projection_hash(self) -> "FinnRuntimeContract":
        payload = self.public_projection()
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return self.copy(update={"public_projection_hash": sha256(encoded).hexdigest()})


def build_terminal_runtime_contract(
    *,
    run: Any,
    artifacts: Dict[str, Any],
    terminal_status: str,
    final_mode: Optional[str],
    terminal_response_type: str,
) -> FinnRuntimeContract:
    """Materialize one immutable terminal contract from persisted artifacts."""
    orchestrator = dict(artifacts.get("orchestrator_result") or {})
    tool_plan = dict(orchestrator.get("tool_plan") or {})
    plan = dict(tool_plan.get("request_plan") or {})
    reasoning = dict(artifacts.get("reasoning_result") or {})
    reasoning_result = dict(reasoning.get("result") or {})
    verifier = dict(artifacts.get("verifier_result") or {})
    validation = dict(artifacts.get("validation_result") or {})
    policy = dict(artifacts.get("policy_result") or {})
    operation_state = dict(plan.get("operation_state") or {})
    provenance = dict(reasoning_result.get("reasoning_provenance") or {})
    timings = {
        key: value for key, value in {
            "reasoning_provider": reasoning.get("latency_ms"),
        }.items() if isinstance(value, (int, float))
    }
    contract = FinnRuntimeContract(
        run_id=str(getattr(run, "id", "") or ""),
        conversation_id=getattr(run, "conversation_id", None),
        identity={"user_id": getattr(run, "user_id", None), "trace_id": getattr(run, "trace_id", None)},
        immutable_intent={
            "operation_id": plan.get("initial_operation_id") or plan.get("operation_id"),
            "requested_action": plan.get("requested_action"),
            "selector_source": plan.get("selector_source"),
            "selector_confidence": plan.get("selector_confidence"),
        },
        initial_operation_id=plan.get("initial_operation_id") or plan.get("operation_id"),
        requested_mode=orchestrator.get("interaction_mode") or plan.get("interaction_mode"),
        canonical_target=plan.get("target_asset"),
        target_type="asset" if plan.get("target_asset") else None,
        target_source=plan.get("target_asset_source"),
        original_target_text=plan.get("referenced_asset"),
        conversation_reference=plan.get("conversation_reference"),
        conversation_reference_kind=plan.get("conversation_reference_kind"),
        loaded_state_revision=operation_state.get("state_revision"),
        execution_requirements={
            "confirmation_required": bool(plan.get("confirmation_required")),
            "missing_inputs": list(plan.get("missing_information") or []),
        },
        validation_result={"integrity_status": validation.get("integrity_status"), "validation_id": validation.get("validation_id")},
        policy_result={"allowed": policy.get("allowed"), "policy_class": policy.get("policy_class"), "blocking_codes": policy.get("blocking_codes") or []},
        provider_result={
            "status": provenance.get("provider_status") or reasoning.get("status"),
            "parse_status": provenance.get("parse_status"),
            "validation_status": provenance.get("validation_status"),
            "response_id": provenance.get("provider_response_id"),
        },
        verifier_result={"passed": verifier.get("passed"), "action": verifier.get("action"), "reason_codes": verifier.get("reason_codes") or []},
        final_operation_id=plan.get("operation_id"),
        final_mode=final_mode,
        operation_change_reason=plan.get("operation_change_reason"),
        terminal_response_type=terminal_response_type,
        terminal_status=terminal_status,
        lineage_state_update={
            "reference_kind": plan.get("conversation_reference_kind"),
            "active_flow_operation_id": plan.get("active_flow_operation_id"),
            "clarification_state_transition": plan.get("clarification_state_transition"),
        },
        timings_ms=timings,
        total_ms=reasoning.get("latency_ms") if isinstance(reasoning.get("latency_ms"), (int, float)) else None,
    )
    return contract.with_projection_hash()


def new_runtime_contract_state(*, run: Any, contract_id: str) -> Dict[str, Any]:
    """Create authoritative persisted state before selector execution."""
    return {
        "contract_id": contract_id,
        "contract_version": RUNTIME_CONTRACT_VERSION,
        "identity": {
            "run_id": run.id,
            "conversation_id": run.conversation_id,
            "trace_id": run.trace_id,
            "user_id": run.user_id,
        },
        "immutable_intent": {"message": run.message},
        "initial_operation_id": None,
        "requested_mode": None,
        "canonical_target": None,
        "target_type": None,
        "target_source": None,
        "original_target_text": None,
        "conversation_reference": None,
        "conversation_reference_kind": None,
        "selector_provenance": {},
        # The registry remains the only schema authority. The contract stores
        # only its resolved identity and user-supplied values for this run.
        "action_contract": {},
        "supplied_inputs": {},
        "missing_inputs": [],
        "lineage_state": {},
        "guided_state": {},
        "setup_draft": {},
        "action_draft": {},
        "canonical_target_collection": {},
        "resolved_action_envelope": {},
        "final_operation_id": None,
        "final_mode": None,
        "operation_change_reason": None,
        "terminal_status": PENDING_STATUS,
        "terminal_response_type": None,
        # Workflow status is provenance for a proposal already created by the
        # registry-approved action contract. It deliberately contains no
        # action fields, confirmation token, or execution payload.
        "proposal_lifecycle": {},
        "dispatch": {},
        "terminal_response": {},
        "transition_log": [],
    }


def record_initial_intent(state: Dict[str, Any], *, operation_id: str, requested_mode: str) -> Dict[str, Any]:
    """Write the selector decision exactly once; idempotent replay is harmless."""
    state = dict(state)
    existing_operation = state.get("initial_operation_id")
    existing_mode = state.get("requested_mode")
    if existing_operation is not None and (existing_operation != operation_id or existing_mode != requested_mode):
        raise RuntimeContractImmutableFieldError("runtime_contract_initial_intent_is_immutable")
    state["initial_operation_id"] = operation_id
    state["requested_mode"] = requested_mode
    return state


def record_final_operation(
    state: Dict[str, Any],
    *,
    operation_id: str,
    mode: str,
    reason: Optional[str],
) -> Dict[str, Any]:
    """Persist the one registry-approved transition before execution begins.

    The selector's initial operation is immutable provenance. A resolver may
    narrow it only through the registry transition matrix, and every
    downstream reader then consumes this persisted final operation rather
    than an incidental RequestPlan field.
    """
    state = dict(state)
    initial_operation_id = str(state.get("initial_operation_id") or "")
    requested_mode = str(state.get("requested_mode") or "")
    if not initial_operation_id or not requested_mode:
        raise RuntimeContractImmutableFieldError("runtime_contract_initial_intent_missing")

    from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

    registry = FinnV2OperationRegistry()
    resolved_operation_id, resolved_reason = registry.resolve_transition(
        initial_operation_id=initial_operation_id,
        final_operation_id=operation_id,
        reason=reason,
    )
    contract = registry.require_supported(resolved_operation_id)
    if contract.mode != mode:
        raise RuntimeContractImmutableFieldError("runtime_contract_final_mode_contract_mismatch")

    existing_operation_id = state.get("final_operation_id")
    existing_mode = state.get("final_mode")
    existing_reason = state.get("operation_change_reason")
    proposed = (resolved_operation_id, mode, resolved_reason)
    existing = (existing_operation_id, existing_mode, existing_reason)
    if existing_operation_id is not None and existing != proposed:
        raise RuntimeContractImmutableFieldError("runtime_contract_final_operation_is_immutable")
    if existing_operation_id is None:
        state["final_operation_id"] = resolved_operation_id
        state["final_mode"] = mode
        state["operation_change_reason"] = resolved_reason
        state.setdefault("transition_log", []).append({
            "type": "operation_transition",
            "initial_operation_id": initial_operation_id,
            "final_operation_id": resolved_operation_id,
            "reason": resolved_reason,
        })
    return state


def record_selection(
    state: Dict[str, Any],
    *,
    canonical_target: Optional[str],
    target_source: Optional[str],
    original_target_text: Optional[str],
    target_type: Optional[str],
    conversation_reference: Optional[str],
    conversation_reference_kind: Optional[str],
    selector_provenance: Optional[Dict[str, Any]] = None,
    supplied_inputs: Optional[Dict[str, Any]] = None,
    canonical_entity_target: Optional[Dict[str, Any]] = None,
    canonical_target_collection: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Persist selection plus contract-derived inputs before tools run."""
    state = dict(state)
    for field, value in {
        "canonical_target": canonical_target,
        "target_source": target_source,
        "original_target_text": original_target_text,
        "target_type": target_type,
    }.items():
        existing = state.get(field)
        if existing is not None and existing != value:
            raise RuntimeContractImmutableFieldError(f"runtime_contract_{field}_is_immutable")
        if existing is None:
            state[field] = value
    state["conversation_reference"] = conversation_reference
    state["conversation_reference_kind"] = conversation_reference_kind
    state["selector_provenance"] = dict(selector_provenance or {})
    state["canonical_entity_target"] = dict(canonical_entity_target or {})
    state["canonical_target_collection"] = dict(canonical_target_collection or {})
    operation_id = str(state.get("final_operation_id") or state.get("initial_operation_id") or "")
    if not operation_id:
        raise RuntimeContractImmutableFieldError("runtime_contract_initial_intent_missing")
    # Do not duplicate action schemas in runtime state. The registry defines
    # required fields; the runtime records only values supplied for this run
    # and the deterministic difference the next turn must fill.
    from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

    action_contract = FinnV2OperationRegistry().get(operation_id)
    accepted_inputs = set(action_contract.input_fields)
    supplied = {
        field: value
        for field, value in dict(supplied_inputs or {}).items()
        if field in accepted_inputs
        and value is not None
        and (not isinstance(value, str) or bool(value.strip()))
    }
    state["action_contract"] = {
        "operation_id": action_contract.operation_id,
        "version": action_contract.version,
    }
    state["supplied_inputs"] = supplied
    state["missing_inputs"] = [
        field
        for field in action_contract.required_inputs_for(supplied)
        if field not in supplied
    ]
    return refresh_resolved_action_envelope(state)


def record_contextual_inputs(state: Dict[str, Any], *, supplied_inputs: Dict[str, Any]) -> Dict[str, Any]:
    """Fill only registry-authorized identifiers from this run's evidence.

    A user may omit the identifier for their active setup, strategy, or bot.
    The registry explicitly declares which required slot may be sourced from
    the user-scoped tool evidence collected for this run.  This transition
    never replaces an explicit input and recomputes missing slots from the
    same action contract that governs confirmation and execution.
    """
    state = dict(state)
    operation_id = str(state.get("final_operation_id") or state.get("initial_operation_id") or "")
    if not operation_id:
        raise RuntimeContractImmutableFieldError("runtime_contract_initial_intent_missing")

    from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

    action_contract = FinnV2OperationRegistry().require_supported(operation_id)
    allowed = set(action_contract.contextual_reference_inputs)
    if not allowed:
        return state
    collected = dict(state.get("supplied_inputs") or {})
    hydrated: list[str] = []
    for field in allowed:
        value = supplied_inputs.get(field)
        if field in collected or value is None or (isinstance(value, str) and not value.strip()):
            continue
        collected[field] = value
        hydrated.append(field)
    if not hydrated:
        return state
    state["supplied_inputs"] = collected
    state["missing_inputs"] = [
        field for field in action_contract.required_inputs_for(collected)
        if field not in collected or collected[field] is None or (isinstance(collected[field], str) and not collected[field].strip())
    ]
    state.setdefault("transition_log", []).append(
        {
            "type": "contextual_input_hydration",
            "operation_id": action_contract.operation_id,
            "fields": sorted(hydrated),
            "source": "current_run_user_scoped_evidence",
        }
    )
    return refresh_resolved_action_envelope(state)


def record_setup_draft(state: Dict[str, Any], *, guided_state: Dict[str, Any]) -> Dict[str, Any]:
    """Persist a safe create-setup draft before tools or reasoning can run."""
    state = dict(state)
    operation_id = str(state.get("final_operation_id") or state.get("initial_operation_id") or "")
    if operation_id != "create_setup":
        return state
    guided = dict(guided_state or {})
    supplied = dict(guided.get("collected_inputs") or state.get("supplied_inputs") or {})
    missing = list(guided.get("missing_required_inputs") or state.get("missing_inputs") or [])
    state["guided_state"] = guided
    state["setup_draft"] = {
        "operation_id": "create_setup",
        "draft_status": ("cancelled" if guided.get("status") == "cancelled"
                         else "complete" if not missing else "collecting"),
        "supplied_inputs": supplied,
        "missing_inputs": missing,
        "requested_slot": guided.get("next_missing_input"),
        "field_sources": dict(guided.get("input_sources") or {}),
        "conversation_id": (state.get("identity") or {}).get("conversation_id"),
        "run_id": (state.get("identity") or {}).get("run_id"),
        "draft_revision": guided.get("state_revision"),
    }
    state.setdefault("transition_log", []).append(
        {"type": "setup_draft", "status": state["setup_draft"]["draft_status"]}
    )
    return state


def record_guided_draft(state: Dict[str, Any], *, guided_state: Dict[str, Any]) -> Dict[str, Any]:
    """Persist guided action state in the authoritative run contract."""
    state = dict(state)
    operation_id = str(state.get("final_operation_id") or state.get("initial_operation_id") or "")
    if operation_id not in {
        "save_trader_profile",
        "create_setup",
        "update_setup",
        "delete_setup",
        "create_strategy",
        "update_strategy",
        "delete_strategy",
        "create_bot",
        "create_manual_trade_plan",
        "update_bot",
        "deactivate_bot",
        "delete_bot",
        "watchlist_add",
        "watchlist_remove",
        "create_indicator_configuration",
        "update_indicator_configuration",
        "delete_indicator_configuration",
    }:
        return state
    guided = dict(guided_state or {})
    state["guided_state"] = guided
    if operation_id == "create_setup":
        return refresh_resolved_action_envelope(record_setup_draft(state, guided_state=guided))
    supplied = dict(guided.get("collected_inputs") or state.get("supplied_inputs") or {})
    missing = list(guided.get("missing_required_inputs") or state.get("missing_inputs") or [])
    state["action_draft"] = {
        "operation_id": operation_id,
        "draft_status": ("cancelled" if guided.get("status") == "cancelled"
                         else "complete" if not missing else "collecting"),
        "supplied_inputs": supplied,
        "missing_inputs": missing,
        "requested_slot": guided.get("next_missing_input"),
        "field_sources": dict(guided.get("input_sources") or {}),
        "conversation_id": (state.get("identity") or {}).get("conversation_id"),
        "run_id": (state.get("identity") or {}).get("run_id"),
        "draft_revision": guided.get("state_revision"),
        "setup_options": list(guided.get("setup_options") or []) if operation_id == "create_manual_trade_plan" else [],
    }
    state.setdefault("transition_log", []).append(
        {"type": "action_draft", "operation_id": operation_id, "status": state["action_draft"]["draft_status"]}
    )
    return refresh_resolved_action_envelope(state)


def record_conversation_state(
    state: Dict[str, Any], *, lineage_state: Dict[str, Any], guided_state: Dict[str, Any]
) -> Dict[str, Any]:
    """Persist typed, safe continuation state for the next contract run."""
    state = dict(state)
    state["lineage_state"] = dict(lineage_state or {})
    state["guided_state"] = dict(guided_state or {})
    return state


def record_proposal_lifecycle(
    state: Dict[str, Any],
    *,
    proposal_id: str,
    operation_id: str,
    payload_hash: str,
    event: str,
    execution_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record safe proposal workflow provenance without defining action fields.

    The operation and payload identity must remain bound to the proposal that
    the action contract already approved. Confirmation and execution only add
    lifecycle facts; they cannot change an operation, target, or payload.
    """
    if event not in _WORKFLOW_EVENTS:
        raise RuntimeContractImmutableFieldError("runtime_contract_unknown_workflow_event")
    state = dict(state)
    lifecycle = dict(state.get("proposal_lifecycle") or {})
    expected = {
        "proposal_id": proposal_id,
        "operation_id": operation_id,
        "payload_hash": payload_hash,
    }
    for field, value in expected.items():
        existing = lifecycle.get(field)
        if existing is not None and existing != value:
            raise RuntimeContractImmutableFieldError(f"runtime_contract_proposal_{field}_is_immutable")
        lifecycle[field] = value

    status_by_event = {
        "draft_created": "draft",
        "confirmation_issued": "confirming",
        "confirmed": "confirming",
        "execution_started": "executing",
        "execution_blocked": "blocked",
        "execution_succeeded": "succeeded",
        "execution_failed": "failed",
        "cancelled": "cancelled",
    }
    status = status_by_event[event]
    previous_status = lifecycle.get("status")
    terminal_statuses = {"blocked", "succeeded", "failed", "cancelled"}
    if previous_status in terminal_statuses and previous_status != status:
        raise RuntimeContractImmutableFieldError("runtime_contract_proposal_status_is_terminal")
    lifecycle["status"] = status
    if execution_id:
        existing_execution_id = lifecycle.get("execution_id")
        if existing_execution_id is not None and existing_execution_id != execution_id:
            raise RuntimeContractImmutableFieldError("runtime_contract_execution_id_is_immutable")
        lifecycle["execution_id"] = execution_id
    state["proposal_lifecycle"] = lifecycle
    if event == "draft_created" and (state.get("resolved_action_envelope") or {}).get("proposal_status") != "sealed":
        state = refresh_resolved_action_envelope(state, sealed=True)
    if status in terminal_statuses:
        response = dict(state.get("terminal_response") or {})
        response["proposal_id"] = None
        response["confirmation_required"] = False
        response["suggested_actions"] = []
        if status == "cancelled":
            response["content"] = "Voorstel geannuleerd. Er is niets gewijzigd."
            response["direct_answer"] = response["content"]
        elif status == "failed":
            response["content"] = "Dat lukte niet. Ik heb niets gewijzigd."
            response["direct_answer"] = response["content"]
        elif status == "succeeded":
            action_result = dict(state.get("action_result") or {})
            entity_label = {
                "setup": "Setup",
                "strategy": "Strategie",
                "bot": "Paper-bot",
            }.get(str(action_result.get("entity_type") or ""), "Actie")
            name = str(action_result.get("canonical_name") or "").strip()
            operation = str(action_result.get("operation_id") or operation_id)
            verb = "verwijderd" if operation.startswith("delete_") else "bijgewerkt" if operation.startswith("update_") or operation == "deactivate_bot" else "opgeslagen"
            response["content"] = f"{entity_label} ‘{name}’ is {verb}." if name else f"{entity_label} is {verb}."
            response["direct_answer"] = response["content"]
        state["terminal_response"] = response
    state.setdefault("transition_log", []).append({
        "type": "proposal_lifecycle",
        "event": event,
        "proposal_id": proposal_id,
        "status": status,
    })
    return state


def record_action_result(state: Dict[str, Any], *, action_result: Dict[str, Any]) -> Dict[str, Any]:
    """Persist the canonical result of a confirmed action on its run contract."""
    state = dict(state)
    # Adapter results can contain native PostgreSQL values such as Decimal and
    # datetime. Normalize once at the runtime-contract boundary so every
    # projection, lineage reference, and JSONB revision uses the same safe
    # representation.
    action_result = _json_safe(dict(action_result))
    action_result.setdefault("revision", int(state.get("contract_revision") or 0) + 1)
    state["action_result"] = action_result
    envelope = dict(state.get("resolved_action_envelope") or {})
    if envelope:
        envelope["postcondition"] = dict(action_result)
        envelope["proposal_status"] = "executed"
        entity_type = str(action_result.get("entity_type") or "").strip()
        if entity_type in {"setup", "strategy", "bot"}:
            canonical_entity = dict(action_result.get("canonical_entity") or {})
            lineage = dict(envelope.get("lineage") or {})
            lineage[entity_type] = {
                "entity_id": action_result.get("entity_id") or canonical_entity.get("id"),
                "display_name": action_result.get("canonical_name") or canonical_entity.get("name"),
                "owner_id": action_result.get("owner_user_id") or envelope.get("user_id"),
                "asset_symbol": canonical_entity.get("symbol") or envelope.get("asset"),
                "timeframe": canonical_entity.get("timeframe"),
            }
            parent_type = str(action_result.get("parent_entity_type") or "").strip()
            parent_id = action_result.get("parent_entity_id")
            if parent_type in {"setup", "strategy", "bot"} and parent_id is not None:
                parent = dict(lineage.get(parent_type) or {})
                parent["entity_id"] = parent_id
                lineage[parent_type] = parent
            envelope["lineage"] = lineage
        payload = {key: value for key, value in envelope.items() if key != "envelope_hash"}
        envelope["envelope_hash"] = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        state["resolved_action_envelope"] = envelope
    # The postcondition, not selector context or frontend state, owns the next
    # demonstrative reference in this conversation. Failed/cancelled actions
    # never reach this transition. Deletes explicitly terminalize the target.
    if action_result.get("result_status") == "succeeded":
        entity_type = str(action_result.get("entity_type") or "").strip()
        operation_id = str(action_result.get("operation_id") or "").strip()
        canonical_entity = dict(action_result.get("canonical_entity") or {})
        entity_id = action_result.get("entity_id") or canonical_entity.get("id")
        current_target = dict(state.get("canonical_entity_target") or {})
        if operation_id.startswith("delete_"):
            if (
                current_target.get("entity_type") == entity_type
                and str(current_target.get("entity_id") or "") == str(entity_id or "")
            ):
                state["canonical_entity_target"] = {}
        elif entity_type in {"setup", "strategy", "bot"} and entity_id is not None:
            state["canonical_entity_target"] = {
                "entity_type": entity_type,
                "entity_id": entity_id,
                "display_name": action_result.get("canonical_name") or canonical_entity.get("name"),
                "owner_id": action_result.get("owner_user_id") or (state.get("identity") or {}).get("user_id"),
                "asset_symbol": canonical_entity.get("symbol"),
                "relation": {
                    key: value
                    for key, value in {
                        "setup_id": canonical_entity.get("setup_id"),
                        "strategy_id": canonical_entity.get("strategy_id"),
                        "bot_id": canonical_entity.get("bot_id"),
                        "parent_entity_type": action_result.get("parent_entity_type"),
                        "parent_entity_id": action_result.get("parent_entity_id"),
                        "timeframe": canonical_entity.get("timeframe"),
                    }.items()
                    if value is not None
                },
                "source": "verified_action_result",
                "resolution_status": "resolved",
                "revision": action_result["revision"],
            }
        state["lineage_state"] = {
            **dict(state.get("lineage_state") or {}),
            "active_conversation_target": dict(state.get("canonical_entity_target") or {}),
            "last_action_result": action_result,
        }
    state.setdefault("transition_log", []).append({"type": "action_result", "operation_id": action_result.get("operation_id")})
    return state


def terminal_projection(
    state: Dict[str, Any],
    *,
    status: str,
    mode: Optional[str],
    response: Optional[Dict[str, Any]],
    error_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Return the sole public terminal read model for a persisted contract."""
    operation_id = state.get("final_operation_id") or state.get("initial_operation_id")
    try:
        from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

        action_contract = FinnV2OperationRegistry().require_supported(str(operation_id))
        action_polarity = action_contract.action_polarity.value
        required_inputs = list(action_contract.required_inputs_for(dict(state.get("supplied_inputs") or {})))
    except (ValueError, AttributeError):
        # Historical projections remain readable; new runs always resolve
        # their polarity from the canonical registry before persistence.
        action_polarity = None
        required_inputs = []
    identity = dict(state.get("identity") or {})
    timings_ms: Dict[str, int] = {}
    timestamps = dict(state.get("phase_timestamps") or {})
    try:
        created_at = datetime.fromisoformat(str(timestamps["created_at"]).replace("Z", "+00:00"))
        terminal_at = datetime.fromisoformat(str(timestamps["terminal_at"]).replace("Z", "+00:00"))
        timings_ms["total"] = max(0, int((terminal_at - created_at).total_seconds() * 1000))
        previous_at = created_at
        for phase in (
            "dispatch_published", "dispatch_claimed", "queued", "collecting",
            "planned", "context_loaded", "selector_started", "selector_completed",
            "selection_persisted", "fast_path_completed", "reasoning", "verifying",
        ):
            if phase not in timestamps:
                continue
            current_at = datetime.fromisoformat(str(timestamps[phase]).replace("Z", "+00:00"))
            timings_ms[f"until_{phase}"] = max(0, int((current_at - previous_at).total_seconds() * 1000))
            previous_at = current_at
        timings_ms["terminal_persist"] = max(0, int((terminal_at - previous_at).total_seconds() * 1000))
    except (KeyError, TypeError, ValueError):
        # Historical projections remain readable without invented timings.
        timings_ms = {}
    projected_missing = list(state.get("missing_inputs") or [])
    action_draft = dict(state.get("action_draft") or {})
    if (status == "clarification_required"
            and action_draft.get("operation_id") == operation_id
            and action_draft.get("draft_status") == "collecting"):
        supplied = dict(state.get("supplied_inputs") or {})
        for field in action_draft.get("missing_inputs") or []:
            value = supplied.get(field)
            if (field not in projected_missing
                    and (value is None or value == "" or value == [] or value == {})):
                projected_missing.append(field)
    return {
        "version": FINN_PUBLIC_PROJECTION_VERSION,
        "projection_version": RUNTIME_CONTRACT_VERSION,
        "contract_id": state.get("contract_id"),
        "contract_revision": state.get("contract_revision"),
        "run_id": identity.get("run_id"),
        "conversation_id": identity.get("conversation_id"),
        "trace_id": identity.get("trace_id"),
        "initial_operation_id": state.get("initial_operation_id"),
        "final_operation_id": operation_id,
        "immediate_bot_pair_guard_reason": (
            (state.get("selector_provenance") or {}).get("immediate_bot_pair_guard_reason")
            if (state.get("selector_provenance") or {}).get("immediate_bot_pair_guard_reason") in {
                "accepted", "no_direct_reference", "invalid_parent_lineage", "asset_mismatch",
                "alternate_target_marker", "negated_reference", "historical_target",
                "dated_target", "other_owner_marker", "safety_or_relation_marker",
                "owner_lookup_failed", "competing_named_entity", "unmatched_explicit_name",
                "unsupported_utterance",
            } else None
        ),
        "action_polarity": action_polarity,
        "required_inputs": required_inputs,
        "requested_mode": state.get("requested_mode"),
        "final_mode": mode or state.get("final_mode") or state.get("requested_mode"),
        "operation_change_reason": state.get("operation_change_reason"),
        "canonical_target": state.get("canonical_target"),
        "canonical_entity_target": dict(state.get("canonical_entity_target") or {}),
        "canonical_target_collection": dict(state.get("canonical_target_collection") or {}),
        "target_source": state.get("target_source"),
        "conversation_reference": state.get("conversation_reference"),
        "conversation_reference_kind": state.get("conversation_reference_kind"),
        "supplied_inputs": dict(state.get("supplied_inputs") or {}),
        "missing_inputs": projected_missing,
        "clarification": {
            "question": (state.get("responses_clarification") or {}).get("question"),
            "reason": (state.get("responses_clarification") or {}).get("reason"),
            "choices": list((state.get("responses_clarification") or {}).get("choices") or []),
        } if status == "clarification_required" and state.get("responses_clarification") else None,
        "setup_draft": dict(state.get("setup_draft") or {}),
        "action_draft": dict(state.get("action_draft") or {}),
        "terminal_status": status,
        "terminal_response_type": state.get("terminal_response_type") or ("failure" if status == "failed" else "response"),
        "proposal_lifecycle": dict(state.get("proposal_lifecycle") or {}),
        "action_result": dict(state.get("action_result") or {}),
        "resolved_action_envelope": dict(state.get("resolved_action_envelope") or {}),
        "dispatch_id": (state.get("dispatch") or {}).get("dispatch_id"),
        "dispatch_count": (state.get("dispatch") or {}).get("dispatch_count"),
        "attempt_count": (state.get("dispatch") or {}).get("attempt_count"),
        "timings_ms": timings_ms,
        "error_code": error_code,
        "terminal_reason": state.get("terminal_reason") or error_code,
        "response": dict(response or {}),
    }
