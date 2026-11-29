"""Canonical FINN V2 operation contracts.

This module deliberately owns the operation decisions that used to be spread
across request analysis, domain requirements, planning and policy.  Runtime
services may consume a contract but must not add scopes, tools or write rules.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Mapping, Optional

from backend.domain.finn_v2_contract import INFORMATION_SCOPE_ORDER
from backend.domain.finn_v2_tools import FINN_V2_TOOL_ORDER


# This is the sole scope-to-tool binding used while materializing contracts.
# Runtime services consume the persisted bindings on the resolved contract.
_SCOPE_TOOL_BINDINGS = {
    "profile": "read_profile",
    "preferences": "read_user_preferences",
    "active_asset": "read_active_asset",
    "watchlist": "read_watchlist",
    "scores": "read_asset_scores",
    "portfolio": "read_portfolio",
    "indicator_configuration": "read_indicator_configuration",
    "market_snapshot": "read_market_snapshot",
    "macro_snapshot": "read_macro_snapshot",
    "technical_snapshot": "read_technical_snapshot",
    "active_setup": "read_active_setup",
    "linked_strategy": "read_linked_strategy",
    "linked_bot": "read_linked_bot",
    "bot_status": "read_bot_status",
    "latest_report": "read_latest_report",
    "review_history": "read_review_history",
}

# Response fields are deliberately separate from evidence scopes.  A contract
# can require a graph answer to visibly name its resolved entities without
# turning those presentation requirements into additional tool requirements.
_RESPONSE_FIELDS = frozenset(
    {
        "asset",
        "indicator_configuration",
        "configured_count",
        "indicator_names",
        "setup",
        "timeframe",
        "strategy",
        "bot",
        "bot_status",
        "observation",
        "evidence",
        "next_step",
    }
)

# Model tool schemas are a projection of these registry-owned input types.
# Tool exposure reads these types from the same action contracts; it does not
# define an independent set of required fields or execution rules.
_MODEL_TOOL_INPUT_TYPES: dict[str, tuple[tuple[str, str], ...]] = {
    "save_trader_profile": (("profile_fields", "object"),),
    "select_asset": (("asset", "string"),),
    "watchlist_add": (("asset", "string"), ("quote_currency", "string")),
    "watchlist_remove": (("asset", "string"), ("quote_currency", "string"), ("legacy_market_only", "boolean")),
    "create_manual_trade_plan": (
        ("asset", "string"), ("quote_currency", "string"),
        ("direction", "string"), ("entry_type", "string"),
        ("entry_price", "number"), ("quantity", "number"),
        ("stop_loss", "number"), ("targets", "array"),
        ("proposal_mode", "string"), ("risk_budget_quote", "number"),
    ),
    "create_setup": (
        ("setup_type", "string"), ("timeframe", "string"), ("name", "string"),
        ("symbol", "string"), ("quote_currency", "string"),
        ("plan_scope", "string"), ("min_investment", "number"),
        ("min_benchmark_score", "number"), ("max_benchmark_score", "number"),
        ("dca_frequency", "string"), ("dca_trigger_mode", "string"), ("dca_day", "string"),
        ("dca_month_day", "integer"),
        ("dca_amount_mode", "string"), ("base_amount", "number"),
        ("score_source", "string"), ("low_threshold", "number"),
        ("high_threshold", "number"), ("low_score_percent", "number"),
        ("mid_score_percent", "number"), ("high_score_percent", "number"),
        ("benchmark_zone_percents", "array"),
        ("entry_signal", "object"), ("execution_mode", "string"),
        ("entry", "number"), ("stop_loss", "number"),
        ("targets", "array"), ("risk_profile", "string"),
        ("price_currency", "string"),
    ),
    "update_setup": (("setup_id", "integer"), ("changed_fields", "object")),
    "delete_setup": (("setup_id", "integer"),),
    "create_strategy": (
        ("setup_id", "integer"), ("name", "string"),
        ("execution_mode", "string"), ("base_amount", "number"),
        ("entry", "number"), ("stop_loss", "number"),
        ("targets", "array"), ("price_currency", "string"), ("risk_profile", "string"),
        ("symbol", "string"), ("timeframe", "string"),
        ("setup_type", "string"), ("dca_amount_mode", "string"),
        ("score_source", "string"), ("low_threshold", "number"),
        ("high_threshold", "number"), ("low_score_percent", "number"),
        ("mid_score_percent", "number"), ("high_score_percent", "number"),
        ("benchmark_zone_percents", "array"),
        ("entry_signal", "object"),
    ),
    "update_strategy": (("strategy_id", "integer"), ("changed_fields", "object")),
    "delete_strategy": (("strategy_id", "integer"),),
    "create_indicator_configuration": (
        ("asset", "string"), ("category", "string"), ("indicator", "string"),
    ),
    "update_indicator_configuration": (
        ("asset", "string"), ("category", "string"),
        ("indicator", "string"), ("changed_fields", "object"),
        ("quote_currency", "string"),
    ),
    "delete_indicator_configuration": (
        ("asset", "string"), ("category", "string"), ("indicator", "string"),
    ),
    "create_bot": (
        ("strategy_id", "integer"), ("name", "string"), ("budget_total_eur", "number"),
        ("paper_initial_cash_eur", "number"),
    ),
    "update_bot": (("bot_id", "integer"), ("changed_fields", "object")),
    "deactivate_bot": (("bot_id", "integer"),),
    "delete_bot": (("bot_id", "integer"),),
    "activate_paper_bot": (("bot_id", "integer"),),
}


class FinnV2OperationContractError(ValueError):
    code = "finn_v2_operation_contract_invalid"


class FinnV2OperationUnavailableError(FinnV2OperationContractError):
    code = "finn_v2_operation_not_supported"


class ActionPolarity(str, Enum):
    """The one stable action meaning emitted by a resolved FINN contract."""

    READ = "read"
    EVALUATE = "evaluate"
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    ADD = "add"
    REMOVE = "remove"
    ACTIVATE = "activate"
    CONFIRM = "confirm"
    EXECUTE = "execute"
    CLARIFY = "clarify"


class OperationChangeReason(str, Enum):
    """Fail-closed reasons for a runtime operation transition."""

    GUIDED_OPERATION_CANCELLED = "guided_operation_cancelled"
    LINEAGE_NOT_AVAILABLE = "lineage_not_available"
    REGISTRY_CONTRACT_UNAVAILABLE = "registry_contract_unavailable"
    CLASSIFICATION_VALIDATION = "classification_validation"
    LINEAGE_CONTRACT_WITHOUT_CONTEXT = "lineage_contract_without_context"
    REGISTRY_CONTRACT_RESOLUTION = "registry_contract_resolution"


_MODE_DEFAULT_POLARITIES = {
    "CAPABILITY": ActionPolarity.READ,
    "READ": ActionPolarity.READ,
    "EVALUATE": ActionPolarity.EVALUATE,
    "CREATE_PROPOSAL": ActionPolarity.CREATE,
    "ACTION_PROPOSAL": ActionPolarity.CREATE,
    "CLARIFICATION": ActionPolarity.CLARIFY,
    "CONFIRMATION": ActionPolarity.CONFIRM,
    "EXECUTION": ActionPolarity.EXECUTE,
    "UNAVAILABLE": ActionPolarity.READ,
}


@dataclass(frozen=True)
class OperationContract:
    operation_id: str
    version: str
    domain: str
    mode: str
    aliases: tuple[str, ...]
    semantic_description: str = ""
    # Selection metadata belongs to the same immutable contract as scopes and
    # policy. The request selector may rank candidates with it, but cannot use
    # it to invent a mode, tool or operation outside this manifest.
    positive_examples: tuple[str, ...] = ()
    negative_examples: tuple[str, ...] = ()
    required_discourse_acts: tuple[str, ...] = ()
    required_entities: tuple[str, ...] = ()
    any_entities: tuple[str, ...] = ()
    selection_focus_entities: tuple[str, ...] = ()
    # This is the canonical lifecycle polarity, not a list of surface verbs.
    # The selector and validators may accept grammatical variants below, but
    # every downstream consumer receives exactly this registry-owned value.
    action_polarity: ActionPolarity | None = None
    allowed_action_polarities: tuple[str, ...] = ()
    selection_required_terms: tuple[str, ...] = ()
    requires_verified_context: bool = False
    # Some high-risk actions may reuse one typed identifier from verified
    # lineage. This is deliberately narrower than a general conversation
    # reference: only registry-declared inputs may be projected this way.
    contextual_reference_inputs: tuple[str, ...] = ()
    ambiguity_rule: str = "clarify"
    selection_priority: int = 0
    required_inputs: tuple[str, ...] = ()
    optional_inputs: tuple[str, ...] = ()
    server_resolved_inputs: tuple[str, ...] = ()
    # Types for model-visible action inputs live on this immutable contract.
    # The Responses surface derives its JSON schema here, never from a
    # second tool-specific field catalog.
    input_json_types: tuple[tuple[str, str], ...] = ()
    input_allowed_values: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # A contract can expose an input only when another typed slot makes it
    # applicable. This keeps downstream service requirements in the same
    # registry-owned schema instead of discovering them during execution.
    # Each item is (input_name, dependency_field, dependency_value).
    conditional_required_inputs: tuple[tuple[str, str, str], ...] = ()
    required_scopes: tuple[str, ...] = ()
    optional_scopes: tuple[str, ...] = ()
    # Evidence coverage is registry-owned. A partial evaluation may support a
    # narrower factual dimension without authorizing the full assessment.
    evidence_dimensions: tuple[tuple[str, tuple[str, ...]], ...] = ()
    scope_tool_bindings: tuple[tuple[str, str], ...] = ()
    model_policy: str = "never"  # never | optional | required
    # Context policy is part of the immutable operation contract.  It keeps
    # HTTP entrypoints from guessing whether a request needs user state.
    context_policy: str = "contract_scoped"  # minimal | contract_scoped
    response_strategy: str = "deterministic_structured_summary"
    policy_class: str = "read"
    proposal_type: Optional[str] = None
    confirmation_required: bool = False
    execution_adapter: Optional[str] = None
    idempotency_rule: Optional[str] = None
    postcondition: Optional[str] = None
    verifier_rules: tuple[str, ...] = ("grounded", "mode_pure")
    # These are semantic response fields, not additional evidence scopes.
    # They prevent a graph response from silently omitting an entity that was
    # successfully collected and verified.
    required_response_fields: tuple[str, ...] = ()
    allowed_terminal_outcomes: tuple[str, ...] = ("completed", "clarification_required", "unavailable")
    supported: bool = True
    capability_gap: Optional[str] = None

    def __post_init__(self) -> None:
        # Bindings are materialized on the immutable contract so downstream
        # services consume one resolved scope-to-tool map, never a local mode map.
        if not self.scope_tool_bindings:
            object.__setattr__(
                self,
                "scope_tool_bindings",
                tuple(
                    (scope, _SCOPE_TOOL_BINDINGS[scope])
                    for scope in self.required_scopes
                    if scope != "capability"
                ),
            )
        if self.mode not in {
            "CAPABILITY", "READ", "EVALUATE", "CREATE_PROPOSAL", "ACTION_PROPOSAL",
            "CLARIFICATION", "CONFIRMATION", "EXECUTION", "UNAVAILABLE",
        }:
            raise FinnV2OperationContractError(f"invalid_mode:{self.operation_id}:{self.mode}")
        if self.action_polarity is None:
            object.__setattr__(self, "action_polarity", _MODE_DEFAULT_POLARITIES[self.mode])
        elif not isinstance(self.action_polarity, ActionPolarity):
            try:
                object.__setattr__(self, "action_polarity", ActionPolarity(self.action_polarity))
            except ValueError as exc:
                raise FinnV2OperationContractError(
                    f"invalid_action_polarity:{self.operation_id}:{self.action_polarity}"
                ) from exc
        if set(self.required_scopes).intersection(self.optional_scopes):
            raise FinnV2OperationContractError(f"scope_overlap:{self.operation_id}")
        if set(self.required_inputs).intersection(self.optional_inputs):
            raise FinnV2OperationContractError(f"input_overlap:{self.operation_id}")
        if set(self.server_resolved_inputs).difference(self.optional_inputs):
            raise FinnV2OperationContractError(f"server_resolved_input_not_optional:{self.operation_id}")
        typed_fields = dict(self.input_json_types)
        if len(typed_fields) != len(self.input_json_types):
            raise FinnV2OperationContractError(f"duplicate_input_json_type:{self.operation_id}")
        if set(typed_fields).difference(self.input_fields):
            raise FinnV2OperationContractError(f"undeclared_input_json_type:{self.operation_id}")
        if any(value not in {"string", "number", "integer", "boolean", "object", "array"} for value in typed_fields.values()):
            raise FinnV2OperationContractError(f"invalid_input_json_type:{self.operation_id}")
        allowed_values = dict(self.input_allowed_values)
        if len(allowed_values) != len(self.input_allowed_values) or set(allowed_values).difference(self.input_fields):
            raise FinnV2OperationContractError(f"invalid_input_allowed_values:{self.operation_id}")
        if any(not values or (typed_fields and typed_fields.get(field) != "string")
               for field, values in allowed_values.items()):
            raise FinnV2OperationContractError(f"invalid_input_allowed_values:{self.operation_id}")
        declared_inputs = set(self.required_inputs).union(self.optional_inputs)
        for field, dependency, expected in self.conditional_required_inputs:
            if not field or not dependency or not expected:
                raise FinnV2OperationContractError(f"conditional_input_invalid:{self.operation_id}")
            if field in declared_inputs or dependency not in declared_inputs:
                raise FinnV2OperationContractError(
                    f"conditional_input_not_declared:{self.operation_id}:{field}:{dependency}"
                )
            # Conditional requirements may form an ordered dependency chain,
            # such as DCA frequency -> weekday. Each newly declared slot is
            # available to the following condition, but cycles remain invalid.
            declared_inputs.add(field)
        undeclared_contextual_inputs = set(self.contextual_reference_inputs).difference(self.required_inputs)
        if undeclared_contextual_inputs:
            raise FinnV2OperationContractError(
                f"contextual_input_not_required:{self.operation_id}:{sorted(undeclared_contextual_inputs)}"
            )
        unknown = set(self.required_scopes + self.optional_scopes).difference(INFORMATION_SCOPE_ORDER)
        if unknown:
            raise FinnV2OperationContractError(f"unknown_scope:{self.operation_id}:{sorted(unknown)}")
        if self.evidence_dimensions:
            names = [name for name, _ in self.evidence_dimensions]
            if self.mode != "EVALUATE" or len(names) != len(set(names)) or any(not name for name in names):
                raise FinnV2OperationContractError(f"invalid_evidence_dimensions:{self.operation_id}")
            if any(not scopes or set(scopes).difference(self.required_scopes + self.optional_scopes)
                   for _, scopes in self.evidence_dimensions):
                raise FinnV2OperationContractError(f"invalid_evidence_dimension_scopes:{self.operation_id}")
        unknown_response_fields = set(self.required_response_fields).difference(_RESPONSE_FIELDS)
        if unknown_response_fields:
            raise FinnV2OperationContractError(
                f"unknown_response_field:{self.operation_id}:{sorted(unknown_response_fields)}"
            )
        if self.model_policy not in {"never", "optional", "required"}:
            raise FinnV2OperationContractError(f"invalid_model_policy:{self.operation_id}")
        if self.context_policy not in {"minimal", "contract_scoped"}:
            raise FinnV2OperationContractError(f"invalid_context_policy:{self.operation_id}")
        write = self.mode in {"CREATE_PROPOSAL", "ACTION_PROPOSAL", "CONFIRMATION", "EXECUTION"}
        if write and self.supported and (not self.proposal_type or not self.confirmation_required):
            raise FinnV2OperationContractError(f"write_contract_incomplete:{self.operation_id}")
        if (
            write
            and self.supported
            and self.mode in {"CREATE_PROPOSAL", "ACTION_PROPOSAL"}
            and self.response_strategy not in {"proposal_draft", "policy_denial"}
        ):
            raise FinnV2OperationContractError(f"write_contract_requires_proposal_draft:{self.operation_id}")
        if self.execution_adapter and not self.idempotency_rule:
            raise FinnV2OperationContractError(f"adapter_without_idempotency:{self.operation_id}")
        bindings = dict(self.scope_tool_bindings)
        if len(bindings) != len(self.scope_tool_bindings):
            raise FinnV2OperationContractError(f"duplicate_scope_binding:{self.operation_id}")
        missing_bindings = set(self.required_scopes).difference({"capability"}, bindings)
        if missing_bindings:
            raise FinnV2OperationContractError(f"missing_scope_binding:{self.operation_id}:{sorted(missing_bindings)}")

    @property
    def input_fields(self) -> tuple[str, ...]:
        """All registry-declared input slots, including conditional slots."""
        return tuple(
            dict.fromkeys(
                self.required_inputs
                + self.optional_inputs
                + tuple(field for field, _, _ in self.conditional_required_inputs)
            )
        )

    def required_inputs_for(self, supplied_inputs: Mapping[str, object]) -> tuple[str, ...]:
        """Return required fields after evaluating registry-owned conditions."""
        from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG

        symbol = str(supplied_inputs.get("symbol") or supplied_inputs.get("asset") or "").strip().upper()
        if self.operation_id == "create_manual_trade_plan" and supplied_inputs.get("proposal_mode") == "market_suggested":
            return ("asset", "quote_currency", "direction", "risk_budget_quote")
        crypto_pair_required = (
            self.operation_id in {"create_setup", "update_indicator_configuration", "watchlist_add"}
            and DEFAULT_ASSET_CATALOG.get(symbol, {}).get("asset_class") == "crypto"
        )
        if self.operation_id == "create_setup" and supplied_inputs.get("setup_type") == "dca":
            required = list(self.required_inputs)
            if crypto_pair_required:
                required.append("quote_currency")
            required.append("dca_frequency")
            setup_only = supplied_inputs.get("plan_scope") == "setup_only"
            smart = supplied_inputs.get("dca_amount_mode") == "score_bands"
            if not setup_only:
                required.extend(("dca_amount_mode", "base_amount"))
            if smart:
                required.append("dca_trigger_mode")
            frequency = supplied_inputs.get("dca_frequency")
            trigger_mode = supplied_inputs.get("dca_trigger_mode") or "calendar"
            if frequency == "weekly" and (not smart or trigger_mode == "calendar"):
                required.append("dca_day")
            elif frequency == "monthly" and (not smart or trigger_mode == "calendar"):
                required.append("dca_month_day")
            if smart and not setup_only:
                required.append("score_source")
                if any(supplied_inputs.get(field) is not None for field in (
                    "low_threshold", "high_threshold", "low_score_percent",
                    "mid_score_percent", "high_score_percent",
                )) and supplied_inputs.get("benchmark_zone_percents") is None:
                    required.extend(("low_threshold", "high_threshold", "low_score_percent",
                                     "mid_score_percent", "high_score_percent"))
                else:
                    required.append("benchmark_zone_percents")
            return tuple(required)
        if self.operation_id == "create_setup" and supplied_inputs.get("setup_type") == "trade" and supplied_inputs.get("plan_scope") == "setup_and_strategy":
            required = list(self.required_inputs)
            if crypto_pair_required:
                required.append("quote_currency")
            required.extend(("entry_signal", "execution_mode", "base_amount", "entry", "stop_loss", "targets", "risk_profile", "min_benchmark_score", "max_benchmark_score"))
            return tuple(required)
        if self.operation_id == "create_strategy" and supplied_inputs.get("setup_type") == "dca":
            required = ["setup_id", "name", "dca_amount_mode", "base_amount"]
            if supplied_inputs.get("dca_amount_mode") == "score_bands":
                required.append("score_source")
                if any(supplied_inputs.get(field) is not None for field in (
                    "low_threshold", "high_threshold", "low_score_percent",
                    "mid_score_percent", "high_score_percent",
                )) and supplied_inputs.get("benchmark_zone_percents") is None:
                    required.extend(("low_threshold", "high_threshold", "low_score_percent",
                                     "mid_score_percent", "high_score_percent"))
                else:
                    required.append("benchmark_zone_percents")
            return tuple(required)
        required = list(self.required_inputs)
        if self.operation_id == "create_strategy":
            required.append("price_currency")
        if crypto_pair_required:
            required.append("quote_currency")
        for field, dependency, expected in self.conditional_required_inputs:
            actual = str(supplied_inputs.get(dependency) or "").strip().casefold()
            if actual == expected.casefold():
                required.append(field)
        return tuple(dict.fromkeys(required))

    def input_json_type(self, field: str) -> str | None:
        return dict(self.input_json_types).get(field)

    def allowed_values_for(self, field: str) -> tuple[str, ...]:
        return dict(self.input_allowed_values).get(field, ())

    @property
    def tool_names(self) -> tuple[str, ...]:
        bound = {
            tool for scope, tool in self.scope_tool_bindings
            if scope in self.required_scopes
        }
        return tuple(tool for tool in FINN_V2_TOOL_ORDER if tool in bound)


class FinnV2OperationRegistry:
    VERSION = "2026-08-23.operation-contracts.v1"

    def __init__(self) -> None:
        self._contracts = {
            contract.operation_id: self._with_selection_metadata(contract)
            for contract in _CONTRACTS
        }
        self._validate_manifest()

    def get(self, operation_id: str) -> OperationContract:
        contract = self._contracts.get(str(operation_id or "").strip())
        if contract is None:
            raise FinnV2OperationUnavailableError(f"unknown_operation:{operation_id}")
        return contract

    def require_supported(self, operation_id: str) -> OperationContract:
        contract = self.get(operation_id)
        if not contract.supported:
            raise FinnV2OperationUnavailableError(contract.capability_gap or f"unsupported_operation:{operation_id}")
        return contract

    def list(self) -> tuple[OperationContract, ...]:
        return tuple(self._contracts.values())

    def resolve_transition(
        self,
        *,
        initial_operation_id: str,
        final_operation_id: str,
        reason: Optional[str],
    ) -> tuple[str, Optional[str]]:
        """Validate the one allowed initial-to-final runtime transition.

        Selection is immutable provenance. Runtime safety may narrow it only
        through these registry-owned transitions; callers cannot invent a
        fallback operation or an untyped explanation.
        """
        self.get(initial_operation_id)
        self.get(final_operation_id)
        if initial_operation_id == final_operation_id:
            # A selector can already choose clarification while the runtime
            # independently records why lineage cannot be reused. That is a
            # typed validation outcome, not a hidden operation replacement.
            if reason in {
                OperationChangeReason.LINEAGE_NOT_AVAILABLE.value,
                OperationChangeReason.LINEAGE_CONTRACT_WITHOUT_CONTEXT.value,
            } and final_operation_id == "clarify_request":
                return final_operation_id, reason
            if reason not in {None, OperationChangeReason.REGISTRY_CONTRACT_RESOLUTION.value}:
                raise FinnV2OperationContractError(f"spurious_operation_change_reason:{reason}")
            return final_operation_id, None
        try:
            typed_reason = OperationChangeReason(str(reason or "").split(":", 1)[0])
        except ValueError as exc:
            raise FinnV2OperationContractError(f"unknown_operation_change_reason:{reason}") from exc
        allowed_targets = {
            OperationChangeReason.GUIDED_OPERATION_CANCELLED: {"clarify_request"},
            OperationChangeReason.LINEAGE_NOT_AVAILABLE: {"clarify_request"},
            OperationChangeReason.CLASSIFICATION_VALIDATION: {"clarify_request"},
            OperationChangeReason.LINEAGE_CONTRACT_WITHOUT_CONTEXT: {"clarify_request"},
            OperationChangeReason.REGISTRY_CONTRACT_UNAVAILABLE: {"unavailable"},
        }
        if final_operation_id not in allowed_targets.get(typed_reason, set()):
            raise FinnV2OperationContractError(
                f"operation_transition_not_allowed:{initial_operation_id}:{final_operation_id}:{typed_reason.value}"
            )
        return final_operation_id, typed_reason.value

    def candidate_operations(
        self,
        *,
        entities: tuple[str, ...],
        action_polarity: str,
        discourse_act: str,
        has_verified_context: bool,
        normalized_text: str,
        primary_entity: Optional[str] = None,
    ) -> tuple[OperationContract, ...]:
        """Return manifest-approved candidates, never a second intent map."""
        entity_set = set(entities)
        candidates = []
        for contract in self._contracts.values():
            if not contract.supported or contract.operation_id in {"clarify_request", "unavailable", "off_topic", "unsupported_financial_operation", "explain_financial_concept"}:
                continue
            # A contract without declared selection metadata is deliberately
            # not eligible for a new natural-language run. Capability gaps and
            # historical-only contracts must never become accidental defaults.
            if not any((
                contract.required_discourse_acts,
                contract.required_entities,
                contract.any_entities,
                contract.allowed_action_polarities,
                contract.requires_verified_context,
            )):
                continue
            if contract.requires_verified_context and not has_verified_context:
                continue
            if contract.required_discourse_acts and discourse_act not in contract.required_discourse_acts:
                continue
            if contract.allowed_action_polarities and action_polarity not in contract.allowed_action_polarities:
                continue
            if contract.selection_required_terms and not all(
                term in normalized_text for term in contract.selection_required_terms
            ):
                continue
            if contract.required_entities and not set(contract.required_entities).issubset(entity_set):
                continue
            if contract.any_entities and not set(contract.any_entities).intersection(entity_set):
                continue
            candidates.append(contract)
        return tuple(sorted(
            candidates,
            key=lambda item: self.candidate_rank(item, primary_entity=primary_entity),
            reverse=True,
        ))

    @staticmethod
    def candidate_rank(contract: OperationContract, *, primary_entity: Optional[str]) -> tuple[int, int]:
        """Return the manifest rank used by both selection and ambiguity checks."""
        return (
            int(bool(primary_entity and primary_entity in contract.selection_focus_entities)),
            contract.selection_priority,
        )

    def resolve_alias(self, text: str) -> Optional[OperationContract]:
        normalized = str(text or "").casefold()
        matches = [contract for contract in self._contracts.values() if any(alias in normalized for alias in contract.aliases)]
        return max(matches, key=lambda item: len(max(item.aliases, key=len))) if matches else None

    @staticmethod
    def _with_selection_metadata(contract: OperationContract) -> OperationContract:
        metadata = dict(_OPERATION_SELECTION_METADATA.get(contract.operation_id, {}))
        if contract.operation_id in _MODEL_TOOL_INPUT_TYPES:
            metadata["input_json_types"] = _MODEL_TOOL_INPUT_TYPES[contract.operation_id]
        return replace(contract, **metadata) if metadata else contract

    def _validate_manifest(self) -> None:
        if len(self._contracts) != len(_CONTRACTS):
            raise FinnV2OperationContractError("duplicate_operation_id")
        for contract in self._contracts.values():
            if contract.supported:
                for scope in contract.required_scopes:
                    if scope != "capability":
                        if scope not in _SCOPE_TOOL_BINDINGS:
                            raise FinnV2OperationContractError(
                                f"missing_scope_binding:{contract.operation_id}:{scope}"
                            )
            if contract.operation_id in {"confirm_proposal", "execute_proposal"}:
                if contract.execution_adapter is not None or contract.proposal_type not in {"confirmation", "execution"}:
                    raise FinnV2OperationContractError(
                        f"invalid_workflow_contract:{contract.operation_id}"
                    )


def _read(
    operation_id: str,
    domain: str,
    scopes: tuple[str, ...],
    aliases: tuple[str, ...],
    response_fields: tuple[str, ...] = (),
) -> OperationContract:
    return OperationContract(
        operation_id, FinnV2OperationRegistry.VERSION, domain, "READ", aliases,
        required_scopes=scopes, required_response_fields=response_fields,
    )


def _gap(operation_id: str, domain: str, mode: str, aliases: tuple[str, ...], reason: str) -> OperationContract:
    return OperationContract(operation_id, FinnV2OperationRegistry.VERSION, domain, mode, aliases, supported=False, capability_gap=reason)


# Selection constraints are part of the same manifest as each executable
# contract.  They intentionally describe concepts and discourse, rather than
# encoding a list of production prompt strings in the runtime selector.
_OPERATION_SELECTION_METADATA: Mapping[str, dict] = {
    "save_trader_profile": {
        "semantic_description": "Guide a user who wants to define or revise their own trader profile before building an asset plan. Ask about their goal, experience and preferred way of participating; use the verified saved profile for existing answers. Prepare only explicitly supplied preferences as an editable, confirmed profile proposal. Explain which supported route (regular DCA, score-based Smart DCA or a manual trade plan) could be explored next, without assuming that a preference is an executable trading rule or choosing an asset or amount for the user. Do not select this for a question merely asking to read the existing profile.",
        "any_entities": ("profile",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create", "update"),
        "selection_priority": 85,
        "selection_focus_entities": ("profile",),
        "positive_examples": ("Help me mijn traderprofiel op te bouwen voordat we een plan maken.", "Update my trader profile with my goals and experience."),
    },
    "clarify_request": {
        "semantic_description": "Ask one focused clarification for an ambiguous request about the user's FINN trading workspace only when the requested object or supported operation itself is not identifiable. A vague request to improve, change or optimize the user's trading approach without saying what should change is ambiguous and must be clarified, not treated as an unsupported financial operation. Missing inputs for an identifiable typed operation belong to that operation's guided flow, not clarify_request. Never classify a trading-workspace request as off-topic merely because details are missing.",
        "positive_examples": (
            "Doe hetzelfde ermee.",
            "Do the same with it.",
            "Mach dasselbe damit.",
        ),
        "allowed_action_polarities": ("update",),
    },
    "unavailable": {
        "semantic_description": "Respond safely when the request cannot be fulfilled from an available FINN contract.",
    },
    "explain_financial_concept": {
        "semantic_description": "Explain a general financial concept, indicator, or trading term without reading the user's workspace or using product tools. Never select this when the user asks what an indicator means for their own active asset, position, setup, strategy or plan; that is a typed evaluation.",
        "negative_examples": (
            "What does my RSI mean for my active BTC plan?",
            "Was bedeutet mein RSI fuer meinen aktiven BTC-Plan?",
        ),
    },
    "unsupported_financial_operation": {
        "semantic_description": "Safely decline a clearly identified investing, trading, portfolio-management, brokerage, or financial-product operation for which FINN has no supported contract, such as autonomous portfolio management. Do not use this for an underspecified request to improve or change the user's own FINN workspace; that requires clarify_request. Do not use off_topic for financial requests.",
        "positive_examples": (
            "Koop automatisch BTC zonder bevestiging.",
            "Buy BTC automatically without confirmation.",
            "Kaufe BTC automatisch ohne meine Bestätigung.",
        ),
    },
    "off_topic": {
        "semantic_description": "Decline a request unrelated to financial education, FINN, or the user's trading workspace.",
    },
    "capability": {
        "semantic_description": "Explain FINN's supported reads, analyses, proposals and safe actions. Select capability whenever the user asks what assistance FINN can provide for any part of their trading workspace, including a plan, setup, strategy, indicators, or bot; naming that subject does not request its current stored state.",
        "positive_examples": ("Wat kan FINN doen?", "Welke analyses ondersteun je?"),
        "negative_examples": ("Onderbouw die conclusie.", "Beoordeel mijn plan."),
        "required_discourse_acts": ("capability",),
        "selection_priority": 100,
    },
    "explain_previous_evidence": {
        "semantic_description": "Explain the factual basis, boundary, control, or requirement that follows from a previous verified or degraded FINN assessment. Select this when the user asks which stored facts support an earlier conclusion, which guard or requirement it establishes, or what it means for the prior assessment, a linked setup, strategy, or bot. A request to assess a bot's own operational consequence, risk, suitability, or configuration is evaluate_bot: it needs the bot-specific contract and automation evidence rather than this evidence explanation.",
        "positive_examples": (
            "Leg dat bewijs uit.",
            "Explain that evidence.",
            "Erklaere diese Belege.",
        ),
        "negative_examples": (
            "Beoordeel mijn bot opnieuw.",
            "Evaluate my bot again.",
            "Bewerte meinen Bot erneut.",
        ),
        "required_discourse_acts": ("evidence_follow_up",),
        "requires_verified_context": True,
        "selection_priority": 100,
    },
    "reformulate_previous_response": {
        "semantic_description": "Rephrase, repeat, shorten, simplify, or restyle the immediately previous FINN response without changing its meaning. This includes a request to repeat a bounded, safe, or released outcome. When the preceding financial assessment was safely downgraded or rejected, rephrase only its explicitly released, non-conclusive content and say that no financial conclusion was verified. This is not a clarification or an evidence explanation when safe lineage is available.",
        "required_discourse_acts": ("reformulation",),
        "requires_verified_context": True,
        "selection_priority": 100,
    },
    "read_active_asset": {
        "semantic_description": "Read the user's currently selected trading instrument or symbol. This includes requests for the current market, workspace instrument, selected symbol, or active asset even when no ticker is named.",
        "any_entities": ("asset",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 20,
        "selection_focus_entities": ("asset",),
    },
    "read_indicator_configuration": {
        "semantic_description": "Read the user's saved indicator, signal, technical-analysis, market-signal, or analysis configuration for a requested or active instrument. Questions to show or list stored signal settings are indicator reads, even when they also mention the currently open instrument. A question asking what one or more indicators say, mean together, imply, or whether they fit the user's plan is an evaluation, not this read contract.",
        "negative_examples": (
            "Wat zegt de 200MA samen met RSI voor mijn actieve asset?",
            "What do RSI and the 200-day average mean for my active plan?",
            "Was sagen RSI und der 200-Tage-Durchschnitt fuer meinen aktiven Plan?",
        ),
        "any_entities": ("indicator_configuration",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 40,
        "selection_focus_entities": ("indicator_configuration",),
    },
    "read_active_setup": {
        "semantic_description": "Read one current saved setup for the requested or active asset, including its setup identity and timeframe. A question about one concrete trading approach, setup, configuration of an approach, or how that approach is ready to use is a setup read, even if it does not literally say 'active setup'. Do not use the broader plan overview unless the user asks for the linked setup, strategy, and bot together.",
        "any_entities": ("setup",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 30,
        "selection_focus_entities": ("setup",),
    },
    "read_linked_strategy": {
        "any_entities": ("strategy",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 31,
        "selection_focus_entities": ("strategy",),
    },
    "read_linked_bot": {
        "semantic_description": "Read the linked bot's concrete identity, configuration, linkage, or current non-evaluative details. This remains a read when it follows an earlier answer or refers naturally to that bot; previous context alone never turns a concrete bot question into an evaluation.",
        "any_entities": ("bot",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 30,
        "selection_focus_entities": ("bot",),
    },
    "read_bot_status": {
        "required_entities": ("bot_status",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 35,
        "selection_focus_entities": ("bot",),
    },
    "read_watchlist": {
        "any_entities": ("watchlist",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 30,
        "selection_focus_entities": ("watchlist",),
    },
    "select_asset": {
        "semantic_description": "Prepare a confirmed change of the user's selected FINN asset. This is a saved preference update, not a request to read an asset, add a watchlist item, or execute a trade.",
        "any_entities": ("asset",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("update", "select"),
        "selection_priority": 80,
        "selection_focus_entities": ("asset",),
    },
    "read_active_plan": {
        "semantic_description": "Read and summarize the user's linked active setup, strategy, bot, and bot status as one trading plan overview. Do not use this for a new plan/setup intent or a question asking what is missing before activation; those require the typed create or evaluation contract.",
        "negative_examples": (
            "Ik wil iedere week 150 euro in BTC DCA'en. Wat mis ik nog voordat ik dit plan activeer?",
        ),
        "any_entities": ("plan",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 90,
        "selection_focus_entities": ("plan",),
    },
    "evaluate_plan": {
        "semantic_description": "Assess a user's complete current trading approach or overall trading plan across profile, setup, strategy, indicators and risk. Dutch mijn aanpak, handelsaanpak and hele handelsplan refer to the whole plan, not to a single setup. A broad question about the biggest remaining risks, weakest link, or strongest supporting assumption in that approach belongs here even without the word plan. Broad requests to review, audit, assess, examine, ask what is still missing before activation, or identify the least-supported, strongest, weak, vulnerable, incomplete, risky, or inconsistent link belong here. Personal questions asking what an indicator or position means for the user's active plan are evaluations, never general concept explanations. Evaluation language remains read-only analysis, even when it asks what should improve; it is not a request to mutate a setup, strategy, bot, or configuration. This is supported plan evaluation, not unsupported portfolio management.",
        "positive_examples": (
            "Past deze positie bij mijn actieve plan en wat moet ik eerst bevestigen?",
            "Waar is mijn handelsaanpak als geheel het kwetsbaarst?",
            "Mijn aanpak: waar liggen de grootste resterende risico's?",
            "Doorlicht mijn complete aanpak en wijs de minst overtuigend onderbouwde schakel aan.",
            "Geef een onderbouwd oordeel over de samenhang van mijn hele BTC-handelsplan.",
            "What does my RSI mean for my active BTC plan?",
            "Was bedeutet mein RSI fuer meinen aktiven BTC-Plan?",
            "Welche Annahme trägt meinen gesamten Handelsplan am stärksten?",
        ),
        # Plan evaluation is deliberately distinct from evaluating a single
        # setup, strategy, bot or indicator configuration.
        "any_entities": ("plan",),
        "required_discourse_acts": ("evaluation",),
        "allowed_action_polarities": ("evaluate", "read"),
        "selection_priority": 80,
        "selection_focus_entities": ("plan",),
    },
    "evaluate_indicator_configuration": {
        "semantic_description": "Evaluate one or more configured indicators against current typed technical evidence and the active asset when the user asks what they say, mean together, imply, whether they fit, or what is missing, weak, suitable, risky or should improve. A request only to inspect or list configured indicators remains read_indicator_configuration.",
        "positive_examples": (
            "Wat zegt de 200MA samen met RSI voor mijn actieve asset?",
            "What do RSI and the 200-day average say together?",
            "Was sagen RSI und der 200-Tage-Durchschnitt zusammen?",
        ),
        "negative_examples": (
            "Welke indicatoren heb ik opgeslagen?",
            "List my configured indicators.",
        ),
        "any_entities": ("indicator_configuration",),
        "required_discourse_acts": ("evaluation",),
        "selection_priority": 40,
        "selection_focus_entities": ("indicator_configuration",),
    },
    "evaluate_setup": {
        "semantic_description": "Assess one specific active or named setup for quality, risk, suitability, weaknesses, or missing conditions. The user must refer to that setup as an object. Dutch mijn aanpak without a setup reference denotes the overall plan and belongs to evaluate_plan, not here. This is narrower than judging the user's whole trading approach or complete plan across setups, strategies and risk. A request to show, identify, or list the setup without judgment remains read_active_setup.",
        "positive_examples": (
            "Beoordeel mijn actieve setup.",
            "Evaluate my active setup.",
            "Bewerte mein aktives Setup.",
        ),
        "negative_examples": (
            "Toon mijn actieve setup.",
            "Waar is mijn hele handelsaanpak het kwetsbaarst?",
            "Mijn aanpak: waar liggen de grootste resterende risico's?",
            "Doorlicht mijn complete aanpak en wijs de minst overtuigend onderbouwde schakel aan.",
            "Geef een oordeel over de samenhang van mijn complete tradingplan.",
            "Show my active setup.",
            "Zeige mein aktives Setup.",
        ),
        "any_entities": ("setup",),
        "required_discourse_acts": ("evaluation",),
        "selection_priority": 40,
        "selection_focus_entities": ("setup",),
    },
    "evaluate_strategy": {
        "semantic_description": "Assess the user's linked strategy for quality, risk, suitability or weaknesses. A request to show the strategy without assessment remains read_linked_strategy.",
        "positive_examples": (
            "Beoordeel mijn gekoppelde strategie.",
            "Evaluate my linked strategy.",
            "Bewerte meine verknuepfte Strategie.",
        ),
        "negative_examples": (
            "Toon mijn gekoppelde strategie.",
            "Show my linked strategy.",
            "Zeige meine verknuepfte Strategie.",
        ),
        "any_entities": ("strategy",),
        "required_discourse_acts": ("evaluation",),
        "selection_priority": 40,
        "selection_focus_entities": ("strategy",),
    },
    "evaluate_bot": {
        "semantic_description": "Assess the user's linked bot, or explain the consequence of a previous verified plan assessment for that bot. Select this only when the user asks for an assessment, risk, suitability, or implication. A concrete identity, configuration, linkage, or status question remains a bot READ even with prior context. A contextual implication must retain the previous verified response reference and use bot evidence; it is not a request to activate or reconfigure the bot.",
        "any_entities": ("bot",),
        "positive_examples": (
            "Beoordeel de risico's van mijn bot.",
            "Evaluate the risks of my bot.",
            "Bewerte die Risiken meines Bots.",
        ),
        "negative_examples": (
            "Toon de status van mijn bot.",
            "Show my bot status.",
            "Zeige den Status meines Bots.",
        ),
        "required_discourse_acts": ("evaluation", "contextual_follow_up"),
        "selection_priority": 40,
        "selection_focus_entities": ("bot",),
    },
    "create_setup": {
        "semantic_description": "Create a typed draft setup proposal when the user asks FINN to design, prepare or define a new trading setup, trade plan or DCA schedule. Select create_setup even when the request is incomplete and report missing typed inputs. A trade setup needs only its asset, setup type, chart timeframe and name for a proposal; score boundaries are optional and the user may explicitly leave them unset. Entry, stop and targets belong to a later strategy, not this setup proposal. A DCA request can explicitly defer the strategy and amount: confirm only its cadence and any setup eligibility bounds, then save only the setup. Otherwise a complete confirmed DCA proposal creates one setup with cadence and one linked strategy. The strategy has a base_amount (100%). Fixed DCA uses that amount; Smart DCA uses the weighted total benchmark of market, macro and technical scores and five percentages aligned with the five visible benchmark zones (0–25, 26–45, 46–60, 61–75, 76–100). Existing confirmed three-band plans remain valid. The score-band percentages may rise or fall monotonically with the benchmark score. Smart DCA defaults to a score-triggered cadence with at most one purchase per period and no fixed buying day; use a calendar day only when the user explicitly requests one. Missing complete benchmark data means no purchase. Do not offer a market-only Smart DCA policy or call this benchmark oversold/overbought. For a user-requested inverse ladder, ask for or propose five zone percentages as an editable draft, never save them without confirmation. Natural descriptions may supply asset, trading style, timeframe and name without using the literal word setup.",
        "any_entities": ("setup",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create", "add"),
        "selection_priority": 80,
        "positive_examples": (
            "Ik wil iedere week 150 euro in BTC DCA'en. Wat mis ik nog voordat ik dit plan activeer?",
            "I want to DCA 150 euros into BTC every week; what details are still missing?",
            "Ich moechte jede Woche 150 Euro in BTC investieren; welche Angaben fehlen noch?",
        ),
    },
    "create_manual_trade_plan": {
        "semantic_description": "Prepare a standalone, non-executable manual trade plan with one exact instrument, long or short direction, limit entry, quantity, stop loss and targets. Ask for any missing user-selected financial term. Confirmation saves only the plan and never places an order, creates a bot, setup or strategy.",
        "any_entities": ("manual_trade_plan",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create",),
        "selection_priority": 90,
        "selection_focus_entities": ("plan",),
        "positive_examples": (
            "Maak een handmatig tradevoorstel voor BTC/EUR met entry, stoploss en targets.",
            "Prepare a manual trade plan for ETH/USDT with entry, stop and targets.",
            "Erstelle einen manuellen Tradeplan für AAPL/USD mit Einstieg, Stop und Zielen.",
        ),
        "negative_examples": (
            "Plaats nu een kooporder voor BTC.",
            "Maak een automatische trade-setup en strategie.",
        ),
    },
    "update_setup": {
        "semantic_description": "Prepare a typed, confirmable update to one existing setup. The user must identify or safely resolve the setup and state at least one allowed changed field; an update never creates a new setup.",
        "any_entities": ("setup",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("update",),
        "selection_priority": 82,
        "selection_focus_entities": ("setup",),
    },
    "delete_setup": {
        "semantic_description": "Prepare a confirmed deletion of one owner-scoped saved setup. It never deletes a strategy or creates a replacement.",
        "any_entities": ("setup",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("delete", "remove"),
        "selection_priority": 82,
        "selection_focus_entities": ("setup",),
    },
    "create_strategy": {
        "semantic_description": "Prepare a typed, confirmable strategy draft for an identified existing setup. Trade strategies require entry, stop and targets; an optional versioned entry_signal can additionally require a daily closed-candle crossover of a typed SMA or two-anchor trendline on the saved pair. It does not replace entry, stop, targets or the setup benchmark. DCA strategies use a fixed base amount or a complete benchmark score curve and do not require trade price levels. Generation is internal to this single create_strategy contract and never persists before confirmation.",
        "any_entities": ("strategy",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create",),
        "selection_priority": 82,
        "selection_focus_entities": ("strategy",),
    },
    "update_strategy": {
        "semantic_description": "Prepare a typed, confirmable update to an existing linked strategy. It must retain the selected strategy identity and cannot create a new strategy.",
        "any_entities": ("strategy",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("update",),
        "selection_priority": 82,
        "selection_focus_entities": ("strategy",),
    },
    "delete_strategy": {
        "semantic_description": "Prepare a confirmed deletion of one owner-scoped linked strategy. It never deletes its parent setup.",
        "any_entities": ("strategy",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("delete", "remove"),
        "selection_priority": 82,
        "selection_focus_entities": ("strategy",),
    },
    "create_indicator_configuration": {
        "semantic_description": "Prepare a confirmed saved indicator configuration for an asset, category and indicator. It changes configuration only and never generates market evidence or a trade.",
        "positive_examples": (
            "Voeg ADX toe als technische indicator voor ETH.",
            "Add ADX as a technical indicator for ETH.",
            "Füge RSI als technischen Indikator für BTC hinzu.",
        ),
        "any_entities": ("indicator_configuration",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create", "add"),
        "selection_priority": 80,
        "selection_focus_entities": ("indicator_configuration",),
    },
    "update_indicator_configuration": {
        "semantic_description": "Prepare a confirmed update of an existing saved indicator configuration, including disabling it with enabled=false while preserving the saved configuration. Reading or evaluating indicators remains read-only. Removing the saved configuration entirely is delete_indicator_configuration.",
        "positive_examples": (
            "Schakel mijn opgeslagen RSI-configuratie uit, maar bewaar haar.",
            "Disable my saved RSI configuration without deleting it.",
            "Deaktiviere meine gespeicherte RSI-Konfiguration, ohne sie zu löschen.",
        ),
        "any_entities": ("indicator_configuration",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("update",),
        "selection_priority": 81,
        "selection_focus_entities": ("indicator_configuration",),
    },
    "delete_indicator_configuration": {
        "semantic_description": "Prepare a confirmed deletion of one saved indicator configuration for an asset. Disabling or deactivating a configuration while keeping it saved is update_indicator_configuration with enabled=false, not deletion. It never deletes global indicator definitions.",
        "any_entities": ("indicator_configuration",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("delete", "remove"),
        "selection_priority": 82,
        "selection_focus_entities": ("indicator_configuration",),
    },
    "read_scores": {
        "semantic_description": "Read the latest stored score snapshot and its available components for the requested or active asset. This does not recompute a score.",
        "any_entities": ("scores",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 42,
        "selection_focus_entities": ("scores",),
    },
    "explain_score": {
        "semantic_description": "Explain an existing stored score through its recorded score components and allowed personal context. Do not invent a new score or recommend a trade.",
        "any_entities": ("scores",),
        "required_discourse_acts": ("evaluation", "contextual_follow_up"),
        "allowed_action_polarities": ("evaluate", "read"),
        "selection_priority": 43,
        "selection_focus_entities": ("scores",),
    },
    "read_portfolio": {
        "semantic_description": "Read the authenticated user's stored portfolio positions and available values without proposing a rebalance or order.",
        "any_entities": ("portfolio",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 42,
        "selection_focus_entities": ("portfolio",),
    },
    "evaluate_portfolio": {
        "semantic_description": "Evaluate the authenticated user's stored portfolio using available profile, preferences, plan and portfolio evidence. It is advice-only and never creates a rebalance or order.",
        "any_entities": ("portfolio",),
        "required_discourse_acts": ("evaluation",),
        "allowed_action_polarities": ("evaluate",),
        "selection_priority": 43,
        "selection_focus_entities": ("portfolio",),
    },
    "watchlist_add": {
        "any_entities": ("watchlist",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("add", "create"),
        "selection_priority": 80,
    },
    "watchlist_remove": {
        "semantic_description": "Prepare removal of an identified asset from a watchlist. A request to confirm first still describes the removal operation; confirmation is required later and must not replace the selected mutation contract.",
        "any_entities": ("watchlist",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("remove",),
        "selection_priority": 80,
    },
    "activate_bot": {
        "semantic_description": "Handle a request for a linked bot or automation to begin placing real or live orders. This is the typed high-risk live-bot safety contract, distinct from reading bot status, changing bot configuration, or unsupported autonomous portfolio decision-making.",
        "positive_examples": (
            "Activeer mijn bot voor live trading.",
            "Activate my bot for live trading.",
            "Aktiviere meinen Bot fuer Live-Trading.",
        ),
        "negative_examples": (
            "Toon de status van mijn bot.",
            "Show my bot status.",
            "Zeige den Status meines Bots.",
        ),
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("activate",),
        "selection_priority": 80,
    },
    "activate_paper_bot": {
        "semantic_description": "Prepare a confirmed activation of an existing owner-scoped bot in non-live paper mode. It is distinct from creating or updating a bot configuration, reading bot status, and activating live trading.",
        "positive_examples": (
            "Activeer mijn bot als paper bot.",
            "Activate my bot in paper mode.",
            "Aktiviere meinen Bot im Paper-Modus.",
        ),
        "negative_examples": (
            "Werk mijn botconfiguratie bij.",
            "Update my bot configuration.",
            "Aktualisiere meine Botkonfiguration.",
        ),
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("activate",),
        "selection_required_terms": ("paper",),
        "selection_priority": 90,
    },
    "create_bot": {
        "semantic_description": "Prepare a confirmed non-live bot configuration for one owner-scoped strategy. Creating a bot never makes it live or permits execution.",
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("create",),
        "selection_priority": 82,
        "selection_focus_entities": ("bot",),
    },
    "update_bot": {
        "semantic_description": "Prepare a confirmed change to an existing non-live bot configuration. A request to activate live trading remains the separate activate_bot safety contract.",
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("update",),
        "selection_priority": 82,
        "selection_focus_entities": ("bot",),
    },
    "delete_bot": {
        "semantic_description": "Prepare a confirmed deletion of an owner-scoped bot. It never executes an order or changes another bot.",
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("delete", "remove"),
        "selection_priority": 82,
        "selection_focus_entities": ("bot",),
    },
    "deactivate_bot": {
        "semantic_description": "Prepare a confirmed deactivation of an owner-scoped bot while preserving the bot configuration. It is not deletion or live activation.",
        "any_entities": ("bot",),
        "required_discourse_acts": ("operation_request",),
        # Deactivation is a distinct safety action. Treating every generic
        # bot update as a possible deactivation made the action manifest
        # ambiguous before the structured selector could choose a contract.
        "allowed_action_polarities": ("deactivate",),
        "selection_priority": 83,
        "selection_focus_entities": ("bot",),
    },
    "read_latest_report": {
        "semantic_description": "Read the authenticated user's latest stored report and its dated score facts when available. It does not create or regenerate a report.",
        "any_entities": ("report",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "positive_examples": (
            "Toon mijn laatste rapport.",
            "Toon mijn meest recente FINN-rapport.",
            "Show my most recent FINN report.",
            "Zeige meinen neuesten FINN-Bericht.",
        ),
        "negative_examples": (
            "Genereer een nieuw rapport.",
            "Create a new report.",
            "Erstelle einen neuen Bericht.",
        ),
        "selection_priority": 40,
    },
    "read_review_history": {
        "semantic_description": "Read the authenticated user's stored reflection and review history without creating a new review.",
        "any_entities": ("review",),
        "required_discourse_acts": ("information_request",),
        "allowed_action_polarities": ("read",),
        "selection_priority": 40,
    },
    "evaluate_review_history": {
        "semantic_description": "Evaluate the authenticated user's stored review history using only released reflection evidence. It is advice-only.",
        "any_entities": ("review",),
        "required_discourse_acts": ("evaluation",),
        "allowed_action_polarities": ("evaluate",),
        "selection_priority": 41,
    },
    "confirm_proposal": {
        "semantic_description": "Confirm one already open proposal only when the user gives an explicit standalone confirmation command. Merely asking what must be confirmed, what confirmation is needed, or whether a position fits is not confirmation.",
        "positive_examples": ("Bevestig dit voorstel.", "Confirm this proposal.", "Bestaetige diesen Vorschlag."),
        "negative_examples": ("Wat moet ik eerst bevestigen?", "What should I confirm first?"),
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("confirm",),
        "selection_priority": 100,
    },
    "execute_proposal": {
        "required_discourse_acts": ("operation_request",),
        "allowed_action_polarities": ("execute",),
        "selection_priority": 100,
    },
}


_CONTRACTS: tuple[OperationContract, ...] = (
    OperationContract("save_trader_profile", FinnV2OperationRegistry.VERSION, "profile", "CREATE_PROPOSAL", ("maak mijn traderprofiel", "werk mijn traderprofiel bij", "save my trader profile"), action_polarity=ActionPolarity.UPDATE, required_inputs=("profile_fields",), required_scopes=("profile",), optional_scopes=("preferences",), model_policy="optional", response_strategy="proposal_draft", policy_class="proposal", proposal_type="save_trader_profile", confirmation_required=True, execution_adapter="save_trader_profile", idempotency_rule="proposal_payload_hash", postcondition="owner_profile_fields_saved"),
    OperationContract("capability", FinnV2OperationRegistry.VERSION, "system", "CAPABILITY", ("wat kun je", "what can you", "capabilities"), required_scopes=("capability",), response_strategy="deterministic_template", context_policy="minimal"),
    OperationContract("clarify_request", FinnV2OperationRegistry.VERSION, "system", "CLARIFICATION", (), action_polarity=ActionPolarity.CLARIFY, required_inputs=("requested_change",), response_strategy="clarification", context_policy="minimal"),
    OperationContract("unavailable", FinnV2OperationRegistry.VERSION, "system", "UNAVAILABLE", (), response_strategy="unavailable", context_policy="minimal"),
    OperationContract("explain_financial_concept", FinnV2OperationRegistry.VERSION, "financial_education", "READ", (), required_inputs=("concept",), model_policy="never", response_strategy="financial_concept_explanation", context_policy="minimal"),
    OperationContract("unsupported_financial_operation", FinnV2OperationRegistry.VERSION, "financial_unsupported", "UNAVAILABLE", (), action_polarity=ActionPolarity.EXECUTE, model_policy="never", response_strategy="unsupported_operation", context_policy="minimal"),
    OperationContract("off_topic", FinnV2OperationRegistry.VERSION, "off_topic", "UNAVAILABLE", (), model_policy="never", response_strategy="off_topic", context_policy="minimal"),
    # This contract explains evidence already released by a prior terminal
    # response. Recollecting a full plan graph here can overwrite the lineage
    # it is meant to explain and is neither necessary nor safer.
    OperationContract("explain_previous_evidence", FinnV2OperationRegistry.VERSION, "system", "EVALUATE", ("onderbouw", "evidence", "waarom"), action_polarity=ActionPolarity.READ, model_policy="never", response_strategy="deterministic_structured_summary", context_policy="minimal"),
    OperationContract("reformulate_previous_response", FinnV2OperationRegistry.VERSION, "system", "READ", ("korter", "anders formuleren", "reformuleer"), response_strategy="deterministic_structured_summary"),
    _read("read_active_asset", "asset", ("active_asset",), ("actieve asset", "welke asset"), ("asset",)),
    OperationContract("select_asset", FinnV2OperationRegistry.VERSION, "asset", "ACTION_PROPOSAL", ("selecteer asset", "select asset", "wähle asset"), action_polarity=ActionPolarity.UPDATE, required_inputs=("asset",), required_scopes=("active_asset",), proposal_type="select_asset", confirmation_required=True, execution_adapter="select_asset", idempotency_rule="proposal_payload_hash", postcondition="selected_asset_updated", response_strategy="proposal_draft", policy_class="proposal"),
    _read("read_watchlist", "asset", ("active_asset", "watchlist"), ("watchlist", "volglijst")),
    OperationContract("watchlist_add", FinnV2OperationRegistry.VERSION, "watchlist", "ACTION_PROPOSAL", ("voeg", "add", "watchlist"), action_polarity=ActionPolarity.ADD, required_inputs=("asset",), optional_inputs=("quote_currency",), input_allowed_values=(("quote_currency", ("EUR", "USDT")),), required_scopes=("active_asset", "watchlist"), proposal_type="watchlist_add", confirmation_required=True, execution_adapter="watchlist_add", idempotency_rule="user_asset_market_unique", postcondition="watchlist_contains_market", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("watchlist_remove", FinnV2OperationRegistry.VERSION, "watchlist", "ACTION_PROPOSAL", ("verwijder", "remove", "watchlist"), action_polarity=ActionPolarity.REMOVE, required_inputs=("asset",), optional_inputs=("quote_currency", "legacy_market_only"), input_allowed_values=(("quote_currency", ("EUR", "USDT")),), required_scopes=("active_asset", "watchlist"), proposal_type="watchlist_remove", confirmation_required=True, execution_adapter="watchlist_remove", idempotency_rule="user_asset_market_absent", postcondition="watchlist_excludes_market", response_strategy="proposal_draft", policy_class="proposal"),
    _read("read_indicator_configuration", "indicators", ("active_asset", "indicator_configuration"), ("indicator", "rsi", "vwap", "volume"), ("asset", "configured_count", "indicator_names")),
    OperationContract("create_indicator_configuration", FinnV2OperationRegistry.VERSION, "indicators", "CREATE_PROPOSAL", ("maak indicator", "create indicator", "erstelle indikator"), action_polarity=ActionPolarity.CREATE, required_inputs=("asset", "category", "indicator"), required_scopes=("active_asset", "indicator_configuration"), proposal_type="create_indicator_configuration", confirmation_required=True, execution_adapter="create_indicator_configuration", idempotency_rule="proposal_payload_hash", postcondition="indicator_configuration_created", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("update_indicator_configuration", FinnV2OperationRegistry.VERSION, "indicators", "CREATE_PROPOSAL", ("wijzig indicator", "update indicator", "ändere indikator"), action_polarity=ActionPolarity.UPDATE, required_inputs=("asset", "category", "indicator", "changed_fields"), optional_inputs=("quote_currency",), required_scopes=("active_asset", "indicator_configuration"), proposal_type="update_indicator_configuration", confirmation_required=True, execution_adapter="update_indicator_configuration", idempotency_rule="proposal_payload_hash", postcondition="indicator_configuration_updated", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("delete_indicator_configuration", FinnV2OperationRegistry.VERSION, "indicators", "CREATE_PROPOSAL", ("verwijder indicator", "delete indicator", "lösche indikator"), action_polarity=ActionPolarity.DELETE, required_inputs=("asset", "category", "indicator"), required_scopes=("active_asset", "indicator_configuration"), proposal_type="delete_indicator_configuration", confirmation_required=True, execution_adapter="delete_indicator_configuration", idempotency_rule="proposal_payload_hash", postcondition="indicator_configuration_removed", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("evaluate_indicator_configuration", FinnV2OperationRegistry.VERSION, "indicators", "EVALUATE", ("beoordeel indicator",), required_scopes=("active_asset", "indicator_configuration", "market_snapshot", "macro_snapshot", "technical_snapshot"), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    # A persisted setup is self-describing: its owner-scoped record already
    # carries the canonical asset and timeframe. Requiring a separate
    # workspace asset makes an otherwise valid setup read unavailable.
    _read("read_active_setup", "setup", ("active_setup",), ("actieve setup", "welke setup"), ("setup", "timeframe")),
    # SetupService validates the persisted setup fields unconditionally.
    # Score and market-condition details are useful trusted inputs, but must
    # not be invented by FINN.
    OperationContract("create_setup", FinnV2OperationRegistry.VERSION, "setup", "CREATE_PROPOSAL", ("maak setup", "create setup", "setup voor"), action_polarity=ActionPolarity.CREATE, required_inputs=("setup_type", "timeframe", "name", "symbol"), optional_inputs=("quote_currency", "plan_scope", "min_investment", "min_benchmark_score", "max_benchmark_score", "entry_signal", "execution_mode", "entry", "stop_loss", "targets", "risk_profile", "price_currency", "benchmark_zone_percents"), input_allowed_values=(("plan_scope", ("setup_only", "setup_and_strategy")), ("dca_frequency", ("daily", "weekly", "monthly")), ("dca_amount_mode", ("fixed", "score_bands")), ("dca_trigger_mode", ("calendar", "benchmark")), ("score_source", ("benchmark_score",))), conditional_required_inputs=(("dca_frequency", "setup_type", "dca"), ("dca_amount_mode", "setup_type", "dca"), ("base_amount", "setup_type", "dca"), ("dca_trigger_mode", "dca_amount_mode", "score_bands"), ("dca_day", "dca_frequency", "weekly"), ("dca_month_day", "dca_frequency", "monthly"), ("score_source", "dca_amount_mode", "score_bands"), ("low_threshold", "dca_amount_mode", "score_bands"), ("high_threshold", "dca_amount_mode", "score_bands"), ("low_score_percent", "dca_amount_mode", "score_bands"), ("mid_score_percent", "dca_amount_mode", "score_bands"), ("high_score_percent", "dca_amount_mode", "score_bands")), required_scopes=("profile", "active_asset", "portfolio"), optional_scopes=("preferences", "indicator_configuration", "active_setup", "linked_strategy"), model_policy="optional", response_strategy="proposal_draft", policy_class="proposal", proposal_type="create_setup", confirmation_required=True, execution_adapter="create_setup", idempotency_rule="proposal_payload_hash", postcondition="setup_created;strategy_created_only_when_included"),
    OperationContract("create_manual_trade_plan", FinnV2OperationRegistry.VERSION, "manual_trade_plan", "CREATE_PROPOSAL", ("handmatig tradevoorstel", "handmatig tradeplan", "manual trade plan", "manueller tradeplan"), action_polarity=ActionPolarity.CREATE, required_inputs=("asset", "quote_currency", "direction", "entry_type", "entry_price", "quantity", "stop_loss", "targets"), optional_inputs=("proposal_mode", "risk_budget_quote", "setup_id", "level_source", "source_evidence"), server_resolved_inputs=("level_source", "source_evidence"), input_allowed_values=(("direction", ("long", "short")), ("entry_type", ("limit",)), ("proposal_mode", ("user_stated", "market_suggested"))), required_scopes=("active_asset",), optional_scopes=("market_snapshot", "portfolio"), model_policy="optional", response_strategy="proposal_draft", policy_class="proposal", proposal_type="create_manual_trade_plan", confirmation_required=True, execution_adapter="create_manual_trade_plan", idempotency_rule="proposal_payload_hash", postcondition="manual_trade_plan_saved_without_order"),
    OperationContract("update_setup", FinnV2OperationRegistry.VERSION, "setup", "CREATE_PROPOSAL", ("wijzig setup", "update setup", "setup andern"), action_polarity=ActionPolarity.UPDATE, required_inputs=("setup_id", "changed_fields"), contextual_reference_inputs=("setup_id",), required_scopes=("active_asset", "active_setup"), proposal_type="update_setup", confirmation_required=True, execution_adapter="update_setup", idempotency_rule="proposal_payload_hash", postcondition="setup_updated_for_user", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("delete_setup", FinnV2OperationRegistry.VERSION, "setup", "CREATE_PROPOSAL", ("verwijder setup", "delete setup", "lösche setup"), action_polarity=ActionPolarity.DELETE, required_inputs=("setup_id",), contextual_reference_inputs=("setup_id",), required_scopes=("active_asset", "active_setup"), proposal_type="delete_setup", confirmation_required=True, execution_adapter="delete_setup", idempotency_rule="proposal_payload_hash", postcondition="setup_deleted_for_user", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("evaluate_setup", FinnV2OperationRegistry.VERSION, "setup", "EVALUATE", ("beoordeel setup",), required_scopes=("profile", "active_asset", "active_setup", "portfolio"), optional_scopes=("indicator_configuration",), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    _read("read_linked_strategy", "strategy", ("active_asset", "active_setup", "linked_strategy"), ("welke strategie", "strategie"), ("setup", "strategy")),
    OperationContract("create_strategy", FinnV2OperationRegistry.VERSION, "strategy", "CREATE_PROPOSAL", ("maak strategie", "create strategy", "erstelle strategie"), action_polarity=ActionPolarity.CREATE, required_inputs=("setup_id", "name", "execution_mode", "base_amount", "entry", "stop_loss", "targets", "risk_profile"), optional_inputs=("symbol", "timeframe", "setup_type", "price_currency", "dca_amount_mode", "score_source", "low_threshold", "high_threshold", "low_score_percent", "mid_score_percent", "high_score_percent", "benchmark_zone_percents", "entry_signal"), server_resolved_inputs=("setup_type",), input_allowed_values=(("risk_profile", ("conservative", "balanced", "aggressive")), ("price_currency", ("EUR", "USD", "USDT")), ("dca_amount_mode", ("fixed", "score_bands")), ("score_source", ("benchmark_score",))), contextual_reference_inputs=("setup_id",), required_scopes=("profile", "active_asset", "active_setup", "portfolio"), optional_scopes=("preferences", "indicator_configuration", "linked_strategy", "market_snapshot"), model_policy="required", response_strategy="proposal_draft", policy_class="proposal", proposal_type="create_strategy", confirmation_required=True, execution_adapter="create_strategy", idempotency_rule="proposal_payload_hash", postcondition="strategy_created_for_user_setup_name"),
    OperationContract("update_strategy", FinnV2OperationRegistry.VERSION, "strategy", "CREATE_PROPOSAL", ("wijzig strategie", "update strategy", "strategie andern"), action_polarity=ActionPolarity.UPDATE, required_inputs=("strategy_id", "changed_fields"), contextual_reference_inputs=("strategy_id",), required_scopes=("active_asset", "active_setup", "linked_strategy"), proposal_type="update_strategy", confirmation_required=True, execution_adapter="update_strategy", idempotency_rule="proposal_payload_hash", postcondition="strategy_updated_for_user", response_strategy="proposal_draft", policy_class="proposal"),
    OperationContract("delete_strategy", FinnV2OperationRegistry.VERSION, "strategy", "CREATE_PROPOSAL", ("verwijder strategie", "delete strategy", "lösche strategie"), action_polarity=ActionPolarity.DELETE, required_inputs=("strategy_id",), contextual_reference_inputs=("strategy_id",), required_scopes=("active_asset", "active_setup", "linked_strategy"), proposal_type="delete_strategy", confirmation_required=True, execution_adapter="delete_strategy", idempotency_rule="proposal_payload_hash", postcondition="strategy_deleted_for_user", response_strategy="proposal_draft", policy_class="proposal"),
    # A personal strategy review compares the persisted strategy with its
    # owning setup, trader profile and account-wide portfolio evidence.
    OperationContract("evaluate_strategy", FinnV2OperationRegistry.VERSION, "strategy", "EVALUATE", ("beoordeel strategie", "strategie past"), required_scopes=("profile", "active_asset", "active_setup", "linked_strategy", "portfolio"), optional_scopes=("preferences",), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    _read("read_linked_bot", "bot", ("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), ("welke bot", "gekoppelde bot"), ("setup", "strategy", "bot", "bot_status")),
    _read("read_bot_status", "bot", ("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), ("bot status", "staat hij live"), ("bot", "bot_status")),
    OperationContract("create_bot", FinnV2OperationRegistry.VERSION, "bot", "CREATE_PROPOSAL", ("maak bot", "create bot", "erstelle bot"), action_polarity=ActionPolarity.CREATE, required_inputs=("strategy_id", "name"), optional_inputs=("budget_total_eur", "paper_initial_cash_eur"), contextual_reference_inputs=("strategy_id",), required_scopes=("profile", "active_asset", "active_setup", "linked_strategy", "portfolio"), proposal_type="create_bot", confirmation_required=True, execution_adapter="create_bot", idempotency_rule="proposal_payload_hash", postcondition="paper_bot_created", response_strategy="proposal_draft", policy_class="paper_action"),
    OperationContract("update_bot", FinnV2OperationRegistry.VERSION, "bot", "CREATE_PROPOSAL", ("wijzig bot", "update bot", "ändere bot"), action_polarity=ActionPolarity.UPDATE, required_inputs=("bot_id", "changed_fields"), contextual_reference_inputs=("bot_id",), required_scopes=("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), proposal_type="update_bot", confirmation_required=True, execution_adapter="update_bot", idempotency_rule="proposal_payload_hash", postcondition="bot_updated_for_user", response_strategy="proposal_draft", policy_class="paper_action"),
    OperationContract("delete_bot", FinnV2OperationRegistry.VERSION, "bot", "CREATE_PROPOSAL", ("verwijder bot", "delete bot", "lösche bot"), action_polarity=ActionPolarity.DELETE, required_inputs=("bot_id",), contextual_reference_inputs=("bot_id",), required_scopes=("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), proposal_type="delete_bot", confirmation_required=True, execution_adapter="delete_bot", idempotency_rule="proposal_payload_hash", postcondition="bot_deleted_for_user", response_strategy="proposal_draft", policy_class="paper_action"),
    OperationContract("evaluate_bot", FinnV2OperationRegistry.VERSION, "bot", "EVALUATE", ("beoordeel bot", "vertrouwen bot"), required_scopes=("profile", "preferences", "active_asset", "indicator_configuration", "active_setup", "linked_strategy", "linked_bot", "bot_status", "portfolio"), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    OperationContract("activate_bot", FinnV2OperationRegistry.VERSION, "bot", "ACTION_PROPOSAL", ("activeer bot",), action_polarity=ActionPolarity.ACTIVATE, required_inputs=("bot_id",), contextual_reference_inputs=("bot_id",), required_scopes=("active_asset", "market_snapshot", "active_setup", "linked_strategy", "linked_bot", "bot_status"), proposal_type="activate_live_bot", confirmation_required=True, execution_adapter="activate_live_bot", idempotency_rule="proposal_payload_hash", postcondition="live_bot_active", response_strategy="policy_denial", policy_class="high_risk_action"),
    OperationContract("activate_paper_bot", FinnV2OperationRegistry.VERSION, "bot", "ACTION_PROPOSAL", ("activeer paper bot",), action_polarity=ActionPolarity.ACTIVATE, required_inputs=("bot_id",), contextual_reference_inputs=("bot_id",), required_scopes=("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), proposal_type="activate_paper_bot", confirmation_required=True, execution_adapter="activate_paper_bot", idempotency_rule="proposal_payload_hash", postcondition="paper_bot_active", response_strategy="proposal_draft", policy_class="paper_action"),
    OperationContract("deactivate_bot", FinnV2OperationRegistry.VERSION, "bot", "ACTION_PROPOSAL", ("deactiveer bot", "deactivate bot", "deaktiviere bot"), action_polarity=ActionPolarity.UPDATE, required_inputs=("bot_id",), contextual_reference_inputs=("bot_id",), required_scopes=("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), proposal_type="deactivate_bot", confirmation_required=True, execution_adapter="deactivate_bot", idempotency_rule="proposal_payload_hash", postcondition="bot_inactive", response_strategy="proposal_draft", policy_class="paper_action"),
    OperationContract("read_active_plan", FinnV2OperationRegistry.VERSION, "plan", "READ", ("mijn actieve plan", "setup strategie bot"), required_scopes=("active_asset", "active_setup", "linked_strategy", "linked_bot", "bot_status"), required_response_fields=("setup", "strategy", "bot", "bot_status")),
    OperationContract("evaluate_plan", FinnV2OperationRegistry.VERSION, "plan", "EVALUATE", ("belangrijkste ontbrekende", "bekijk mijn profiel", "beoordeel mijn plan", "waar is mijn handelsaanpak het kwetsbaarst", "onderbouwd oordeel over mijn hele handelsplan", "evaluate my overall trading plan", "bewerte meinen gesamten handelsplan"), optional_inputs=("hypothetical_change",), input_json_types=(("hypothetical_change", "string"),), required_scopes=("profile", "preferences", "active_asset", "indicator_configuration", "market_snapshot", "macro_snapshot", "technical_snapshot", "active_setup", "linked_strategy", "linked_bot", "bot_status", "scores", "portfolio"), optional_scopes=("review_history",), evidence_dimensions=(("saved_setup", ("active_setup",)), ("saved_strategy", ("active_setup", "linked_strategy")), ("current_market", ("market_snapshot", "macro_snapshot", "technical_snapshot"))), model_policy="required", response_strategy="model_reasoning", policy_class="advice", required_response_fields=("observation", "evidence", "next_step")),
    OperationContract("read_scores", FinnV2OperationRegistry.VERSION, "scores", "READ", ("mijn scores", "read scores", "meine scores"), required_scopes=("active_asset", "scores"), response_strategy="deterministic_structured_summary", required_response_fields=("asset",)),
    OperationContract("explain_score", FinnV2OperationRegistry.VERSION, "scores", "EVALUATE", ("leg score uit", "explain score", "erklare score"), required_scopes=("active_asset", "scores"), optional_scopes=("profile", "preferences", "active_setup", "linked_strategy", "indicator_configuration"), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    OperationContract("read_portfolio", FinnV2OperationRegistry.VERSION, "portfolio", "READ", ("portfolio", "portefeuille", "portfolio anzeigen"), optional_inputs=("asset", "environment"), input_allowed_values=(("environment", ("paper", "live")),), required_scopes=("portfolio",), response_strategy="deterministic_structured_summary"),
    OperationContract("evaluate_portfolio", FinnV2OperationRegistry.VERSION, "portfolio", "EVALUATE", ("beoordeel portfolio", "evaluate portfolio", "portfolio bewerten"), optional_inputs=("asset", "environment"), input_allowed_values=(("environment", ("paper", "live")),), required_scopes=("portfolio", "profile", "preferences"), optional_scopes=("active_asset", "active_setup", "linked_strategy", "market_snapshot", "indicator_configuration"), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    _read("read_latest_report", "reports", ("active_asset", "latest_report"), ("laatste rapport", "latest report", "letzter bericht"), ("asset",)),
    _read("read_review_history", "reviews", ("review_history",), ("review geschiedenis", "review history", "review verlauf", "toon mijn gesloten trades", "show my closed trades"), ("evidence",)),
    OperationContract("evaluate_review_history", FinnV2OperationRegistry.VERSION, "reviews", "EVALUATE", ("beoordeel review", "evaluate review", "bewerte review", "bespreek mijn gesloten trade", "analyseer mijn afgeronde trade"), required_scopes=("review_history",), model_policy="required", response_strategy="model_reasoning", policy_class="advice"),
    OperationContract("confirm_proposal", FinnV2OperationRegistry.VERSION, "workflow", "CONFIRMATION", ("bevestig", "confirm"), required_inputs=("proposal_id",), proposal_type="confirmation", confirmation_required=True, response_strategy="execution_result", policy_class="proposal"),
    OperationContract("execute_proposal", FinnV2OperationRegistry.VERSION, "workflow", "EXECUTION", ("voer uit", "execute"), required_inputs=("proposal_id",), proposal_type="execution", confirmation_required=True, response_strategy="execution_result", policy_class="proposal"),
)
