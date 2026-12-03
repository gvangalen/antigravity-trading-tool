"""Channel-neutral FINN tool surface backed by the canonical operation registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.domain.finn_v2_setup_input_catalog import FinnV2SetupInputCatalog
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService

from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.services.finn_v2_tool_registry_service import FinnV2ToolRegistryService


# These names are a presentation of existing read scopes and action contracts,
# not a second definition of required inputs or execution policy.
_READ_SCOPES: dict[str, tuple[str, ...]] = {
    "get_my_profile_and_risk_style": ("profile", "preferences"),
    "get_profile_portfolio_and_bots": ("profile", "portfolio"),
    "get_active_asset_context": ("active_asset", "watchlist"),
    "get_active_plan_and_strategy": ("active_setup", "linked_strategy"),
    "get_market_snapshot": ("market_snapshot", "macro_snapshot"),
    "get_indicator_snapshot": ("indicator_configuration",),
    "get_current_technical_snapshot": ("technical_snapshot",),
    "get_portfolio_and_exposure": ("portfolio",),
    "get_saved_bots": ("portfolio",),
    "get_decision_history": ("review_history", "latest_report"),
}

# All personal coaching entry points start with the same owner-bound account
# context. A market-specific question may append score and quote reads after
# this base, but must not silently use a thinner personal memory contract.
_PERSONAL_CONTEXT_READS = (
    "read_profile", "read_portfolio", "read_saved_setup_inventory",
    "read_watchlist", "read_confirmed_lessons",
)

_PROPOSAL_OPERATIONS: dict[str, tuple[str, ...]] = {
    "save_trader_profile_proposal": ("save_trader_profile",),
    "create_manual_trade_plan_proposal": ("create_manual_trade_plan",),
    "create_or_update_trade_plan_proposal": (
        "create_setup", "update_setup", "delete_setup",
        "create_strategy", "update_strategy", "delete_strategy",
    ),
    "create_indicator_proposal": (
        "create_indicator_configuration", "update_indicator_configuration",
        "delete_indicator_configuration",
    ),
    "create_dca_plan_proposal": ("create_setup",),
    "manage_asset_watchlist_proposal": (
        "select_asset", "watchlist_add", "watchlist_remove",
    ),
    "manage_paper_bot_proposal": (
        "create_bot", "update_bot", "deactivate_bot", "delete_bot", "activate_paper_bot",
    ),
}

_FORBIDDEN_MODEL_FIELDS = frozenset({
    "user_id", "owner_user_id", "tenant_id", "proposal_id", "execution_id",
    "confirmation_id", "idempotency_key", "run_id", "conversation_id",
    "setup_id", "strategy_id", "bot_id",
})
_SERVER_RESOLVED_ENTITY_FIELDS = frozenset({"setup_id", "strategy_id", "bot_id"})


class FinnResponsesToolError(ValueError):
    """A model-selected tool or its arguments failed the server-side boundary."""

    def __init__(self, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.details = details or {}


@dataclass(frozen=True)
class FinnResponsesToolCall:
    name: str
    operation_id: str | None
    inputs: dict[str, Any]
    read_tools: tuple[str, ...]
    required_inputs: tuple[str, ...]
    missing_inputs: tuple[str, ...]
    draft_intent: str | None = None
    evaluation_operation_id: str | None = None
    answer_mode: str | None = None
    setup_names: tuple[str, ...] = ()
    target_reference: str | None = None
    personal_context_reads: tuple[str, ...] = ()
    primary_read_tools: tuple[str, ...] = ()


class FinnResponsesToolCatalog:
    def __init__(
        self, registry: FinnV2OperationRegistry | None = None, *, individual_proposals: bool = False,
    ) -> None:
        self.registry = registry or FinnV2OperationRegistry()
        self.individual_proposals = individual_proposals
        self.proposal_operations = (
            {f"propose_{operation_id}": (operation_id,)
             for operations in _PROPOSAL_OPERATIONS.values() for operation_id in operations}
            if individual_proposals else _PROPOSAL_OPERATIONS
        )
        self.read_definitions = {
            tool.name: tool for tool in FinnV2ToolRegistryService().list_tools()
        }
        scope_bindings: dict[str, str] = {}
        for contract in self.registry.list():
            for scope, read_tool in contract.scope_tool_bindings:
                scope_bindings[scope] = read_tool
        self.read_tools = {
            name: tuple(scope_bindings[scope] for scope in scopes)
            for name, scopes in _READ_SCOPES.items()
        }
        # The score's price indicator can be older than the latest quote.
        # Keep a separately dated market read beside plan and score evidence
        # so a coach comparing the plan with today's market cannot mistake
        # that historical indicator measurement for the latest price.
        self.read_tools["get_active_plan_and_strategy"] += (
            "read_asset_scores", "read_market_snapshot",
            "read_linked_bot", "read_bot_status",
        )
        # A price or configured-indicator read can be used to answer a question
        # about that indicator's score. Carry the same verified Score 2.0 row
        # that Analyse uses instead of leaving the model to infer absence.
        self.read_tools["get_market_snapshot"] += ("read_asset_scores",)
        self.read_tools["get_indicator_snapshot"] += ("read_asset_scores",)
        # Collection reads have a distinct typed read adapter. They do not
        # add a new action/evaluation operation to the sealed registry matrix.
        self.read_tools["get_saved_setup_inventory"] = ("read_saved_setup_inventory",)
        self.read_tools["get_profile_portfolio_and_bots"] = ("read_profile", "read_portfolio")
        # A bounded, owner-scoped view of what FINN actually knows about the
        # trader. Confirmed lessons come from the existing review read; raw
        # conversation text is not promoted to a durable preference.
        self.read_tools["get_personal_coaching_context"] = _PERSONAL_CONTEXT_READS
        self.read_tools["get_personal_asset_outlook"] = _PERSONAL_CONTEXT_READS
        self.read_tools["get_forward_returns"] = ("read_active_asset", "read_forward_returns")
        self.read_tools["get_saved_setup"] = ("read_active_setup", "read_asset_scores")
        self.read_tools["get_current_asset_scores"] = ("read_active_asset", "read_asset_scores")
        self.read_tools["get_setup_market_matches"] = ("read_setup_market_matches",)
        self.read_tools["get_linked_strategies"] = ("read_active_setup", "read_linked_strategies")
        # An explicitly named closed-trade dossier needs only its owner-scoped
        # review, not the unrelated daily report bundled in decision history.
        # A closed trade question often asks for the resulting cash and open
        # exposure in the same turn. Both reads are owner-scoped and read-only.
        self.read_tools["get_closed_trade_review"] = ("read_review_history", "read_portfolio")
        self.evaluation_contracts = {
            contract.operation_id: contract
            for contract in self.registry.list()
            if contract.supported and contract.mode == "EVALUATE"
            and contract.model_policy == "required" and contract.required_scopes
        }
        for operations in _PROPOSAL_OPERATIONS.values():
            for operation_id in operations:
                contract = self.registry.require_supported(operation_id)
                if contract.mode not in {"CREATE_PROPOSAL", "ACTION_PROPOSAL"}:
                    raise FinnResponsesToolError("proposal_binding_is_not_an_action_contract")

    def proposal_tool_for_operation(self, operation_id: str) -> str:
        for name, operations in self.proposal_operations.items():
            if operation_id in operations:
                return name
        raise FinnResponsesToolError("guided_operation_not_in_tool_catalog")

    def definitions(
        self, *, guided_operation_id: str | None = None,
        retry_target_domain: str | None = None,
        retry_operation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        definitions: list[dict[str, Any]] = []
        definitions.append({
            "type": "function",
            "name": "ask_for_clarification",
            "description": (
                "Use only when a specific choice or user-provided detail is necessary to answer the "
                "current question and cannot be obtained from FINN read tools. Ask one short natural "
                "question. For a genuine choice, you may include two or three short answer choices "
                "that are explicitly named in the question and grounded in owner-scoped reads or "
                "neutral interpretations of the user's request. Omit choices when unsure. "
                "If a general yes/no boundary can be answered without that detail, "
                "answer it directly and ask the detail only if needed afterward. Do not use "
                "this for unavailable market data; state that limitation instead."
            ),
            "strict": False,
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "One user-facing question without internal fields or IDs."},
                    "reason": {"type": "string", "enum": ["choice_required", "user_detail_required"]},
                    "choices": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 3},
                },
                "required": ["question", "reason"],
                "additionalProperties": False,
            },
        })
        for name, read_tools in self.read_tools.items():
            description = " ".join(self.read_definitions[tool].description for tool in read_tools)
            if name == "get_active_asset_context":
                description += (
                    " Returns the resolved asset symbol and its context source separately from "
                    "watchlist membership. A selected asset does not imply an owned position, "
                    "a fresh market quote, or a trading recommendation."
                )
            if name == "get_my_profile_and_risk_style":
                description += (
                    " Call only when the answer needs this user's saved profile or risk style. "
                    "A general explanation of a trading concept does not need this read. "
                    "Optional trader_context is user-written coaching preference, not proof of a saved trade rule, "
                    "account balance or market fact. "
                    "This returns preferences, not a judgment about whether a specific plan "
                    "or proposed amount fits them; use the registry-backed evaluate_plan "
                    "tool for that assessment."
                )
            if name == "get_profile_portfolio_and_bots":
                description += (
                    " Use for a question combining the owner's profile or BTC focus with "
                    "portfolio cash, invested positions, bot limits, or an illustrative "
                    "allocation. Read the full owner portfolio without an asset filter; "
                    "distinguish total Paper cash from each bot's Paper cash and budget "
                    "limit. A preference does not prove personal suitability."
                )
            if name == "get_personal_coaching_context":
                description += (
                    " Use for an open question about what FINN knows about this trader, "
                    "their trading behavior, or how their saved plans and past confirmed "
                    "reflections should shape coaching. Read only the owner's saved profile, "
                    "portfolio, setup inventory, watchlist and at most five latest "
                    "active user-confirmed lessons from across all time. "
                    "A confirmed_lesson is the user's own reflection, not a proven pattern "
                    "or a current trading rule. Name the period and evidence count before "
                    "claiming repeated behavior; if none match, say only that none was "
                    "found in this bounded selection, not that none exists in the account. "
                    "Do not infer preferences from chat text or treat Paper cash as invested."
                )
            if name == "get_personal_asset_outlook":
                description += (
                    " Use for an open personal opinion about one named asset. The server reads "
                    "the owner's profile, full portfolio, saved setups and watchlist first, "
                    "then reads the score, latest quote and setup matches only for a verified "
                    "single market. If several pairs remain possible, ask which pair the trader "
                    "means; do not silently use the workspace pair. Ground the answer in one "
                    "relevant saved preference and plan when present. A profile preference or "
                    "benchmark score alone does not establish an entry or a suitable trade."
                )
            if name == "get_active_plan_and_strategy":
                description += (
                    " Returns one selected saved setup, its linked strategy, the current "
                    "source-verified Score 2.0 components, a separately dated latest "
                    "market quote, and the linked bot's latest dated decision and safety "
                    "reason for that setup's asset, not a list "
                    "or a suitability assessment. For a question only asking which bot is linked "
                    "to a strategy, use get_saved_bots to read the owner's bot rows directly. "
                    "If the benchmark is unavailable, its "
                    "current match is unknown; do not treat missing components as zero. "
                    "The strategy name is a label: execution_mode and dca_amount_mode, "
                    "not the name, determine whether its amount is fixed or score-based. "
                    "The setup's saved_market_condition is derived from persisted score bounds: "
                    "an exact preset is a real eligibility filter, not merely description text. "
                    "A matching scheduled DCA day still does not guarantee a purchase. "
                    "For only a saved setup's market, macro or technical score boundaries, "
                    "use get_saved_setup: those fields are on the setup and do not require a strategy. "
                    "For a single saved DCA plan, read this tool to verify its base amount, score bands "
                    "and a hypothetical planned amount; those fields belong to the linked strategy. "
                    "The returned dca_score_bands are calculated by the execution curve engine: "
                    "from_score_inclusive includes the exact threshold, while to_score_exclusive does not. "
                    "Use the returned planned_amount for a hypothetical score instead of guessing the boundary. "
                    "For all saved setups, counts, or questions about which of several setups has a field, "
                    "use get_saved_setup_inventory instead. "
                    "Use it for listing settings or static arithmetic from saved entry, "
                    "stop and targets. If the user asks whether the complete plan fits "
                    "their goals or risk style, use evaluate_plan instead; this read alone "
                    "cannot establish suitability or a current trade signal."
                )
            if name == "get_saved_setup":
                description += (
                    " Read one owner-scoped saved setup by its name, including its market, macro "
                    "and technical minimum and maximum score boundaries. The derived "
                    "saved_market_condition identifies an exact preset such as Onder druk "
                    "as a saved eligibility condition; description is only the user's free-text "
                    "background. The read also includes current source-verified Score 2.0 "
                    "components for the resolved asset, so an unavailable benchmark leaves "
                    "the current setup match unknown. These are setup fields, "
                    "independent of how many strategies are linked. Do not read or choose a strategy "
                    "to answer a question only about these setup fields."
                )
            if name == "get_indicator_snapshot":
                description += (
                    " Read the owner's saved indicator configuration, including its stored "
                    "weight, for the exact requested trading pair. This is the tool for a "
                    "question about a saved Volume weight; a setup read cannot provide it. "
                    "When two quote currencies are requested, call this tool once for each "
                    "explicit quote_currency and keep their results separate."
                )
            if name == "get_saved_bots":
                description += (
                    " Read the owner's saved bot rows directly, including name, asset, "
                    "linked strategy and setup names, execution mode, operational_status, is_active and is_live "
                    "flags and budget limit. Use this when asked which bot is linked to a strategy, "
                    "which plan a named bot follows, or whether "
                    "a saved bot is Paper or Live; no strategy selection is needed. Match an "
                    "explicitly named bot against the returned owner-scoped rows. If several "
                    "bots could match, ask which one. is_live=false means Paper even when "
                    "is_active=true. operational_status=paused means the saved bot is paused, "
                    "not deleted or broken. Use the matching row's mode for manual versus automatic; "
                    "do not infer it from Paper status. The budget is a limit, not available cash."
                )
            if name == "get_portfolio_and_exposure":
                description += (
                    " Set environment=live when the user asks about their real broker account "
                    "or Live bots, and environment=paper for virtual Paper holdings. "
                    "If the user did not select one, leave environment null and do not add "
                    "Paper and Live money together."
                )
            if name == "get_current_asset_scores":
                description += (
                    " Read the owner's current market, macro and technical component scores "
                    "for one asset using the same source verification as Analyse. "
                    "reported_scores is null for each unavailable component; "
                    "component_source_status describes score verification, not necessarily "
                    "the age of a current market quote. A score_rebuild_pending component "
                    "has saved score evidence that no longer matches the latest "
                    "configuration or observation; check indicator source ages separately. "
                    "Stale_source means its indicator source "
                    "itself is too old. Explain these states in plain language without "
                    "printing internal status codes; component_status_explanation gives "
                    "the plain meaning. component_indicator_source_status "
                    "shows freshness for each configured indicator; component_source_observed_at "
                    "contains each configured indicator's actual source moment when available. "
                    "oldest_indicator_source_observed_at names the oldest observed configured indicator source. "
                    "When describing a score as current, give this source moment as well; "
                    "a fresh market quote does not make every indicator observation new. "
                    "The read result's checked_at is when source freshness was verified; "
                    "as_of is the daily report date, not the check time. "
                    "A missing score is not zero. "
                    "benchmark_score is null unless all three components are fresh. "
                    "Do not present historical stored scores as current. "
                    "If the question compares a recent price quote with a missing Market score, "
                    "read this tool and get_market_snapshot; neither read alone establishes both facts."
                )
            if name == "get_market_snapshot":
                description += (
                    " Use this for both current prices and last known provider-dated prices, "
                    "including stale ones. A stale measurement may be reported with its source "
                    "moment and stale status, but cannot establish a current trading price. "
                    "A missing FX rate does not erase the asset's own quote. "
                    "The market snapshot is a quote measurement, not a Score 2.0 category "
                    "score. Its as_of is the provider's source moment; an absent source moment "
                    "means quote freshness is unknown. A fresh quote does not verify a saved "
                    "Market score, and a pending Market score does not make the quote stale. "
                    "For a question comparing quote freshness with Score 2.0 availability, "
                    "also read get_current_asset_scores. "
                    "Present measured values in ordinary rounded form, without binary-float artifacts."
                )
            if name == "get_forward_returns":
                description += (
                    " Use for questions about historical weekly, monthly, quarterly or yearly returns. "
                    "The current period is partial. These are historical observations, not forward predictions. "
                    "The stored rows are keyed by asset only; their exact quote currency is unverified. "
                    "Do not describe them as the candles or exact pair in TradingView."
                )
            if name == "get_saved_setup_inventory":
                description += (
                    " Returns an owner-scoped collection, optionally filtered by asset and timeframe; "
                    "each setup row also names its owner-scoped linked strategies and bots, "
                    "including each bot's strategy relation and execution mode. An empty link list "
                    "means no saved link was returned for that setup. "
                    "For one explicitly named DCA setup with answer_mode=explain, FINN also reads its "
                    "linked strategy so the saved amount rule can be explained. "
                    "the typed complete flag reports whether repository pagination truncated it. "
                    "Use for all setup names, counts and comparisons, including a follow-up about "
                    "'those three' after listing setups. For a comparison of exactly two "
                    "user-selected setups, the server also reads each linked strategy and reports "
                    "its availability separately. A general list read includes relationship names "
                    "but does not select an active setup or fetch detailed strategy fields. "
                    "For a comparison, provide answer_mode=compare and "
                    "the two user-named setup names in setup_names. The server resolves names to "
                    "owner-scoped records; do not invent an ID or replace one named setup with another. "
                    "When the user chooses one linked strategy for a comparison, pass its exact "
                    "name in strategy_name; FINN checks its owner and setup relation."
                )
            if name == "get_setup_market_matches":
                description += (
                    " Use for questions about which of the user's setups currently matches measured "
                    "market conditions or deserves attention. Distinguish benchmark_score, weighted "
                    "by the owner's current Analyse preferences, from each setup's weighted fit to its "
                    "saved score ranges. Neither establishes an entry trigger, strategy readiness "
                    "or permission to trade. reported_scores include only components whose "
                    "sources are currently verified, matching Analyse. Use "
                    "component_source_status and as_of to explain that distinction. The saved "
                    "score boundaries are in each match's conditions even when no match can be scored. "
                    "If source_status is not available, explain the data gap."
                )
            if name == "get_linked_strategies":
                description += (
                    " Use when the user asks which or how many strategies belong to one saved setup. "
                    "Returns every owner-scoped linked strategy, without silently choosing one. "
                    "Pass the setup name visible in this request; for a follow-up, use the prior "
                    "verified setup reference. Do not substitute a different setup."
                )
            properties = {
                "asset": {"type": ["string", "null"], "description": "Asset named by the user, if any."},
                "timeframe": {"type": ["string", "null"], "description": "A real timeframe such as 4H or 1D, never an object name."},
            }
            if name in {"get_current_asset_scores", "get_setup_market_matches",
                        "get_market_snapshot", "get_forward_returns", "get_saved_setup", "get_active_plan_and_strategy",
                        "get_personal_asset_outlook",
                        "get_indicator_snapshot", "get_current_technical_snapshot"}:
                properties["quote_currency"] = {
                    "type": ["string", "null"], "enum": ["EUR", "USDT", None],
                    "description": "Only the quote currency explicitly chosen by the user; the server resolves the market ID.",
                }
            if name in {"get_closed_trade_review", "get_personal_coaching_context"}:
                # Both reads use owner-scoped records. The review selector is
                # server-resolved; the broad coaching view must not inherit a
                # workspace asset that hides other personal context.
                properties = {}
            if name in {"get_portfolio_and_exposure", "get_saved_bots", "get_profile_portfolio_and_bots"}:
                properties["environment"] = {
                    "type": ["string", "null"], "enum": ["paper", "live", None],
                    "description": "Use live for the user's real broker account and paper for virtual bots; null when the user did not specify either.",
                }
            if name in {"get_active_plan_and_strategy", "get_linked_strategies", "get_saved_setup"}:
                properties.update({
                    "setup_name": {"type": ["string", "null"],
                                   "description": "Saved setup name explicitly selected by the user. FINN resolves ownership server-side."},
                    "reference": {"type": ["string", "null"],
                                  "enum": ["current_request", "previous_response", None],
                                  "description": "Use previous_response only to revisit the owner-scoped setup read in the preceding verified answer."},
                })
            if name == "get_active_plan_and_strategy":
                properties.update({
                    "strategy_name": {"type": ["string", "null"],
                                      "description": "Saved strategy name explicitly selected by the user, only when named in the latest request. FINN verifies its owner and setup link."},
                })
            if name == "get_saved_setup_inventory":
                properties.update({
                    "answer_mode": {"type": ["string", "null"],
                                    "enum": ["list", "compare", "explain", None]},
                    "setup_names": {"type": ["array", "null"],
                                    "items": {"type": "string"},
                                    "description": "Exactly the user-named setups to compare, or null when listing."},
                    "strategy_name": {"type": ["string", "null"],
                                      "description": "One strategy explicitly named by the user for a comparison. FINN binds it to its owner-scoped setup."},
                })
            definitions.append({
                "type": "function",
                "name": name,
                "description": description,
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": list(properties),
                    "additionalProperties": False,
                },
            })
        definitions.append({
            "type": "function",
            "name": "get_open_dca_draft",
            "description": (
                "Read the latest owner-scoped, unconfirmed DCA proposal in this conversation. "
                "Use for questions about its staffel, base amount or hypothetical score, "
                "including follow-ups after a coach answer. This is a draft, not a saved plan "
                "or an instruction to buy. If a benchmark component is missing, Smart DCA "
                "cannot compute a planned amount and must hold."
            ),
            "strict": True,
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        })
        definitions.append({
            "type": "function",
            "name": "get_open_plan_draft",
            "description": (
                "Read the owner's current unconfirmed guided plan concept in this conversation. "
                "Use when the user asks which fields have already been collected or which are "
                "still missing. This read does not create, revise, or save a proposal."
            ),
            "strict": True,
            "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        })
        for contract in self.evaluation_contracts.values():
            optional_properties = {}
            if "environment" in contract.optional_inputs:
                optional_properties["environment"] = {
                    "type": "string", "enum": ["paper", "live"],
                    "description": "The explicitly requested portfolio environment.",
                }
            if "hypothetical_change" in contract.optional_inputs:
                optional_properties["hypothetical_change"] = {
                    "type": "string",
                    "description": (
                        "A change the user is considering, quoted as a hypothetical scenario. "
                        "It is not a saved plan, an instruction to write, or proof of suitability."
                    ),
                }
            definitions.append({
                "type": "function",
                "name": contract.operation_id,
                "description": (
                    f"Read-only evidence collection for {contract.semantic_description or contract.operation_id} "
                    "Use for a personal assessment, not merely to list saved settings. "
                    "General coaching about a hypothetical stop, position size, or trading "
                    "impulse needs no personal assessment; answer it directly unless the user "
                    "asks you to judge a specific saved plan. "
                    "A request only for static arithmetic from already saved levels "
                    "belongs to the owner-scoped plan/strategy read, not this assessment. "
                    "FINN collects the registry-required sources; missing or stale sources limit the judgment. "
                    "If the user proposes a change, pass it as hypothetical_change when this contract allows it. "
                    "This tool cannot modify stored objects or execute actions."
                ),
                "strict": False,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "asset": {"type": "string", "description": "Asset explicitly named by the user, if any."},
                        "timeframe": {"type": "string", "description": "Timeframe explicitly named by the user, if any."},
                        **optional_properties,
                    },
                    "additionalProperties": False,
                },
            })
        for name, operations in self.proposal_operations.items():
            if guided_operation_id and guided_operation_id not in operations:
                continue
            contracts = [
                self.registry.require_supported(operation_id)
                for operation_id in operations
                if (not guided_operation_id or operation_id == guided_operation_id)
                and (not retry_operation_id or operation_id == retry_operation_id)
                and (not retry_target_domain or self.registry.require_supported(operation_id).domain == retry_target_domain)
            ]
            if not contracts:
                continue
            variants: list[dict[str, Any]] = []
            for contract in contracts:
                field_types: dict[str, str] = {}
                for field in contract.input_fields:
                    if field in _FORBIDDEN_MODEL_FIELDS or field in contract.server_resolved_inputs:
                        continue
                    field_type = contract.input_json_type(field)
                    if field_type is None:
                        raise FinnResponsesToolError(f"registry_input_type_missing:{contract.operation_id}:{field}")
                    field_types[field] = field_type
                properties: dict[str, Any] = {
                    "operation_id": {"type": "string", "enum": [contract.operation_id]},
                    "draft_intent": {
                        "type": "string", "enum": ["new", "revise"],
                        "description": "Revise only a pending draft in this conversation.",
                    },
                    "inputs": {
                        "type": "object",
                        "description": (
                            "Put requested edits inside changed_fields."
                            if "changed_fields" in contract.input_fields
                            else "Supply only known fields; FINN asks for missing inputs."
                        ),
                        "properties": {
                            field: {
                                "type": field_type,
                                **({"items": {"type": "number"}, "minItems": 5, "maxItems": 5}
                                   if field == "benchmark_zone_percents" else {}),
                                **({"enum": list(contract.allowed_values_for(field))}
                                   if contract.allowed_values_for(field) else {}),
                            }
                            for field, field_type in sorted(field_types.items())
                        },
                        "additionalProperties": False,
                    },
                }
                if contract.operation_id == "save_trader_profile":
                    from backend.domain.finn_trader_profile_action_contract import PROFILE_FIELD_OPTIONS

                    properties["inputs"]["description"] = (
                        "Use only preferences the user has stated in this conversation or explicitly "
                        "confirmed from their saved profile. Do not infer risk tolerance, experience, "
                        "asset focus, or a trading rule from a broad goal. Ask for missing details; "
                        "a confirmed profile is not a saved setup or an order."
                    )
                    properties["inputs"]["properties"]["profile_fields"] = {
                        "type": "object",
                        "description": "Only the exact preferences the user wants to save or change.",
                        "properties": {
                            key: {"type": "array", "items": {"type": "string", "enum": values},
                                  "minItems": 0, "maxItems": 3}
                            for key, values in PROFILE_FIELD_OPTIONS.items()
                        } | {"trader_context": {"type": "string", "maxLength": 1000}},
                        "minProperties": 1,
                        "additionalProperties": False,
                    }
                required = ["operation_id", "inputs", "draft_intent"]
                if contract.operation_id == "create_bot":
                    properties["target_reference"] = {
                        "type": "string",
                        "enum": ["confirmed_previous_plan", "other_saved_plan", "unspecified"],
                        "description": (
                            "Use confirmed_previous_plan when the user means the plan just saved "
                            "in this conversation; other_saved_plan for a different saved plan; "
                            "unspecified when no target relationship is stated. This does not supply an ID."
                        ),
                    }
                    required.append("target_reference")
                variants.append({
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                })
            definitions.append({
                "type": "function",
                "name": name,
                "description": "Target saved object types: "
                + ", ".join(sorted({contract.domain for contract in contracts}))
                + ". Use this as the first tool for an explicit request to change one of these objects; "
                "related parent or child objects are context, not the mutation target. "
                "Prepare, never execute, a confirmation-required FINN proposal only when "
                "the user explicitly asks to create, change, or delete a saved object. A question about "
                "whether an action fits a plan or what it would mean is a read/evaluation request, "
                "not permission to draft a change. Contracts: "
                + "; ".join(
                    f"{contract.operation_id}: {contract.semantic_description or contract.operation_id} "
                    f"Required model inputs: "
                    f"{', '.join(field for field in contract.required_inputs if field not in _FORBIDDEN_MODEL_FIELDS) or 'none'}. "
                    f"FINN resolves server-side: "
                    f"{', '.join(field for field in contract.required_inputs if field in _FORBIDDEN_MODEL_FIELDS) or 'none'}. "
                    f"Model-supplied fields allowed for this operation: "
                    f"{', '.join(field for field in contract.input_fields if field not in _FORBIDDEN_MODEL_FIELDS) or 'none'}. "
                    + (
                        "This update contract requires changed_fields as one object containing only the "
                        "requested changes; do not put create fields at the top level."
                        if "changed_fields" in contract.input_fields else ""
                    )
                    for contract in contracts
                )
                + " Include every required input explicitly present in the user's request. "
                "Leave genuinely missing inputs out so FINN can ask for them. "
                "Do not put an object's natural name into a different input field to stand in for a "
                "server-resolved object ID; FINN resolves owner-scoped object references from the user message. "
                "Use draft_intent=revise only when changing an unconfirmed proposal draft in this conversation; "
                "updating an existing saved object is draft_intent=new. "
                "For create_setup, a DCA setup may be saved without a strategy when the user explicitly "
                "defers the amount or strategy. In that case leave amount fields out; cadence and any "
                "explicit total-benchmark setup eligibility bounds belong to the setup. Smart-DCA "
                "amount bands belong to a later strategy and are not setup eligibility bounds.",
                "strict": False,
                "parameters": {
                    "type": "object",
                    "properties": {"payload": variants[0] if len(variants) == 1 else {"oneOf": variants}},
                    "required": ["payload"],
                    "additionalProperties": False,
                },
            })
        if guided_operation_id:
            guided_name = self.proposal_tool_for_operation(guided_operation_id)
            return [definition for definition in definitions if definition["name"] == guided_name]
        if retry_target_domain:
            return [definition for definition in definitions if self.is_proposal_tool(definition["name"])]
        return definitions

    def is_proposal_tool(self, name: str) -> bool:
        return name in self.proposal_operations

    def validate(self, name: str, arguments: dict[str, Any]) -> FinnResponsesToolCall:
        if not isinstance(arguments, dict):
            raise FinnResponsesToolError("tool_arguments_invalid")
        if name == "answer_directly":
            if set(arguments).difference({"uses_previous_response"}) or any(
                not isinstance(value, bool) for value in arguments.values()
            ):
                raise FinnResponsesToolError("direct_answer_arguments_invalid")
            return FinnResponsesToolCall(name, None, arguments, (), (), ())
        if name == "ask_for_clarification":
            if set(arguments).difference({"question", "reason", "choices"}) or not {"question", "reason"}.issubset(arguments):
                raise FinnResponsesToolError("clarification_arguments_invalid")
            question = arguments["question"]
            if (
                not isinstance(question, str) or not 8 <= len(question.strip()) <= 240
                or not question.strip().endswith("?")
                or any(token in question.casefold() for token in ("operation_id", "setup_id", "strategy_id", "bot_id", "required_inputs"))
                or arguments["reason"] not in {"choice_required", "user_detail_required"}
            ):
                raise FinnResponsesToolError("clarification_question_invalid")
            inputs = {"question": question.strip(), "reason": arguments["reason"]}
            choices = arguments.get("choices")
            if arguments["reason"] == "choice_required" and isinstance(choices, list) and 2 <= len(choices) <= 3:
                normalized = [item.strip() for item in choices if isinstance(item, str)]
                if (
                    len(normalized) == len(choices)
                    and all(1 <= len(item) <= 80 and "\n" not in item and "?" not in item for item in normalized)
                    and len({item.casefold() for item in normalized}) == len(normalized)
                    and all(item.casefold() in question.casefold() for item in normalized)
                ):
                    inputs["choices"] = normalized
            return FinnResponsesToolCall(name, None, inputs, (), (), ())
        if name in {"get_open_dca_draft", "get_open_plan_draft"}:
            if arguments:
                raise FinnResponsesToolError("draft_read_arguments_invalid")
            return FinnResponsesToolCall(name, None, {}, (), (), ())
        if name in self.read_tools or name in self.evaluation_contracts:
            allowed = {"asset", "timeframe"}
            if name in {"get_current_asset_scores", "get_setup_market_matches",
                        "get_market_snapshot", "get_forward_returns", "get_saved_setup", "get_active_plan_and_strategy",
                        "get_personal_asset_outlook",
                        "get_indicator_snapshot", "get_current_technical_snapshot"}:
                allowed.add("quote_currency")
            if name in {"get_closed_trade_review", "get_personal_coaching_context"}:
                allowed = set()
            if name in {"get_portfolio_and_exposure", "get_saved_bots", "get_profile_portfolio_and_bots"}:
                allowed.add("environment")
            if name in self.evaluation_contracts:
                allowed.update(self.evaluation_contracts[name].optional_inputs)
            if name in {"get_active_plan_and_strategy", "get_linked_strategies", "get_saved_setup"}:
                allowed.update({"setup_name", "reference"})
            if name == "get_active_plan_and_strategy":
                allowed.add("strategy_name")
            if name == "get_saved_setup_inventory":
                allowed.update({"answer_mode", "setup_names", "strategy_name"})
            if set(arguments).difference(allowed):
                raise FinnResponsesToolError("read_arguments_invalid")
            raw_names = arguments.get("setup_names")
            if raw_names is not None and (
                name != "get_saved_setup_inventory" or not isinstance(raw_names, list)
                or len(raw_names) > 2 or any(not isinstance(item, str) or not item.strip() for item in raw_names)
            ):
                raise FinnResponsesToolError("read_arguments_invalid")
            if any(value is not None and not isinstance(value, str)
                   for key, value in arguments.items() if key != "setup_names"):
                raise FinnResponsesToolError("read_arguments_invalid")
            answer_mode = arguments.get("answer_mode")
            if answer_mode is not None and answer_mode not in {"list", "compare", "explain"}:
                raise FinnResponsesToolError("read_answer_mode_invalid")
            supplied = {
                key: value.strip() for key, value in arguments.items()
                if key not in {"answer_mode", "setup_names"} and isinstance(value, str) and value.strip()
            }
            if len(supplied.get("hypothetical_change", "")) > 500:
                raise FinnResponsesToolError("read_arguments_invalid")
            if "reference" in supplied and supplied["reference"] not in {"current_request", "previous_response"}:
                raise FinnResponsesToolError("read_reference_invalid")
            if "environment" in supplied and supplied["environment"] not in {"paper", "live"}:
                raise FinnResponsesToolError("read_environment_invalid")
            if "timeframe" in supplied:
                canonical_timeframe = FinnV2SetupInputCatalog.canonical_timeframe(supplied["timeframe"])
                if canonical_timeframe is None:
                    raise FinnResponsesToolError("read_timeframe_invalid")
                supplied["timeframe"] = canonical_timeframe
            if name in self.evaluation_contracts:
                contract = self.evaluation_contracts[name]
                return FinnResponsesToolCall(
                    name, None, supplied, contract.tool_names, (), (),
                    evaluation_operation_id=name,
                )
            return FinnResponsesToolCall(
                name, None, supplied, self.read_tools[name], (), (),
                answer_mode=answer_mode,
                setup_names=tuple(item.strip() for item in (raw_names or [])),
            )
        operations = self.proposal_operations.get(name)
        if operations is None:
            raise FinnResponsesToolError("tool_unknown")
        if set(arguments) == {"payload"} and isinstance(arguments["payload"], dict):
            arguments = arguments["payload"]
        if set(arguments).difference({"operation_id", "inputs", "draft_intent", "target_reference"}):
            raise FinnResponsesToolError("proposal_arguments_invalid")
        draft_intent = arguments.get("draft_intent")
        if draft_intent is not None and draft_intent not in {"new", "revise"}:
            raise FinnResponsesToolError("proposal_draft_intent_invalid")
        operation_id = arguments.get("operation_id")
        if operation_id not in operations:
            recommended_tool = (
                self.proposal_tool_for_operation(operation_id)
                if isinstance(operation_id, str)
                and any(operation_id in bound for bound in self.proposal_operations.values())
                else None
            )
            raise FinnResponsesToolError(
                "operation_not_allowed_for_tool",
                details={"recommended_tool_name": recommended_tool} if recommended_tool else {},
            )
        contract = self.registry.require_supported(operation_id)
        target_reference = arguments.get("target_reference")
        if target_reference is not None and (
            operation_id != "create_bot"
            or target_reference not in {"confirmed_previous_plan", "other_saved_plan", "unspecified"}
        ):
            raise FinnResponsesToolError("proposal_target_reference_invalid")
        supplied = arguments.get("inputs")
        if not isinstance(supplied, dict):
            raise FinnResponsesToolError("proposal_inputs_invalid")
        if set(supplied).intersection(contract.server_resolved_inputs):
            raise FinnResponsesToolError("server_resolved_input_in_model_arguments")
        if (_FORBIDDEN_MODEL_FIELDS - _SERVER_RESOLVED_ENTITY_FIELDS).intersection(supplied):
            raise FinnResponsesToolError("server_owned_identity_in_model_arguments")
        # A model may echo an ID returned by a read tool, but it cannot select
        # the write target. The existing owner-scoped resolver chooses it anew.
        supplied = {field: value for field, value in supplied.items() if field not in _SERVER_RESOLVED_ENTITY_FIELDS}
        if set(supplied).difference(contract.input_fields):
            raise FinnResponsesToolError(
                "proposal_input_not_in_action_contract",
                details={
                    "operation_id": operation_id,
                    "allowed_inputs": [field for field in contract.input_fields if field not in _FORBIDDEN_MODEL_FIELDS],
                    "required_inputs": list(contract.required_inputs),
                },
            )
        # Responses can emit placeholders for fields it could not infer. They
        # are not supplied contract values and must not advance guided state.
        supplied = {
            field: value for field, value in supplied.items()
            if value not in (None, "", [], {})
            and not (field in contract.required_inputs and type(value) in {int, float} and value == 0)
        }
        supplied = {
            field: FinnV2OperationStateService._canonical_input(field, value) or value
            for field, value in supplied.items()
        }
        for field, value in supplied.items():
            field_type = contract.input_json_type(field)
            valid = {
                "string": lambda item: isinstance(item, str),
                "integer": lambda item: type(item) is int,
                "number": lambda item: type(item) in {int, float},
                "boolean": lambda item: type(item) is bool,
                "object": lambda item: isinstance(item, dict),
                "array": lambda item: isinstance(item, list),
            }[field_type](value)
            if not valid:
                raise FinnResponsesToolError(f"proposal_input_type_invalid:{field}")
            allowed_values = contract.allowed_values_for(field)
            if allowed_values and value not in allowed_values:
                raise FinnResponsesToolError(
                    f"proposal_input_value_invalid:{field}",
                    details={"field": field, "allowed_values": list(allowed_values)},
                )
        if name == "create_dca_plan_proposal" and supplied.get("setup_type") is not None and str(supplied["setup_type"]).casefold() != "dca":
            alternatives = [
                tool_name for tool_name, allowed in self.proposal_operations.items()
                if tool_name != name and operation_id in allowed
            ]
            raise FinnResponsesToolError(
                "dca_tool_requires_dca_setup_contract",
                details={"recommended_tool_name": alternatives[0]} if len(alternatives) == 1 else {},
            )
        required = contract.required_inputs_for(supplied)
        missing = tuple(field for field in required if supplied.get(field) in (None, "", [], {}))
        return FinnResponsesToolCall(
            name, operation_id, dict(supplied), (), required, missing, draft_intent,
            target_reference=target_reference,
        )
