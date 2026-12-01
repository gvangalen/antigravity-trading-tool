from __future__ import annotations

import asyncio
import logging
import re
from types import SimpleNamespace
from time import monotonic
from typing import Awaitable, Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from backend.infrastructure.repositories.finn_v2_orchestrator_repository import FinnV2OrchestratorRepository
from backend.infrastructure.repositories.finn_v2_conversation_repository import FinnV2ConversationRepository
from backend.infrastructure.repositories.finn_v2_run_repository import FinnV2RunRepository
from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository
from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import FinnV2RuntimeContractRepository
from backend.infrastructure.repositories.finn_v2_trace_repository import FinnV2TraceRepository
from backend.domain.finn_v2_contract import normalize_interaction_mode
from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.schemas.finn_v2_orchestrator_schema import LifecyclePhaseOutcome, ORCHESTRATOR_VERSION, RequestAnalysisResult
from backend.services.finn_v2_domain_requirement_service import FinnV2DomainRequirementService
from backend.services.finn_v2_entity_resolution_service import FinnV2EntityResolutionService
from backend.services.finn_v2_flag_service import FinnV2FlagService
from backend.services.finn_v2_orchestrator_outcome_service import FinnV2OrchestratorOutcomeService
from backend.services.finn_v2_policy_engine_service import FinnV2PolicyEngineService
from backend.services.finn_v2_reasoning_service import FinnV2ReasoningService
from backend.services.finn_v2_response_verifier_service import FinnV2ResponseVerifierService, FinnV2VerifierRejected
from backend.services.finn_v2_request_analysis_service import FinnV2RequestAnalysisService
from backend.services.finn_v2_risk_classification_service import FinnV2RiskClassificationService
from backend.services.finn_v2_tool_execution_service import FinnV2ToolExecutionService
from backend.services.finn_v2_tool_plan_service import FinnV2ToolPlanService
from backend.services.ai_usage_observability_service import ai_usage_context
from backend.services.platform_metrics import increment_execution_safety_counter, record_latency_sample
from backend.services.asset_catalog_service import mentioned_catalog_symbols, resolve_catalog_symbol
from backend.services.finn_v2_request_preprocessor_service import FinnV2RequestPreprocessorService
from backend.services.finn_v2_responses_front_door import (
    _explicit_current_levels_strategy_concept, _explicit_fresh_create_operation_request,
)


logger = logging.getLogger(__name__)


class FinnV2OrchestratorService:
    @staticmethod
    def _selected_feed_context(_prior_context: dict, feed_item: dict) -> dict:
        """Discard prior plan lineage when a user selects a new feed item."""
        # The previous conversation remains in its own persisted record. Its
        # selected object is irrelevant to the new, explicit feed selection.
        event = {
            "event_type": feed_item.get("event_type"),
            "subject_type": feed_item.get("subject_type"),
            "subject_id": feed_item.get("subject_id"),
            "symbol": feed_item.get("symbol"),
            "subject": (feed_item.get("evidence") or {}).get("subject"),
            "read_only_context": True,
            "action_authorized": False,
        }
        if feed_item.get("id"):
            event["item_id"] = str(feed_item["id"])
        for key in ("target_type", "target_id", "target_name"):
            value = (feed_item.get("evidence") or {}).get(key)
            if value is not None:
                event[key] = value
        return {"feed_event": event}

    def __init__(
        self,
        session: AsyncSession,
        *,
        flag_service: Optional[FinnV2FlagService] = None,
        complete_placeholder: Optional[Callable[..., Awaitable[None]]] = None,
        phase_transition: Optional[Callable[..., Awaitable[None]]] = None,
        selector_started: Optional[Callable[[], Awaitable[None]]] = None,
        selection_persisted: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        self.session = session
        self.flags = flag_service or FinnV2FlagService()
        self.runs = FinnV2RunRepository(session)
        self.runtime_contracts = FinnV2RuntimeContractRepository(session)
        self.traces = FinnV2TraceRepository(session)
        self.results = FinnV2OrchestratorRepository(session)
        self.conversations = FinnV2ConversationRepository(session)
        self.analysis = FinnV2RequestAnalysisService()
        self.requirements = FinnV2DomainRequirementService()
        self.entities = FinnV2EntityResolutionService(session)
        self.tool_plans = FinnV2ToolPlanService()
        self.tools = FinnV2ToolExecutionService(session, self.flags)
        self.outcomes = FinnV2OrchestratorOutcomeService()
        self.policy = FinnV2PolicyEngineService(session, self.flags)
        self.risk = FinnV2RiskClassificationService()
        self.reasoning = FinnV2ReasoningService(session, flag_service=self.flags)
        self.verifier = FinnV2ResponseVerifierService(session, flag_service=self.flags)
        self.complete_placeholder = complete_placeholder
        self.phase_transition = phase_transition
        self.selector_started = selector_started
        self.selection_persisted = selection_persisted
        self.phase_outcome: Optional[LifecyclePhaseOutcome] = None

    @staticmethod
    def _contract_operation_state_view(execution_view: dict) -> dict:
        """Derive action state only from the persisted runtime contract."""
        guided_state = dict(execution_view.get("guided_state") or {})
        if guided_state.get("status") == "cancelled":
            return guided_state
        missing_inputs = list(execution_view.get("missing_inputs") or [])
        action_contract = dict(execution_view.get("action_contract") or {})
        operation_state = {
            "operation_id": execution_view.get("operation_id"),
            "contract_version": action_contract.get("version"),
            "collected_inputs": dict(execution_view.get("supplied_inputs") or {}),
            "missing_required_inputs": missing_inputs,
            "next_missing_input": missing_inputs[0] if missing_inputs else None,
        }
        if guided_state.get("operation_id") == operation_state["operation_id"]:
            # A provider-backed prerequisite may be discovered after the
            # registry fields are complete. Preserve that run-scoped choice,
            # while newer contract inputs (including verified entity IDs)
            # remain authoritative over the saved guided projection.
            from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService

            collected = {**dict(guided_state.get("collected_inputs") or {}),
                         **operation_state["collected_inputs"]}
            contextual_missing = [
                field for field in guided_state.get("missing_required_inputs") or []
                if field not in missing_inputs
                and FinnV2OperationStateService._is_missing(collected.get(field))
            ]
            all_missing = [*missing_inputs, *contextual_missing]
            operation_state.update({
                "collected_inputs": collected,
                "missing_required_inputs": all_missing,
                "next_missing_input": (
                    guided_state.get("next_missing_input")
                    if guided_state.get("next_missing_input") in all_missing
                    else all_missing[0] if all_missing else None
                ),
                "status": (
                    guided_state.get("status") if all_missing
                    else "complete" if guided_state.get("status") == "collecting"
                    else guided_state.get("status")
                ),
                "input_sources": dict(guided_state.get("input_sources") or {}),
                "setup_options": (
                    list(guided_state.get("setup_options") or [])
                    if "setup_id" in all_missing else []
                ),
            })
            if (operation_state["operation_id"] == "save_trader_profile"
                    and guided_state.get("onboarding_profile_discovery") is True):
                # Keep the server-started onboarding question attached to the
                # sealed guided draft across the next conversation turn.
                operation_state["onboarding_profile_discovery"] = True
            profile_fields = operation_state["collected_inputs"].get("profile_fields")
            if (operation_state["operation_id"] == "save_trader_profile"
                    and guided_state.get("explicit_profile_note_addition") is True
                    and isinstance(profile_fields, dict)
                    and set(profile_fields) == {"trader_context"}):
                operation_state["explicit_profile_note_addition"] = True
        reference_kind = str(execution_view.get("conversation_reference_kind") or "")
        lineage_state = dict(execution_view.get("lineage_state") or {})
        if reference_kind == "previous_verified_response":
            lineage = dict(lineage_state.get("last_verified_context") or {})
            if lineage.get("run_id"):
                operation_state.update({
                    "previous_verified_response_id": lineage.get("verified_response_id"),
                    "previous_verified_run_id": lineage.get("run_id"),
                    "previous_verified_operation_id": lineage.get("operation_id"),
                    "previous_verified_conclusion": lineage.get("conclusion"),
                    "previous_verified_response": lineage.get("response"),
                    "previous_evidence_refs": list(lineage.get("evidence_refs") or []),
                    "resolved_entities": dict(lineage.get("resolved_entities") or {}),
                })
        elif reference_kind in {"previous_released_response", "previous_degraded_response"}:
            degraded = dict(lineage_state.get("last_degraded_context") or {})
            if degraded.get("run_id"):
                operation_state.update({
                    "previous_degraded_run_id": degraded.get("run_id"),
                    "previous_degraded_operation_id": degraded.get("operation_id"),
                    "previous_degraded_released_response": dict(degraded.get("released_response") or {}),
                    "previous_degraded_released_sections": list(degraded.get("released_response_sections") or []),
                    "previous_degraded_evidence_scopes": list(degraded.get("evidence_scopes") or []),
                    "previous_evidence_refs": list(degraded.get("evidence_refs") or []),
                    "resolved_entities": dict(degraded.get("resolved_entities") or {}),
                })
            else:
                released = dict(lineage_state.get("last_released_context") or {})
                if released.get("run_id"):
                    operation_state.update({
                        "previous_released_run_id": released.get("run_id"),
                        "previous_released_operation_id": released.get("operation_id"),
                        "previous_released_conclusion": released.get("conclusion"),
                        "previous_released_response": released.get("response"),
                        "previous_evidence_refs": list(released.get("evidence_refs") or []),
                        "resolved_entities": dict(released.get("resolved_entities") or {}),
                    })
        elif reference_kind == "previous_safe_terminal":
            terminal = dict(lineage_state.get("last_safe_terminal_context") or {})
            if terminal.get("run_id"):
                operation_state.update({
                    "previous_safe_terminal_run_id": terminal.get("run_id"),
                    "previous_safe_terminal_operation_id": terminal.get("operation_id"),
                    "previous_safe_terminal_reason": terminal.get("terminal_reason"),
                })
        if operation_state.get("operation_id") in {"create_setup", "create_strategy"}:
            operation_state.update({
                "original_request": guided_state.get("original_request"),
                "guided_user_messages": list(guided_state.get("guided_user_messages") or []),
                "guided_history_truncated": bool(guided_state.get("guided_history_truncated")),
            })
        return operation_state

    @staticmethod
    def _contextual_inputs_from_snapshot(*, snapshot, execution_view: dict) -> dict:
        """Use only this run's user-scoped evidence for declared ID slots."""
        action_contract = dict(execution_view.get("action_contract") or {})
        operation_id = str(action_contract.get("operation_id") or "")
        if not operation_id:
            return {}
        from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

        contract = FinnV2OperationRegistry().require_supported(operation_id)
        wanted = set(contract.contextual_reference_inputs)
        if not wanted or snapshot is None:
            return {}
        entity_fields = {"setup": "setup_id", "strategy": "strategy_id", "bot": "bot_id"}
        values = {}
        for node in getattr(snapshot, "nodes", []) or []:
            field = entity_fields.get(str(getattr(node, "entity_type", "")))
            if field not in wanted or field in values or str(getattr(node, "availability", "")) != "available":
                continue
            payload = getattr(node, "payload", None)
            facts = payload.dict() if hasattr(payload, "dict") else dict(payload or {})
            value = facts.get(field) or getattr(node, "entity_id", None)
            if value is None:
                continue
            try:
                values[field] = int(value)
            except (TypeError, ValueError):
                continue
        return values

    async def _resolve_explicit_action_references(
        self,
        *,
        user_id: int,
        message: str,
        analysis,
        conversation_context: dict,
        workspace_hints: Optional[dict] = None,
        client_context: Optional[dict] = None,
        model_selected: bool = False,
    ):
        """Resolve one owner-scoped target before any lifecycle consumer.

        The action registry remains the input-schema authority. The canonical
        entity target is separate metadata that READ and action contracts use
        alike; only a contract-declared ID slot is copied into supplied input.
        """
        request_plan = getattr(analysis, "request_plan", None)
        operation_id = getattr(request_plan, "operation_id", None)
        if request_plan is None or not operation_id:
            return analysis
        from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

        contract = FinnV2OperationRegistry().require_supported(operation_id)
        operation_state = dict(getattr(request_plan, "operation_state", {}) or {})
        collected_inputs = dict(operation_state.get("collected_inputs") or {})
        unbound_current_levels = bool(
            model_selected and operation_id == "create_strategy"
            and _explicit_current_levels_strategy_concept(message)
            and dict(conversation_context.get("active_guided_operation") or {}).get("operation_id")
            != "create_strategy"
        )
        explicit_bot_strategy_choice = None
        if operation_id == "create_bot" and operation_state.get("target_choice_required"):
            # The first turn's semantic reference is deliberately unresolved.
            # On a later guided turn, only a unique strategy name written by
            # the user and found within this owner's records can unlock it.
            prior_guided = dict(conversation_context.get("active_guided_operation") or {})
            if not prior_guided.get("target_choice_required"):
                return analysis
            raw_choice = message.strip().rstrip(".!?").strip()
            if raw_choice.casefold() in {"nee", "no", "stop", "annuleer", "cancel"}:
                return analysis
            literal_choice = raw_choice.strip(" \t\r\n\"'“”‘’").casefold()
            try:
                owner_strategies = await self.entities._entity_candidates(
                    user_id=user_id, entity_type="strategy",
                )
                named = [
                    dict(row) for row in owner_strategies
                    if str(row.get("name") or "").strip().casefold() == literal_choice
                ]
                if len(named) != 1:
                    return analysis
                explicit_bot_strategy_choice = int(
                    named[0].get("id") or named[0].get("strategy_id")
                )
            except (ValueError, TypeError, LookupError):
                return analysis
            collected_inputs.pop("strategy_id", None)
        if (
            operation_id == "create_bot"
            and conversation_context.get("strict_immediate_action_lineage")
            and any(phrase in message.casefold() for phrase in (
                "zojuist", "net aangemaakt", "net aangemaakte", "net gemaakt",
                "net gemaakte", "just created", "recently created",
            ))
            and "strategy_id" in list(operation_state.get("missing_required_inputs") or [])
        ):
            # A temporal reference without a valid immediate action must
            # clarify. Do not let owner candidates or older conversation
            # lineage silently supply a strategy in a second resolution pass.
            return analysis
        selectors = {
            **{
                field: collected_inputs[field]
                for field in ("setup_id", "strategy_id", "bot_id")
                if collected_inputs.get(field) is not None
            },
            **dict(getattr(request_plan, "referenced_entities", {}) or {}),
        }
        current_asset = (
            getattr(analysis, "explicit_asset", None)
            or getattr(request_plan, "target_asset", None)
        )
        if current_asset:
            selectors["asset"] = current_asset
            selectors["asset_source"] = getattr(request_plan, "target_asset_source", None)
        operation_targets = {
            "read_active_setup": "setup",
            "evaluate_setup": "setup",
            "update_setup": "setup",
            "delete_setup": "setup",
            "read_linked_strategy": "strategy",
            "evaluate_strategy": "strategy",
            "update_strategy": "strategy",
            "delete_strategy": "strategy",
            "read_linked_bot": "bot",
            "read_bot_status": "bot",
            "evaluate_bot": "bot",
            "update_bot": "bot",
            "deactivate_bot": "bot",
            "delete_bot": "bot",
        }
        entity_type = operation_targets.get(operation_id)
        correction = dict(conversation_context.get("proposal_correction_result") or {})
        if entity_type and correction.get("target_change_requested"):
            # A corrected target cannot inherit an ID or name from the
            # superseded card or a model guess. Only a name visible in this
            # turn may resolve; otherwise the owner chooses again.
            collected_inputs.pop(f"{entity_type}_id", None)
            selectors.pop(f"{entity_type}_id", None)
            selectors.pop(f"{entity_type}_name", None)
            selectors["require_explicit_name"] = True
        message_asset = FinnV2RequestPreprocessorService._asset_from_text(message)
        pending_choice = dict(conversation_context.get("responses_clarification") or {})
        guided_asset = FinnV2RequestPreprocessorService._asset_from_text(
            str(conversation_context.get("guided_target_asset_constraint") or "")
        )
        if not guided_asset and pending_choice:
            guided_asset = FinnV2RequestPreprocessorService._asset_from_text(
                str(pending_choice.get("original_message") or "")
            )
        if guided_asset and entity_type:
            selectors["asset_constraint"] = guided_asset
            selectors["asset"] = guided_asset
            selectors["asset_source"] = "guided_target_scope"
            selectors["require_explicit_name"] = True
            current_asset = guided_asset
        if message_asset and entity_type and not guided_asset:
            # This turn's catalog asset outranks a prior page or plan.
            current_asset = message_asset
            selectors["asset"] = message_asset
            selectors["asset_source"] = "explicit_message"
        canonical_target = None
        # A few historical unit doubles intentionally replace the entire tool
        # pipeline and pass ``object()`` instead of an AsyncSession. Production
        # always has ``execute`` and must always cross this resolution boundary.
        can_query_entities = callable(getattr(self.session, "execute", None))
        is_collection_read = (
            operation_id == "read_active_setup"
            and self.entities.is_setup_collection_request(message)
        )
        all_assets_collection = (
            is_collection_read
            and self.entities.is_all_assets_collection_request(message)
        )
        if is_collection_read:
            selectors["setup_collection_requested"] = True
            if all_assets_collection:
                # Explicit collection scope outranks an implicit active-workspace
                # asset. Leaving the asset absent makes the owner collection the
                # canonical target instead of silently narrowing it to BTC.
                current_asset = None
                selectors.pop("asset", None)
                selectors.pop("asset_source", None)
            if can_query_entities:
                collection = await self.entities.resolve_target_collection(
                    user_id=user_id,
                    entity_type="setup",
                    asset=current_asset,
                )
                selectors["canonical_target_collection"] = collection.dict()
        if entity_type and can_query_entities and not is_collection_read:
            canonical_target = await self.entities.resolve_canonical_target(
                user_id=user_id,
                entity_type=entity_type,
                selector=selectors,
                message=message,
                conversation_context=conversation_context,
                workspace_hints=workspace_hints,
                client_context=client_context,
            )
            if canonical_target.resolution_status != "resolved":
                selectors["target_resolution"] = {
                    "status": canonical_target.resolution_status,
                    "entity_type": canonical_target.entity_type,
                    "candidate_names": canonical_target.candidate_names,
                    "source": canonical_target.source,
                }
            else:
                target_dict = canonical_target.dict()
                selectors[f"{entity_type}_id"] = canonical_target.entity_id
                selectors[f"{entity_type}_name"] = canonical_target.display_name
                # Parent identities belong to the same owner-validated target
                # graph. They must replace stale conversation/workspace ids so
                # every downstream tool reads one internally consistent graph.
                for relation_field in ("setup_id", "strategy_id", "bot_id"):
                    relation_value = (canonical_target.relation or {}).get(relation_field)
                    if relation_value is not None:
                        selectors[relation_field] = relation_value
                selectors["canonical_entity_target"] = target_dict
        try:
            resolved = await self.entities.resolve_contract_reference_inputs(
                user_id=user_id,
                selector=selectors,
                required_inputs=contract.required_inputs,
                message=message,
                operation_id=operation_id,
            )
        except LookupError as exc:
            # An owner-scoped name can be absent or ambiguous. That is a
            # clarification outcome, not a lifecycle exception. Preserve the
            # registry operation while preventing any proposal for a guessed
            # related object.
            code = str(exc)
            if code not in {
                "setup_ambiguous", "strategy_ambiguous", "bot_ambiguous",
                "entity_not_found", "setup_not_resolved", "strategy_not_resolved",
            }:
                raise
            selectors["target_resolution"] = {
                "status": "ambiguous" if code.endswith("_ambiguous") else "not_found",
                "entity_type": "setup" if code.startswith("setup_") else (
                    "bot" if code.startswith("bot_") else "strategy"
                ),
                "candidate_names": [],
                "source": "owner_scoped_reference",
            }
            resolved = {}
        if (
            operation_id == "create_strategy"
            and re.match(r"^\s*noem\s+(?:die|de|deze)\s+strategie\b", message, re.I)
            and not re.search(
                r"\b(?:voor|bij|aan)\s+(?:(?:mijn|de|het|een)\s+)?(?:setup|plan)\b",
                message, re.I,
            )
            and dict(operation_state.get("input_sources") or {}).get("setup_id")
                == "verified_parent_setup"
        ):
            # A strategy name can contain an older setup's name. The parent
            # already came from an owner-scoped guided draft, so a second
            # name scan must not silently rebind this proposal.
            parent_id = collected_inputs.get("setup_id")
            if str(parent_id or "").isdigit() and await self.entities.setups.get_setup_by_id(
                int(parent_id), user_id,
            ):
                resolved["setup_id"] = int(parent_id)
        if explicit_bot_strategy_choice is not None:
            resolved["strategy_id"] = explicit_bot_strategy_choice
        if unbound_current_levels:
            # "Dat BTC-concept" supplies prices and an asset, but does not
            # identify a saved setup. Owner-scoped resolver and snapshot
            # context must not turn the most recent setup into its parent.
            resolved.pop("setup_id", None)
            selectors.pop("setup_id", None)
            collected_inputs.pop("setup_id", None)
        unresolved_guided_target = bool(
            guided_asset and entity_type and canonical_target is not None
            and canonical_target.resolution_status != "resolved"
        )
        if unresolved_guided_target:
            # A wrong-asset answer can contain an otherwise valid model or
            # conversation ID. The clarification must keep its target slot
            # open, including for the next clicked/free-text answer.
            target_slot = f"{entity_type}_id"
            collected_inputs.pop(target_slot, None)
            selectors.pop(target_slot, None)
            resolved.pop(target_slot, None)
        if (
            not resolved
            and canonical_target is None
            and "target_resolution" not in selectors
            and not is_collection_read
            and not unbound_current_levels
        ):
            return analysis
        supplied = {
            **collected_inputs,
            **resolved,
        }
        # The first proposal pass already parsed this quote unit from the
        # user's own text. Target binding reruns operation-state resolution
        # with an empty message for model-selected actions. Preserve only a
        # currency proven explicit in that first pass; an inferred model unit
        # must never enter the confirmation payload.
        explicit_price_currency = (
            {"price_currency": collected_inputs["price_currency"]}
            if operation_id == "create_strategy"
            and dict(operation_state.get("input_sources") or {}).get("price_currency") == "explicit"
            and collected_inputs.get("price_currency") in {"EUR", "USD", "USDT"}
            else {}
        )
        state = self.analysis.operation_state.resolve(
            contract=contract,
            message=(
                message
                if not model_selected or self.analysis.operation_state.pending_operation_id(conversation_context)
                else ""
            ),
            explicit_asset=getattr(analysis, "explicit_asset", None),
            conversation_context={} if unbound_current_levels else conversation_context,
            supplied_inputs=supplied,
            model_tool_inputs=model_selected,
            # Canonical resolver output is owner-scoped trusted context. It
            # must be allowed to satisfy an ID slot during disambiguation even
            # though arbitrary selector values are ignored on guided turns.
            derived_inputs={**resolved, **explicit_price_currency},
            verified_action_inputs=(
                {"strategy_id": collected_inputs["strategy_id"]}
                if operation_id == "create_bot"
                and dict(operation_state.get("input_sources") or {}).get("strategy_id") == "verified_action_result"
                and collected_inputs.get("strategy_id") is not None
                else None
            ),
        )
        resolved_operation_state = state.dict()
        if unbound_current_levels:
            resolved_operation_state["unbound_current_levels"] = True
        if operation_id == "create_strategy":
            previous_guided = dict(conversation_context.get("active_guided_operation") or {})
            if _explicit_fresh_create_operation_request(message) == "create_strategy":
                previous_guided = {}
            resolved_operation_state["original_request"] = (
                str(previous_guided.get("original_request") or "").strip()
                if previous_guided.get("operation_id") == operation_id
                else str(message or "").strip()
            )
        if unresolved_guided_target:
            target_slot = f"{entity_type}_id"
            collected = dict(resolved_operation_state.get("collected_inputs") or {})
            collected.pop(target_slot, None)
            sources = dict(resolved_operation_state.get("input_sources") or {})
            sources.pop(target_slot, None)
            provenance = dict(resolved_operation_state.get("input_provenance") or {})
            provenance.pop(target_slot, None)
            resolved_operation_state.update({
                "collected_inputs": collected,
                "input_sources": sources,
                "input_provenance": provenance,
                "missing_required_inputs": list(dict.fromkeys([
                    target_slot, *resolved_operation_state.get("missing_required_inputs", []),
                ])),
                "next_missing_input": target_slot,
                "status": "collecting",
            })
        if explicit_bot_strategy_choice is not None:
            resolved_operation_state["target_choice_required"] = False
        if model_selected and isinstance(operation_state.get("selection_diagnostic"), dict):
            resolved_operation_state["selection_diagnostic"] = operation_state["selection_diagnostic"]
            if explicit_bot_strategy_choice is not None:
                resolved_operation_state["selection_diagnostic"] = {
                    **resolved_operation_state["selection_diagnostic"],
                    "binding_guard_reason": "explicit_owner_choice",
                }
        request_plan = request_plan.copy(
            update={
                **({
                    "target_asset": None,
                    "target_asset_source": None,
                    "referenced_asset": None,
                } if all_assets_collection else {}),
                "referenced_entities": {**selectors, **resolved},
                "operation_state": resolved_operation_state,
                "missing_information": list(state.missing_required_inputs),
            }
        )
        return analysis.copy(
            update={
                "request_plan": request_plan,
                "explicit_setup_id": (None if unbound_current_levels else
                    (resolved.get("setup_id") or selectors.get("setup_id") or getattr(analysis, "explicit_setup_id", None))),
                "explicit_strategy_id": (resolved.get("strategy_id") or selectors.get("strategy_id") or getattr(analysis, "explicit_strategy_id", None)),
                "explicit_bot_id": (resolved.get("bot_id") or selectors.get("bot_id") or getattr(analysis, "explicit_bot_id", None)),
            }
        )

    async def execute_run(
        self,
        *,
        user_id: int,
        run_id: str,
        trace_id: str,
        analysis_override: RequestAnalysisResult | None = None,
    ):
        started = monotonic()
        run = await self.runs.get_by_id_for_user(run_id=run_id, user_id=user_id)
        if run is None:
            raise LookupError("FINN V2 run not found")
        if run.status != "planned":
            raise ValueError("orchestrator_run_invalid_state")
        if not self.flags.is_tool_registry_enabled() or not self.flags.is_state_assembly_enabled():
            raise ValueError("orchestrator_feature_disabled")

        await self._append_trace(
            run_id=run_id,
            user_id=user_id,
            trace_id=trace_id,
            event_type="orchestrator_started",
            payload_json={"run_id": run_id, "user_id": user_id, "orchestrator_version": ORCHESTRATOR_VERSION},
        )

        conversation_id = getattr(run, "conversation_id", None)
        conversation_context = await self._load_continuation_context(
            conversation_id=conversation_id,
            user_id=user_id,
            run_id=run_id,
            message=run.message,
            has_prior_run=(getattr(run, "client_context_json", {}) or {}).get(
                "_conversation_has_prior_run"
            ),
        )
        if _explicit_fresh_create_operation_request(run.message) == "create_strategy":
            # The selector already starts a new draft on this wording. The
            # orchestrator must drop the same old guided inputs and origin
            # before resolving the owner-scoped parent of the new strategy.
            conversation_context.pop("active_guided_operation", None)
            conversation_context.pop("operation_state", None)
            conversation_context.pop("responses_clarification", None)
        feed_item_id = str((getattr(run, "client_context_json", {}) or {}).get("feed_item_id") or "")
        if feed_item_id:
            from backend.services.finn_coach_feed_service import FinnCoachFeedService
            feed_item = await FinnCoachFeedService(self.session).detail(
                user_id=user_id, item_id=feed_item_id,
            )
            if feed_item is not None:
                # A feed click is an explicit new referent. Earlier plan
                # lineage must not compete with it in the selector; the chat
                # transcript remains intact and reasoning re-reads facts.
                conversation_context = self._selected_feed_context(
                    dict(conversation_context or {}), feed_item,
                )
        await self._record_phase_timestamp(run_id=run_id, phase="context_loaded")
        # Context is now an immutable plain mapping and ``run`` is loaded
        # with ``expire_on_commit=False``. Release this session's connection
        # before the synchronous selector provider call so an overdue model
        # response cannot exhaust the API's PostgreSQL pool and prevent later
        # requests from creating their own durable run/dispatch records.
        await self._commit_persistence_boundary(stage="before_selector_provider")
        # Selector quota is user-scoped. Without this context the OpenAI
        # boundary groups every lifecycle run into an unscoped global bucket,
        # allowing unrelated background/eval traffic to suppress user turns.
        if analysis_override is None:
            with ai_usage_context(
                entry_point="finn_v2_selector",
                purpose="finn_v2_selector",
                user_id=user_id,
            ):
                # Legacy callers retain their selector until the Responses
                # entrypoint supplies a registry-validated selection.
                if self.selector_started:
                    await self.selector_started()
                await self._record_phase_timestamp(run_id=run_id, phase="selector_started")
                analysis = await asyncio.wait_for(
                    self.analysis.analyze_async(
                        message=run.message,
                        workspace_hints=getattr(run, "workspace_hints_json", {}) or {},
                        client_context=getattr(run, "client_context_json", {}) or {},
                        conversation_context=conversation_context,
                        selector_timeout_seconds=self.flags.selector_provider_timeout_seconds(),
                        selector_max_output_tokens=self.flags.selector_max_output_tokens(),
                    ),
                    timeout=self.flags.selector_phase_deadline_seconds(),
                )
        else:
            selected_plan = analysis_override.request_plan
            if selected_plan is None or selected_plan.selector_source != "responses_tool_call":
                raise ValueError("responses_selection_not_registry_validated")
            selected_contract = FinnV2OperationRegistry().require_supported(selected_plan.operation_id or "")
            if (
                selected_plan.initial_operation_id != selected_contract.operation_id
                or selected_plan.operation_contract_version != selected_contract.version
                or selected_plan.interaction_mode != selected_contract.mode
                or set(selected_plan.referenced_entities).difference(selected_contract.input_fields)
            ):
                raise ValueError("responses_selection_contract_mismatch")
            if self.selector_started:
                await self.selector_started()
            await self._record_phase_timestamp(run_id=run_id, phase="selector_started")
            analysis = analysis_override
        await self._record_phase_timestamp(run_id=run_id, phase="selector_completed")
        request_plan = getattr(analysis, "request_plan", None)
        analysis = await self._resolve_explicit_action_references(
            user_id=user_id,
            message=run.message,
            analysis=analysis,
            conversation_context=conversation_context,
            workspace_hints=getattr(run, "workspace_hints_json", {}) or {},
            client_context=getattr(run, "client_context_json", {}) or {},
            model_selected=analysis_override is not None,
        )
        request_plan = getattr(analysis, "request_plan", None)
        await self.runtime_contracts.record_initial_intent(
            run_id=run_id,
            operation_id=(getattr(request_plan, "initial_operation_id", None) or getattr(request_plan, "operation_id", None) or analysis.output_contract or analysis.interaction_mode.lower()),
            requested_mode=analysis.interaction_mode,
        )
        # Persist the registry-approved final operation before any input,
        # scope, tool, policy or reasoning consumer reads the execution view.
        # A RequestPlan remains a derived transport value, never a mutable
        # second authority for an operation transition.
        await self.runtime_contracts.record_final_operation(
            run_id=run_id,
            operation_id=getattr(request_plan, "operation_id", None) or analysis.output_contract or analysis.interaction_mode.lower(),
            mode=analysis.interaction_mode,
            reason=getattr(request_plan, "operation_change_reason", None),
        )
        # The analysis boundary is the last place that can derive a target
        # from the current turn and its allowed context. Persist it before
        # tool planning so later phases cannot replace it with a stale
        # RequestPlan or workspace field.
        runtime_contract = await self.runtime_contracts.record_selection(
            run_id=run_id,
            canonical_target=getattr(request_plan, "target_asset", None),
            target_source=getattr(request_plan, "target_asset_source", None),
            original_target_text=getattr(request_plan, "referenced_asset", None),
            target_type="asset" if getattr(request_plan, "target_asset", None) else None,
            conversation_reference=getattr(request_plan, "conversation_reference", None),
            conversation_reference_kind=getattr(request_plan, "conversation_reference_kind", None),
            selector_provenance={
                "source": getattr(request_plan, "selector_source", None),
                "confidence": getattr(request_plan, "selector_confidence", None),
                "candidate_operation_ids": list(getattr(request_plan, "candidate_operation_ids", []) or []),
                # Fixed enum only; useful even when the model selected READ
                # and no bot proposal diagnostic was created.
                "immediate_bot_pair_guard_reason": conversation_context.get(
                    "immediate_bot_pair_guard_reason"
                ),
            },
            supplied_inputs={
                **dict(getattr(request_plan, "referenced_entities", {}) or {}),
                **dict(getattr(request_plan, "operation_state", {}).get("collected_inputs", {}) or {}),
            },
            canonical_entity_target=dict(
                (getattr(request_plan, "referenced_entities", {}) or {}).get("canonical_entity_target") or {}
            ),
            canonical_target_collection=dict(
                (getattr(request_plan, "referenced_entities", {}) or {}).get("canonical_target_collection") or {}
            ),
        )
        guided_state = dict(getattr(request_plan, "operation_state", {}) or {})
        if (
            getattr(request_plan, "operation_id", None) in {"create_setup", "create_strategy"}
            and guided_state.get("operation_id") == getattr(request_plan, "operation_id", None)
        ):
            previous_guided = dict(conversation_context.get("active_guided_operation") or {})
            if _explicit_fresh_create_operation_request(run.message) == guided_state.get("operation_id"):
                previous_guided = {}
            guided_state["original_request"] = (
                str(previous_guided.get("original_request") or "").strip()
                if previous_guided.get("operation_id") == guided_state.get("operation_id")
                else str(run.message or "").strip()
            )
            prior_messages = list(previous_guided.get("guided_user_messages") or [])
            selected_messages = list(guided_state.get("guided_user_messages") or [])
            messages = selected_messages or [*prior_messages, str(run.message or "").strip()]
            guided_state["guided_user_messages"] = messages[:20]
            guided_state["guided_history_truncated"] = bool(
                guided_state.get("guided_history_truncated")
                or previous_guided.get("guided_history_truncated") or len(messages) > 20
            )
        record_guided_draft = getattr(self.runtime_contracts, "record_guided_draft", None)
        record_conversation_state = getattr(self.runtime_contracts, "record_conversation_state", None)
        lineage_state = {
            key: dict(conversation_context.get(key) or {})
            for key in (
                "last_verified_context",
                "last_degraded_context",
                "last_released_context",
                "last_safe_terminal_context",
            )
            if isinstance(conversation_context.get(key), dict)
        }
        if callable(record_conversation_state) and (lineage_state or guided_state):
            # Persist the exact owner-scoped continuation snapshot before the
            # execution view replaces the request analyzer's transport state.
            # Otherwise previous-response fields disappear between selection
            # and reasoning even though the preceding contract is durable.
            runtime_contract = await record_conversation_state(
                run_id=run_id,
                lineage_state=lineage_state,
                guided_state=guided_state,
            )
        if guided_state and callable(record_guided_draft):
            # Persist the complete revision as well as collecting revisions.
            # Otherwise the terminal proposal is forced to reconstruct its
            # card from stale workspace context exactly when the final slot is
            # filled, while the execution still receives the correct payload.
            runtime_contract = await record_guided_draft(
                run_id=run_id, guided_state=guided_state
            )
        await self._commit_persistence_boundary(stage="selector_persisted")
        await self._record_phase_timestamp(run_id=run_id, phase="selection_persisted")
        if self.selection_persisted is not None:
            await self.selection_persisted()
        # New runs use a contract-derived RequestPlan view. This preserves
        # ancillary registry metadata while making the authoritative operation,
        # mode, target and lineage values impossible to replace downstream.
        execution_view = FinnV2RuntimeContractRepository.execution_view(runtime_contract)
        request_plan = request_plan.copy(
            update={
                "initial_operation_id": execution_view["initial_operation_id"],
                "operation_id": execution_view["operation_id"],
                "interaction_mode": execution_view["interaction_mode"],
                "target_asset": execution_view["target_asset"],
                "target_asset_source": execution_view["target_asset_source"],
                "referenced_asset": execution_view["referenced_asset"],
                "conversation_reference": execution_view["conversation_reference"],
                "conversation_reference_kind": execution_view["conversation_reference_kind"],
                "missing_information": execution_view["missing_inputs"],
                "operation_state": self._contract_operation_state_view(execution_view),
            }
        )
        analysis = analysis.copy(update={"request_plan": request_plan, "interaction_mode": execution_view["interaction_mode"]})
        if guided_state.get("status") == "cancelled":
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="guided_operation_cancelled",
                payload_json={"run_id": run_id, "contract_id": runtime_contract.contract_id},
            )
            await self._record_phase_timestamp(run_id=run_id, phase="fast_path_completed")
            await self._commit_persistence_boundary(stage="guided_cancel_persisted")
            self.phase_outcome = LifecyclePhaseOutcome(
                terminal_status="clarification_required",
                interaction_mode="CLARIFICATION",
                orchestrator_result_id="guided-operation-cancelled",
            )
            return None
        if execution_view["initial_operation_id"] == "capability":
            # This is a post-selector execution path, not a keyword router.
            # The persisted structured selection is a deterministic, read-only
            # registry contract and therefore does not require tools, a second
            # provider call, or verifier work to be terminally useful.
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="capability_fast_path_completed",
                payload_json={"run_id": run_id, "user_id": user_id, "contract_id": runtime_contract.contract_id},
            )
            await self._record_phase_timestamp(run_id=run_id, phase="fast_path_completed")
            await self._commit_persistence_boundary(stage="capability_fast_path_timing_persisted")
            self.phase_outcome = LifecyclePhaseOutcome(
                terminal_status="completed",
                interaction_mode="CAPABILITY",
                orchestrator_result_id="capability-registry-fast-path",
            )
            return None
        domain_requirements = self.requirements.determine(analysis)
        tool_plan = self.tool_plans.build(run_id=run_id, analysis=analysis, domain_plan=domain_requirements)

        target_resolution = dict(
            (getattr(request_plan, "referenced_entities", {}) or {}).get("target_resolution") or {}
        )
        if target_resolution.get("status") in {"ambiguous", "not_found"}:
            # Existing-object operations must never fall through to legacy
            # active/last-object lookup after the canonical resolver has
            # established ambiguity or absence. Terminalize before tools.
            result = self.outcomes.build_target_clarification_result(
                run_id=run_id,
                user_id=user_id,
                analysis=analysis,
                domain_requirements=domain_requirements,
                tool_plan=tool_plan.copy(
                    update={
                        "tool_names": [],
                        "tool_inputs": {},
                        "clarification_required": True,
                        "planning_reasons": list(tool_plan.planning_reasons)
                        + [f"canonical_target:{target_resolution['status']}"],
                    }
                ),
                entity_type=str(target_resolution.get("entity_type") or "object"),
                candidate_names=list(target_resolution.get("candidate_names") or []),
                locale=(getattr(run, "workspace_hints_json", None) or {}).get("locale")
                or (getattr(run, "client_context_json", None) or {}).get("locale"),
            )
            candidate_names = list(target_resolution.get("candidate_names") or [])
            original_message = run.message
            previous_contract = await self.runtime_contracts.get_latest_for_conversation(
                conversation_id=run.conversation_id, user_id=user_id,
                exclude_run_id=run_id,
            )
            previous_state = dict(getattr(previous_contract, "state_json", None) or {})
            previous_guided = dict(previous_state.get("guided_state") or {})
            previous_question = dict(previous_state.get("responses_clarification") or {})
            if (
                previous_guided.get("next_missing_input") == f"{target_resolution.get('entity_type')}_id"
                and previous_guided.get("operation_id") == getattr(request_plan, "operation_id", None)
                and previous_question.get("original_message")
            ):
                original_message = str(previous_question["original_message"])
            await self.runtime_contracts.record_responses_clarification(
                run_id=run_id,
                user_id=user_id,
                original_message=original_message,
                question=result.selected_clarification.question,
                reason="choice_required" if candidate_names else "user_detail_required",
                choices=candidate_names[:3] if len(candidate_names) >= 2 else [],
            )
            await self._persist_result(result)
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="canonical_target_clarification_completed",
                payload_json={
                    "run_id": run_id,
                    "contract_id": runtime_contract.contract_id,
                    "entity_type": target_resolution.get("entity_type"),
                    "resolution_status": target_resolution.get("status"),
                },
            )
            await self._record_phase_timestamp(run_id=run_id, phase="fast_path_completed")
            await self._commit_persistence_boundary(stage="canonical_target_clarification_persisted")
            self.phase_outcome = LifecyclePhaseOutcome(
                terminal_status="clarification_required",
                interaction_mode=analysis.interaction_mode,
                orchestrator_result_id=result.orchestrator_result_id,
            )
            return result

        if self._is_collecting_guided_draft(request_plan=request_plan):
            # An incomplete guided action needs no market tools, state snapshot,
            # policy, reasoning, or verifier provider. Persist the typed
            # clarification directly after selection so a slow workspace read
            # cannot consume the user's lifecycle deadline.
            result = self.outcomes.evaluate(
                run_id=run_id,
                user_id=user_id,
                analysis=analysis,
                domain_requirements=domain_requirements,
                tool_plan=tool_plan,
                snapshot_id=None,
                validation=None,
            )
            await self._persist_result(result)
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="guided_draft_fast_path_completed",
                payload_json={"run_id": run_id, "contract_id": runtime_contract.contract_id},
            )
            await self._record_phase_timestamp(run_id=run_id, phase="fast_path_completed")
            await self._commit_persistence_boundary(stage="guided_draft_fast_path_persisted")
            self.phase_outcome = LifecyclePhaseOutcome(
                terminal_status="clarification_required",
                interaction_mode="CREATE_PROPOSAL",
                orchestrator_result_id=result.orchestrator_result_id,
            )
            return result

        result = None
        tool_results = []
        try:
            tool_results = await self.tools.execute_tool_plan(
                run_id=run_id, user_id=user_id, tool_plan=tool_plan
            )
            snapshot, validation = await self.tools.run_state_pipeline(run_id=run_id, user_id=user_id)
            # Tool failures roll back their session and expire ORM rows. Reload
            # the authoritative contract before deriving any downstream view.
            runtime_contract = await self.runtime_contracts.get_for_run(run_id=run_id)
            if runtime_contract is None:
                raise RuntimeError("runtime_contract_missing_after_tool_pipeline")
            contextual_inputs = self._contextual_inputs_from_snapshot(
                snapshot=snapshot,
                execution_view=FinnV2RuntimeContractRepository.execution_view(runtime_contract),
            )
            if dict(request_plan.operation_state or {}).get("unbound_current_levels"):
                contextual_inputs.pop("setup_id", None)
            if contextual_inputs:
                runtime_contract = await self.runtime_contracts.record_contextual_inputs(
                    run_id=run_id, supplied_inputs=contextual_inputs
                )
                execution_view = FinnV2RuntimeContractRepository.execution_view(runtime_contract)
                supplied_inputs = dict(execution_view.get("supplied_inputs") or {})
                request_plan = request_plan.copy(
                    update={
                        "operation_state": self._contract_operation_state_view(execution_view),
                        "missing_information": execution_view["missing_inputs"],
                        "clarification_required": bool(execution_view["missing_inputs"]),
                    }
                )
                # Entity IDs resolved from this user's evidence are contract
                # inputs. Feed them back into the typed analysis view before
                # rebuilding the plan: otherwise a short continuation turn
                # can retain ``strategy_id`` in state while the tool layer
                # still performs an ambiguous active-object lookup.
                analysis = analysis.copy(
                    update={
                        "request_plan": request_plan,
                        "interaction_mode": execution_view["interaction_mode"],
                        "explicit_asset": execution_view.get("canonical_target") or analysis.explicit_asset,
                        "explicit_setup_id": supplied_inputs.get("setup_id") or analysis.explicit_setup_id,
                        "explicit_strategy_id": supplied_inputs.get("strategy_id") or analysis.explicit_strategy_id,
                        "explicit_bot_id": supplied_inputs.get("bot_id") or analysis.explicit_bot_id,
                    }
                )
                # The initial domain and tool plans were built before the
                # context pipeline resolved typed references and continuation
                # slots. Rebuild their immutable views from this persisted
                # contract revision before outcome/policy/reasoning. Without
                # this, a completed clarification turn can still be judged by
                # stale missing-input requirements and never produce its
                # contractually valid proposal.
                domain_requirements = self.requirements.determine(analysis)
                tool_plan = self.tool_plans.build(
                    run_id=run_id,
                    analysis=analysis,
                    domain_plan=domain_requirements,
                )
            result = self.outcomes.evaluate(
                run_id=run_id,
                user_id=user_id,
                analysis=analysis,
                domain_requirements=domain_requirements,
                tool_plan=tool_plan,
                snapshot_id=getattr(snapshot, "snapshot_id", None),
                validation=validation,
            )
            await self._persist_result(result)
            policy_decision = None
            if self._should_run_policy(run=run, user_id=user_id) and snapshot is not None and validation is not None and result.outcome != "failed":
                requested_operation = None
                if normalize_interaction_mode(result.analysis.interaction_mode) in {"CREATE_PROPOSAL", "ACTION_PROPOSAL", "CONFIRMATION", "EXECUTION"}:
                    requested_operation = (
                        getattr(result.analysis.request_plan, "requested_operation", None)
                        or self.risk.classify_requested_operation(message=run.message)
                    )
                await self._append_trace(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    event_type="policy_evaluation_started",
                    payload_json={"run_id": run_id, "user_id": user_id, "interaction_mode": result.analysis.interaction_mode},
                )
                policy_decision = await self.policy.evaluate_run(
                    user_id=user_id,
                    run_id=run_id,
                    orchestrator_result=result,
                    snapshot=snapshot,
                    validation=validation,
                    requested_operation=requested_operation,
                )
                await self.policy.persist(result.orchestrator_result_id, policy_decision)
                await self._append_trace(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    event_type="policy_evaluation_completed",
                    payload_json={
                        "run_id": run_id,
                        "user_id": user_id,
                        "policy_class": policy_decision.policy_class,
                        "allowed": policy_decision.allowed,
                        "proposal_input_required": policy_decision.proposal_input_required,
                        "blocking_codes": policy_decision.blocking_codes,
                    },
                )
                increment_execution_safety_counter(
                    f"finn_v2_policy_decisions_total:{policy_decision.policy_class}:{str(policy_decision.allowed).lower()}"
                )
                if policy_decision.blocking_codes:
                    await self._append_trace(
                        run_id=run_id,
                        user_id=user_id,
                        trace_id=trace_id,
                        event_type="policy_blocked",
                        payload_json={"run_id": run_id, "user_id": user_id, "blocking_codes": policy_decision.blocking_codes},
                    )
                    for code in policy_decision.blocking_codes:
                        increment_execution_safety_counter(f"finn_v2_policy_blocks_total:{code}")
            reasoning_result = None
            if self._should_run_reasoning(run=run, user_id=user_id) and result.outcome != "failed":
                await self._transition_phase(
                    run_id=run_id,
                    user_id=user_id,
                    next_status="reasoning",
                    interaction_mode=result.analysis.interaction_mode,
                )
                reasoning_result = await self.reasoning.reason(
                    user_id=user_id,
                    run_id=run_id,
                    trace_id=trace_id,
                )
            verified_response = None
            if self._should_run_verifier(run=run, user_id=user_id) and reasoning_result is not None:
                await self._transition_phase(
                    run_id=run_id,
                    user_id=user_id,
                    next_status="verifying",
                    interaction_mode=getattr(reasoning_result, "mode", None) or result.analysis.interaction_mode,
                )
                verified_response = await self.verifier.verify_run(
                    user_id=user_id,
                    run_id=run_id,
                    trace_id=trace_id,
                )
            if verified_response is not None and conversation_id:
                await self._update_conversation_context(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    existing_context=conversation_context,
                    result=result,
                    verified_response=verified_response,
                    tool_results=tool_results,
                )
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="orchestrator_completed",
                payload_json={
                    "run_id": run_id,
                    "user_id": user_id,
                    "outcome": result.outcome,
                    "snapshot_id": result.snapshot_id,
                    "validation_id": result.validation_id,
                    "required_domains": result.domain_requirements.required_domains,
                    "policy_class": getattr(policy_decision, "policy_class", None),
                    "proposal_input_required": getattr(policy_decision, "proposal_input_required", False),
                    "reasoning_status": getattr(reasoning_result, "status", None),
                    "verified_response_mode": getattr(verified_response, "mode", None),
                    "verified_response_status": getattr(verified_response, "verifier_status", None),
                    "duration_ms": int((monotonic() - started) * 1000),
                },
            )
            await self._commit_persistence_boundary(stage="orchestrator_completed")
            record_latency_sample("finn_v2_orchestrator_duration_ms", int((monotonic() - started) * 1000))
            increment_execution_safety_counter(f"finn_v2_orchestrator_outcomes_total:{result.outcome}")
            self.phase_outcome = self._build_phase_outcome(
                result=result,
                verified_response=verified_response,
            )
            return result
        except FinnV2VerifierRejected as rejection:
            if conversation_id and result is not None:
                await self._update_conversation_context(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    existing_context=conversation_context,
                    result=result,
                    verified_response=self._rejected_response_lineage(rejection=rejection, run_id=run_id),
                    tool_results=tool_results,
                )
            await self._append_trace(
                run_id=run_id,
                user_id=user_id,
                trace_id=trace_id,
                event_type="orchestrator_rejected",
                payload_json={
                    "run_id": run_id,
                    "user_id": user_id,
                    "verifier_result_id": rejection.verifier.verifier_result_id,
                    "reason_codes": rejection.verifier.reason_codes,
                    "duration_ms": int((monotonic() - started) * 1000),
                },
            )
            await self._commit_persistence_boundary(stage="orchestrator_rejected")
            increment_execution_safety_counter("finn_v2_orchestrator_rejections_total")
            self.phase_outcome = LifecyclePhaseOutcome(
                # The verifier remains authoritative: its rejection and typed
                # reason stay persisted.  A user-facing EVALUATE run cannot
                # safely deliver the rejected claim, however, so it must
                # terminalize as an explicit unavailable response rather than
                # expose an internal verifier lifecycle state as its product
                # outcome.
                terminal_status="unavailable",
                interaction_mode="UNAVAILABLE",
                orchestrator_result_id=result.orchestrator_result_id,
                verifier_action="reject",
            )
            return result
        except Exception as exc:
            logger.exception(
                "FINN V2 orchestrator primary failure",
                extra={
                    "trace_id": trace_id,
                    "run_id": run_id,
                    "user_id": user_id,
                    "failure_stage": "orchestrator_execute_run",
                    "service": "FinnV2OrchestratorService",
                    "method": "execute_run",
                    "primary_exception_class": exc.__class__.__name__,
                    "primary_exception_message": str(exc),
                },
            )
            result = self.outcomes.build_failed_result(
                run_id=run_id,
                user_id=user_id,
                analysis=analysis,
                domain_requirements=domain_requirements,
                tool_plan=tool_plan,
                unavailable_codes=[str(exc)],
            )
            cleanup_exc = None
            try:
                existing = await self.results.get_for_run_version(
                    run_id=run_id,
                    user_id=user_id,
                    orchestrator_version=result.orchestrator_version,
                )
                if existing is None:
                    await self._persist_result(result)
                await self._append_trace(
                    run_id=run_id,
                    user_id=user_id,
                    trace_id=trace_id,
                    event_type="orchestrator_failed",
                    payload_json={
                        "run_id": run_id,
                        "user_id": user_id,
                        "issue_codes": result.unavailable_codes,
                        "duration_ms": int((monotonic() - started) * 1000),
                    },
                )
            except Exception as inner_exc:
                cleanup_exc = inner_exc
                logger.exception(
                    "FINN V2 orchestrator cleanup failure",
                    extra={
                        "trace_id": trace_id,
                        "run_id": run_id,
                        "user_id": user_id,
                        "failure_stage": "orchestrator_cleanup",
                        "service": "FinnV2OrchestratorService",
                        "method": "execute_run",
                        "primary_exception_class": exc.__class__.__name__,
                        "primary_exception_message": str(exc),
                        "cleanup_exception_class": inner_exc.__class__.__name__,
                        "cleanup_exception_message": str(inner_exc),
                    },
                )
            increment_execution_safety_counter("finn_v2_orchestrator_failures_total")
            if cleanup_exc is not None:
                logger.error(
                    "FINN V2 orchestrator primary failure retained after cleanup error",
                    extra={
                        "trace_id": trace_id,
                        "run_id": run_id,
                        "user_id": user_id,
                        "primary_exception_class": exc.__class__.__name__,
                        "primary_exception_message": str(exc),
                        "cleanup_exception_class": cleanup_exc.__class__.__name__,
                        "cleanup_exception_message": str(cleanup_exc),
                    },
                )
            raise

    async def _record_phase_timestamp(self, *, run_id: str, phase: str) -> None:
        """Record production timing while keeping existing unit doubles minimal."""
        recorder = getattr(self.runtime_contracts, "record_phase_timestamp", None)
        if recorder is not None:
            await recorder(run_id=run_id, phase=phase)

    async def _load_continuation_context(
        self,
        *,
        conversation_id: Optional[str],
        user_id: int,
        run_id: str,
        message: str = "",
        has_prior_run: Optional[bool] = None,
    ) -> dict:
        """Load the parent contract state before selector classification.

        The new child contract already exists when the worker starts.  It must
        be excluded from the lookup or it would mask the last released
        lineage and active guided flow for this continuation turn.
        """
        context = {}
        verified_conversation_result = {}
        verified_conversation_target = {}
        if conversation_id:
            context = dict(
                await self.conversations.get_context(
                    conversation_id=conversation_id,
                    user_id=user_id,
                )
                or {}
            )
            # This is computed for one turn from its owner-scoped parent run;
            # an older conversation projection must never authorize a later
            # bot target.
            context.pop("verified_immediate_bot_pair_default", None)
            context.pop("immediate_bot_pair_guard_reason", None)
            # Confirmation/execution occurs after the orchestration turn that
            # created the proposal.  This is a locked mirror of that later,
            # verified runtime-contract postcondition, not a second source of
            # action truth.
            verified_conversation_result = dict(context.get("verified_action_result") or {})
            verified_conversation_target = dict(context.get("active_conversation_target") or {})
        get_latest = getattr(self.runtime_contracts, "get_latest_for_conversation", None)
        if not callable(get_latest):
            # Historical unit doubles do not implement contract continuation.
            # Production repositories always do; this retains compatibility
            # without creating a legacy production source of truth.
            return context
        previous_contract = None
        if conversation_id:
            previous_contract = await get_latest(
                conversation_id=conversation_id,
                user_id=user_id,
                exclude_run_id=run_id,
            )
        previous_state = dict((previous_contract.state_json or {}) if previous_contract else {})
        previous_clarification = dict(previous_state.get("responses_clarification") or {})
        if (
            previous_state.get("terminal_status") == "clarification_required"
            and previous_clarification.get("conversation_id") == conversation_id
            and previous_clarification.get("run_id") == getattr(previous_contract, "run_id", None)
        ):
            context["responses_clarification"] = previous_clarification
        prior_guided = dict(previous_state.get("guided_state") or {})
        prior_proposal_id = str(prior_guided.get("open_proposal_id") or "")
        if prior_proposal_id and previous_contract is not None:
            prior_proposal = await FinnV2ProposalRepository(self.session).get_by_id_for_user(
                proposal_id=prior_proposal_id, user_id=user_id,
            )
            if (
                prior_proposal is not None
                and prior_proposal.run_id == previous_contract.run_id
                and prior_proposal.status in {"draft", "pending_confirmation"}
                and prior_proposal.operation_type == prior_guided.get("operation_id")
            ):
                context["proposal_revision"] = {
                    "proposal_id": prior_proposal.id,
                    "operation_id": prior_proposal.operation_type,
                    "guided_state": prior_guided,
                }
        if (
            conversation_id and not context.get("proposal_revision")
            and callable(getattr(getattr(self, "session", None), "execute", None))
        ):
            # A read-only coach turn has no guided_state of its own. Recover
            # the still-open draft from its original sealed, owner-scoped run
            # contract so later questions can use it without saving it.
            latest_open = await FinnV2ProposalRepository(self.session).get_latest_open_for_conversation(
                conversation_id=conversation_id, user_id=user_id,
            )
            if latest_open is not None:
                open_proposal, origin_contract = latest_open
                origin_guided = dict((origin_contract.state_json or {}).get("guided_state") or {})
                if (
                    origin_guided.get("open_proposal_id") == open_proposal.id
                    and origin_guided.get("operation_id") == open_proposal.operation_type
                ):
                    context["proposal_revision"] = {
                        "proposal_id": open_proposal.id,
                        "operation_id": open_proposal.operation_type,
                        "guided_state": origin_guided,
                    }
        # Contract state is authoritative for new runs; context_json remains
        # only a compatible delivery projection for historical consumers.
        context.update(dict(previous_state.get("lineage_state") or {}))
        # Legacy conversation projections are delivery compatibility only.
        # They must not survive as operational targets when the parent
        # runtime contract has a newer (or deliberately empty) reference.
        context.pop("canonical_entity_target", None)
        context.pop("previous_action_result", None)
        canonical_entity_target = dict(previous_state.get("canonical_entity_target") or {})
        if canonical_entity_target.get("owner_id") == user_id:
            context["canonical_entity_target"] = canonical_entity_target
        elif verified_conversation_target.get("owner_id") == user_id:
            context["canonical_entity_target"] = verified_conversation_target
        action_result = dict(previous_state.get("action_result") or {})
        # Temporal references such as "zojuist aangemaakt" may use only the
        # immediately preceding run. The general latest-success lookup below
        # remains useful for non-temporal conversation references.
        if previous_contract is not None:
            context["strict_immediate_action_lineage"] = True
            context["immediate_previous_action_result"] = action_result
        if conversation_id and callable(
            getattr(self.runtime_contracts, "get_latest_action_result_for_conversation", None)
        ):
            # Continue only a result produced inside this persisted
            # conversation. A global "latest action for this user" lookup can
            # select an object from an older QA workflow or unrelated task.
            latest_action_contract = await self.runtime_contracts.get_latest_action_result_for_conversation(
                conversation_id=conversation_id,
                user_id=user_id,
                exclude_run_id=run_id,
            )
            latest_action_result = dict(
                (latest_action_contract.state_json or {}).get("action_result")
                if latest_action_contract is not None
                else {}
            )
            if (
                latest_action_result.get("owner_user_id") == user_id
                and latest_action_result.get("entity_id") is not None
                and latest_action_result.get("result_status") == "succeeded"
                and not str(latest_action_result.get("operation_id") or "").startswith("delete_")
            ):
                context["previous_action_result"] = latest_action_result
                context["previous_action_result_source"] = "conversation_action_result"
                # Confirmation is persisted after the proposal run. The
                # action repository can therefore hold the verified result
                # while the parent run's state_json still lacks action_result.
                # Promote it to immediate lineage only when both records
                # identify the exact same parent run.
                if (
                    previous_contract is not None
                    and not context.get("immediate_previous_action_result")
                    and latest_action_contract.run_id == previous_contract.run_id
                ):
                    context["immediate_previous_action_result"] = latest_action_result
        elif (
            action_result.get("entity_id")
            and action_result.get("owner_user_id") == user_id
            and action_result.get("result_status") == "succeeded"
            and not str(action_result.get("operation_id") or "").startswith("delete_")
        ):
            context["previous_action_result"] = action_result
        if (
            "previous_action_result" not in context
            and verified_conversation_result.get("owner_user_id") == user_id
            and verified_conversation_result.get("entity_id") is not None
            and verified_conversation_result.get("result_status") == "succeeded"
            and not str(verified_conversation_result.get("operation_id") or "").startswith("delete_")
        ):
            context["previous_action_result"] = verified_conversation_result
            context["previous_action_result_source"] = "verified_conversation_projection"
        if (
            previous_contract is not None
            and not context.get("immediate_previous_action_result")
            and bool(verified_conversation_result.get("run_id"))
            and verified_conversation_result.get("run_id") == getattr(previous_contract, "run_id", None)
            and verified_conversation_result.get("owner_user_id") == user_id
            and verified_conversation_result.get("result_status") == "succeeded"
        ):
            context["immediate_previous_action_result"] = verified_conversation_result
        recent_results_loader = getattr(
            self.runtime_contracts, "get_recent_action_results_for_conversation", None
        )
        if conversation_id and callable(recent_results_loader):
            context["recent_action_results"] = await recent_results_loader(
                conversation_id=conversation_id,
                user_id=user_id,
                exclude_run_id=run_id,
            )
            result_type = str(verified_conversation_result.get("entity_type") or "")
            if result_type and result_type not in context["recent_action_results"]:
                if context.get("previous_action_result_source") == "verified_conversation_projection":
                    context["recent_action_results"][result_type] = verified_conversation_result
        owner_results_loader = getattr(
            self.runtime_contracts, "get_recent_action_results_for_user", None
        )
        if callable(owner_results_loader):
            context["recent_owner_action_results"] = await owner_results_loader(
                user_id=user_id,
                exclude_run_id=run_id,
            )
        guided_state = dict(previous_state.get("guided_state") or {})
        prior_suggested_name = any(
            call.get("name") == "guided_name_suggestion"
            for call in (dict(previous_state.get("responses_exchange") or {}).get("tool_trace") or [])
        )
        if not guided_state and (
            previous_state.get("terminal_status") in {"failed", "unavailable"}
            or prior_suggested_name
            or (
                previous_state.get("terminal_status") == "clarification_required"
                and previous_clarification.get("reason") == "strategy_price_currency_conflict"
            )
        ):
            # A failed turn or a name suggestion has no new guided draft to
            # persist. The owner-scoped conversation projection holds the
            # collecting draft so the next answer can fill it. Never revive
            # it after a completed or confirmed action.
            projected = dict(context.get("active_guided_operation") or {})
            if projected.get("status") == "collecting" and projected.get("missing_required_inputs"):
                guided_state = projected
        is_collecting_guided_state = bool(
            guided_state.get("operation_id")
            and guided_state.get("status") in {None, "collecting"}
            and guided_state.get("missing_required_inputs")
        )
        if is_collecting_guided_state:
            # The immediately preceding runtime contract owns the pending
            # user slot. An older successful action-result in this same
            # conversation is dependency lineage, not a reason to discard a
            # newer Setup, Strategy or Bot draft.
            # An older open card may still exist independently. It is not the
            # draft being filled when this collecting contract has no matching
            # proposal ID (for example, strategy B awaits its parent while A
            # remains open). Never project A as B's revision target.
            revision = dict(context.get("proposal_revision") or {})
            if revision and revision.get("proposal_id") != guided_state.get("open_proposal_id"):
                context.pop("proposal_revision", None)
            context["active_guided_operation"] = guided_state
            context.pop("operation_state", None)
        else:
            context.pop("active_guided_operation", None)
            context.pop("operation_state", None)
        if await self._verified_immediate_bot_pair_default(
            user_id=user_id, message=message, context=context,
        ):
            context["verified_immediate_bot_pair_default"] = True
        return context

    @staticmethod
    def _references_immediate_plan(message: str) -> bool:
        return bool(re.search(
            r"\b(?:daarvoor|hiervoor|hier|hieraan|daaraan|erbij|zojuist|"
            r"net\s+(?:aangemaak\w*|opgeslag\w*|gemaak\w*)|"
            r"(?:dit|dat|deze|die|hetzelfde|dezelfde)\s+"
            r"(?:DCA[-\s]+)?(?:plan|setup|strategie)|"
            r"(?:just|recently)\s+(?:created|saved)|"
            r"(?:this|that|same)\s+(?:plan|setup|strategy|configuration)|"
            r"(?:dit|dat|deze|die|bovenstaande)\s+configuratie|"
            r"(?:zojuist|net)\s+bevestig\w*|"
            r"(?:plan|setup)\s+dat\s+(?:we|wij|ik)\s+(?:zojuist|net)\b)\b",
            message, re.IGNORECASE,
        ))

    @staticmethod
    def _bounded_immediate_bot_request(message: str, target: str) -> bool:
        """Accept reordered request parts only when every word is accounted for.

        This broadens natural phrasing without allowing a model verdict to
        erase an unrecognized owner, target, negation, or read-only clause.
        Unknown text must remain a clarification, not a bound proposal.
        """
        remaining = message.casefold()
        # A bag of action words would mistake "ik kan misschien ... maken"
        # for an instruction to FINN. Require a user-directed request before
        # the flexible token grammar is allowed to dispatch a proposal.
        if not re.match(
            r"\s*(?:(?:maak|voeg|koppel|bereid|stel)\b|"
            r"(?:kun|kan|kunt|zou)\s+je\b|ik\s+wil\b)", remaining,
        ):
            return False
        if not re.search(r"\b(?:paper[-\s]+)?bot\b", remaining):
            return False
        target_match = re.search(target, remaining, re.IGNORECASE)
        if target_match is None:
            target_match = re.search(
                r"\b(?:daarvoor|hiervoor|hier|hieraan|daaraan|erbij)\b", remaining,
            )
        if target_match is None:
            return False
        remaining = remaining[:target_match.start()] + " " + remaining[target_match.end():]
        remaining, bot_count = re.subn(r"\b(?:paper[-\s]+)?bot\b", " ", remaining, count=1)
        if bot_count != 1:
            return False
        # Values and a named bot may vary, but only behind their explicit
        # field labels. A free-form tail cannot be interpreted as a target.
        remaining = re.sub(
            r"\b(?:met\s+)?(?:een\s+)?budget\s*(?:van\s*)?€?\s*\d+(?:[,.]\d+)?\s*(?:euro|eur)?\b",
            " ", remaining,
        )
        remaining = re.sub(
            r"(?:\bmet\s+)?€\s*\d+(?:[,.]\d+)?\s*(?:euro|eur)?\s+budget\b|"
            r"\b(?:met|van)\s+€?\s*\d+(?:[,.]\d+)?\s*(?:euro|eur)?\b",
            " ", remaining,
        )
        if re.search(r"\b(?:naam|noem)\b", remaining):
            # An unquoted free-form name could swallow an unrelated account
            # or read-only instruction. Existing bounded sentence forms cover
            # common unquoted names; this flexible path requires quotes.
            named = re.search(
                r"\b(?:met\s+(?:de\s+)?naam|de\s+naam|naam|"
                r"noem\s+(?:de\s+bot|hem))\s+[\"'“‘]([^\"'”’]{1,80})[\"'”’]",
                remaining,
            )
            if named is None or not re.fullmatch(r"[\w][\w -]{0,79}", named.group(1)):
                return False
            remaining = remaining[:named.start()] + " " + remaining[named.end():]
        remaining = re.sub(
            r"\b(?:laat\s+(?:me\s+)?(?:eerst\s+)?(?:een|de|het)?\s*"
            r"(?:concept(?:kaart)?|voorstel)\s+zien|"
            r"toon\s+(?:me\s+)?(?:eerst\s+)?(?:een|de|het)?\s*"
            r"(?:concept(?:kaart)?|voorstel)|"
            r"maak\s+eerst\s+een\s+voorstel|"
            r"bevestig\s+niets|sla\s+niets\s+op)\b",
            " ", remaining,
        )
        # The residue contains only request grammar. Unknown words are a
        # potential competing instruction and cannot select the parent pair.
        allowed = {
            "ik", "wil", "graag", "zou", "willen", "kun", "kunt", "kunnen",
            "kan", "je", "jij", "misschien", "maak", "maken", "aanmaken",
            "voorbereiden", "voorbereid", "voeg", "toevoegen", "koppel",
            "koppelen", "toe", "aan", "bij", "voor", "met", "een", "de",
            "het", "ook", "nu", "er", "hier", "en", "eerst", "alsjeblieft",
            "please", "concept", "conceptkaart", "voorstel", "zien", "tonen",
        }
        return all(word in allowed for word in re.findall(r"\b\w+\b", remaining))

    async def _verified_immediate_bot_pair_default(
        self, *, user_id: int, message: str, context: dict,
    ) -> bool:
        """One-turn default after confirmed DCA creation, guarded by owner names.

        This is a target selection for a confirmable Paper proposal, never an
        authorization to create or activate a bot. A competing saved target
        in the current turn always wins over the immediate action.
        """
        def reject(reason: str) -> bool:
            # Fixed enum only: no request text, identifiers, or owner data.
            context["immediate_bot_pair_guard_reason"] = reason
            return False

        if not re.search(r"\b(?:bot|paper|automation)\b", message, re.IGNORECASE):
            return False
        if not self._references_immediate_plan(message):
            return reject("no_direct_reference")
        action = dict(context.get("immediate_previous_action_result") or {})
        canonical = dict(action.get("canonical_entity") or {})
        setup_id = str(action.get("entity_id") or "")
        strategy_id = str(canonical.get("strategy_id") or "")
        asset = resolve_catalog_symbol(canonical.get("symbol") or canonical.get("asset"))
        if not (
            context.get("strict_immediate_action_lineage")
            and action.get("owner_user_id") == user_id
            and action.get("operation_id") == "create_setup"
            and action.get("entity_type") == "setup"
            and action.get("result_status") == "succeeded"
            and setup_id.isdigit()
            and str(canonical.get("setup_id") or "") == setup_id
            and strategy_id.isdigit() and asset
        ):
            return reject("invalid_parent_lineage")
        named_assets = mentioned_catalog_symbols(message)
        if named_assets and named_assets != {asset}:
            return reject("asset_mismatch")
        if re.search(
            r"\b(?:ander\w*|other|another|different|niet deze|not this|"
            r"vorig\w*|oud\w*|bestaand\w*|previous|older|existing|"
            r"eerste|tweede|derde|first|second|third|nummer|number)\b",
            message, re.IGNORECASE,
        ):
            return reject("alternate_target_marker")
        if re.search(
            r"\b(?:niet|not|kein)\s+(?:daarvoor|hiervoor|erbij|hieraan|daaraan|"
            r"(?:die|deze|dit|that|this)\s+van\s+net|"
            r"voor\s+(?:dit|dat|deze)\s+(?:plan|setup)|for\s+it)\b",
            message, re.IGNORECASE,
        ):
            return reject("negated_reference")
        # A different historical target is a fresh owner-scoped selection,
        # even if the turn also contains a demonstrative such as "daarvoor".
        if re.search(
            r"\b(?:gisteren|eergisteren|eerder|destijds|yesterday|last\s+(?:week|month)|"
            r"vorige\s+(?:week|maand)|uit\s+(?:januari|februari|maart|april|mei|juni|"
            r"juli|augustus|september|oktober|november|december))\b",
            message, re.IGNORECASE,
        ):
            return reject("historical_target")
        if re.search(
            r"\b(?:van|uit|in|from|of)\s+(?:19|20)\d{2}\b|"
            r"\b(?:van|uit|in|from|of)\s+(?:januari|februari|maart|april|mei|juni|"
            r"juli|augustus|september|oktober|november|december|"
            r"january|february|march|april|may|june|july|august|september|"
            r"october|november|december)\b",
            message, re.IGNORECASE,
        ):
            return reject("dated_target")
        if re.search(
            r"\b(?:voor|van|for|of)\s+(?:zijn|haar|hun|his|her|their)\b|"
            r"\b(?:vriend|vriendin|broer|zus|partner|collega|vader|moeder|"
            r"friend|brother|sister|spouse|colleague|father|mother)\s+"
            r"(?:DCA[-\s]+)?(?:plan|setup)\b|"
            r"\b(?:op|on)\s+(?:mijn|my)\s+(?:scherm|screen)\b|"
            r"\b(?:voor|van|for|of)\s+(?:(?:een|de|a|the|mijn|my)\s+)?"
            r"(?:klant|collega|vriend|vriendin|familie|vader|moeder|partner|"
            r"client|customer|colleague|friend|family|father|mother|spouse)\b|"
            r"\b(?:maar|instead|rather)\b",
            message, re.IGNORECASE,
        ):
            return reject("other_owner_marker")
        if re.search(
            r"\b(?:geen|no)\s+(?:paper[-\s]+)?bot\b|"
            r"\b(?:niet|not)\s+(?:dat\s+je\s+)?(?:een\s+)?(?:paper[-\s]+)?bot\b|"
            r"\b(?:paper[-\s]+)?bot\s+(?:niet|not)\b|"
            r"\b(?:alleen|only)\s+(?:coaching|sparren|uitleg|read[-\s]*only)\b|"
            r"\b(?:plan|setup|strategie|strategy)\s+(?:van|of|voor|for|uit|from)\s+"
            r"(?!(?:het|de|the)\s+(?:zojuist|net)\b)|"
            r"\b(?:voor|for)\s+(?:mijn|my|onze|our|zijn|haar|hun|his|her|their)\s+"
            r"(?!(?:zojuist|net|dit|dat|deze|die|DCA|plan|setup|strategie|strategy)\b)|"
            r"\b(?:namens|on\s+behalf\s+of)\b|"
            r"\b(?:gezamenlijk\w*\s+rekenin\w*|joint\s+account|"
            r"zakenpartner|business\s+partner)\b|"
            r"\b(?:zonder|without)\s+(?:expliciete?\s+)?(?:bevestig\w*|confirmation)\b|"
            r"\b(?:op|in|voor|via)\s+(?:het|een|mijn|zijn|haar|hun|their|my|his|her)?\s*"
            r"(?:account|rekening)\b|"
            r"\b(?:alleen|only)\s+(?:advies|uitleg|een\s+voorbeeld|as\s+an\s+example)\b|"
            r"\b(?:als|as)\s+(?:een\s+)?(?:voorbeeld|example)\b|"
            r"\b(?:nog\s+)?geen\s+(?:concept|voorstel|proposal)\b",
            message, re.IGNORECASE,
        ):
            return reject("safety_or_relation_marker")
        # Only one bounded target expression may refer to the confirmed
        # parent. Arbitrary free text after a deictic word could select an
        # unrelated person's plan, so the model's target enum is insufficient.
        utterance = message.strip().rstrip(".!?").strip()
        amount = r"€?\s*\d+(?:[,.]\d+)?\s*(?:euro|eur)?"
        budget = rf"(?:met\s+)?(?:een\s+)?budget\s*(?:van\s+)?{amount}"
        amount_clause = rf"(?:(?:(?:met|van)\s+)?{amount}\s+budget|(?:met|van)\s+{amount})"
        # An unquoted label is at most two title-cased tokens. Longer names
        # need quotes so following target or read-only prose stays visible.
        name_word = r"(?-i:[A-Z0-9][A-Za-z0-9_-]*)"
        bot_name = rf"{name_word}(?:\s+{name_word})?"
        name = rf"(?:met\s+(?:de\s+)?naam|de\s+naam|naam|noem\s+(?:de\s+bot|hem))\s+{bot_name}"
        tail = rf"(?:\s*,?\s*(?:en\s+)?(?:{budget}|{amount_clause}|{name})){{0,2}}"
        bot = r"(?:een\s+)?(?:paper[-\s]+)?bot"
        bot_with_amount = rf"{bot}(?:\s+{amount_clause})?"
        confirmed_asset = re.escape(asset)
        recent = (r"(?:het|de|mijn|dit|deze)\s+(?:zojuist|net)\s+"
                  rf"(?:aangemaakte?|opgeslagen|bevestigde?)\s+(?:{confirmed_asset}\s+)?"
                  r"(?:DCA[-\s]+)?(?:plan|setup)")
        recent_strategy = r"(?:de|mijn|deze)\s+(?:zojuist|net)\s+(?:aangemaakte?|opgeslagen|bevestigde?)\s+strategie"
        demonstrative = r"(?:dit|dat|deze|die|hetzelfde|dezelfde)\s+(?:DCA[-\s]+)?(?:plan|setup|strategie)"
        configuration = r"(?:deze|die|dit|dat)\s+configuratie"
        recent_relative = (r"(?:het|de)\s+(?:DCA[-\s]+)?(?:plan|setup)\s+"
                           r"dat\s+(?:we|wij|ik)\s+(?:zojuist|net)\s+"
                           r"(?:hebben\s+)?(?:aangemaakt|opgeslagen|bevestigd)")
        strategy = rf"(?:de\s+)?strategie\s+(?:die\s+bij\s+(?:{recent}|{demonstrative})\s+hoort|van\s+(?:{recent}|{demonstrative}))"
        target = rf"(?:{recent}|{recent_strategy}|{demonstrative}|{configuration}|{recent_relative}|{strategy})"
        guidance = (r"(?:[.!?]\s*(?:toon\s+eerst\s+(?:een|het)\s+voorstel|"
                    r"laat\s+(?:me\s+)?(?:eerst\s+)?(?:een|de|het)\s+concept(?:kaart)?\s+zien|"
                    r"maak\s+(?:eerst\s+)?een\s+voorstel|"
                    r"bevestig\s+niets|sla\s+niets\s+op))?")
        patterns = (
            rf"maak\s+(?:daarvoor|hiervoor)\s+{bot}{tail}",
            rf"ik\s+wil\s+(?:daarvoor|hiervoor)\s+(?:nu\s+)?{bot_with_amount}{tail}",
            rf"ik\s+wil\s+(?:hier|er)\s+(?:nu\s+)?(?:ook\s+)?{bot_with_amount}\s+bij{tail}",
            rf"(?:kun|kan)\s+je\s+(?:daarvoor|hiervoor)\s+{bot}\s+voorbereiden{tail}",
            rf"voeg\s+(?:hier|erbij|hieraan|daaraan)\s+{bot}\s+aan\s+toe{tail}",
            rf"maak\s+(?:voor|bij|aan)\s+{target}\s+{bot}{tail}",
            rf"maak\s+{bot_with_amount}\s+(?:voor|bij)\s+{target}{tail}",
            rf"(?:kun|kan)\s+je\s+(?:voor|bij)\s+{target}\s+(?:ook\s+)?{bot}\s+voorbereiden{tail}",
            rf"ik\s+wil\s+(?:nu\s+)?voor\s+{target}\s+{bot}\s+met\s+{amount}\s+budget{tail}",
            rf"(?:kun|kan)\s+je\s+(?:ook\s+)?{bot_with_amount}\s+(?:voor|bij)\s+{target}\s+(?:maken|aanmaken|voorbereiden){tail}",
            rf"(?:voeg|koppel)\s+(?:ook\s+)?{bot_with_amount}\s+(?:toe\s+)?(?:aan|bij|voor)\s+{target}{tail}",
            rf"(?:voeg|koppel)\s+(?:voor|aan|bij)\s+{target}\s+(?:ook\s+)?{bot_with_amount}\s+(?:toe|aan){tail}",
            rf"ik\s+wil\s+(?:ook\s+)?{bot_with_amount}\s+(?:voor|bij|aan)\s+{target}{tail}",
            rf"maak\s+(?:op\s+basis\s+van|voor)\s+{target}\s+{bot_with_amount}{tail}",
            rf"(?:en\s+)?{bot}\s+(?:voor|bij)\s+{target}\?\s*{amount}\s+budget{tail}\s*;\s*eerst\s+een\s+voorstel",
        )
        utterance_supported = any(
            re.fullmatch(rf"{pattern}{guidance}", utterance, re.IGNORECASE)
            for pattern in patterns
        ) or self._bounded_immediate_bot_request(message, target)
        resolver = FinnV2EntityResolutionService(self.session)
        for entity_type, expected in (("setup", setup_id), ("strategy", strategy_id)):
            try:
                candidates = await resolver._entity_candidates(user_id=user_id, entity_type=entity_type)
            except Exception:
                logger.exception("FINN immediate bot target owner lookup failed")
                return reject("owner_lookup_failed")
            named = resolver._explicit_message_matches(message, candidates)
            if any(str(row.get("id") or row.get(f"{entity_type}_id") or "") != expected for row in named):
                return reject("competing_named_entity")
            explicit_name = FinnV2RequestAnalysisService._extract_quoted_entity_name(
                message, "setup" if entity_type == "setup" else "strateg",
            )
            if explicit_name and re.match(
                r"(?:die\s+)?(?:bij|aan|van)\s+(?:het|de)?\s*"
                r"(?:(?:zojuist|net)\s+(?:aangemaakte?|opgeslagen)\s+|"
                r"(?:dit|dat|deze)\s+)"
                r"(?:[A-Z]{2,8}\s+)?(?:DCA[-\s]+)?(?:plan|setup)\b",
                explicit_name, re.IGNORECASE,
            ):
                explicit_name = None
            if explicit_name and not any(
                str(row.get("id") or row.get(f"{entity_type}_id") or "") == expected
                for row in named
            ):
                return reject("unmatched_explicit_name")
        if not utterance_supported:
            # The direct confirmed pair has passed owner/lineage/asset/name
            # checks. Natural wording still needs an independent semantic
            # action-and-target verdict before it may be bound to a proposal.
            context["immediate_bot_pair_semantic_candidate"] = True
            return reject("unsupported_utterance")
        context["immediate_bot_pair_guard_reason"] = "accepted"
        return True

    @staticmethod
    def _is_collecting_guided_draft(*, request_plan) -> bool:
        state = dict(getattr(request_plan, "operation_state", {}) or {})
        return (
            getattr(request_plan, "operation_id", None)
            in {"create_setup", "create_strategy", "create_bot"}
            and bool(state.get("missing_required_inputs"))
        )

    async def _persist_result(self, result) -> None:
        existing = await self.results.get_for_run_version(
            run_id=result.run_id,
            user_id=result.user_id,
            orchestrator_version=result.orchestrator_version,
        )
        if existing is not None:
            raise ValueError("orchestrator_result_exists")
        await self.results.create(
            id=result.orchestrator_result_id,
            run_id=result.run_id,
            user_id=result.user_id,
            orchestrator_version=result.orchestrator_version,
            analysis_version=result.analysis.analysis_version,
            planning_version=result.tool_plan.planning_version,
            interaction_mode=result.analysis.interaction_mode,
            subject_scopes_json=result.analysis.subject_scopes,
            required_domains_json=result.domain_requirements.required_domains,
            optional_domains_json=result.domain_requirements.optional_domains,
            tool_plan_json=result.tool_plan.dict(),
            snapshot_id=result.snapshot_id,
            validation_id=result.validation_id,
            outcome=result.outcome,
            selected_clarification_json=result.selected_clarification.dict() if result.selected_clarification else None,
            unavailable_codes_json=result.unavailable_codes,
            uncertainty_codes_json=result.uncertainty_codes,
            created_at=result.created_at,
        )

    async def _update_conversation_context(
        self,
        *,
        conversation_id: str,
        user_id: int,
        existing_context: dict,
        result,
        verified_response,
        tool_results=(),
    ) -> None:
        """Persist a durable lineage without letting failed turns poison context."""
        selectors = dict(getattr(result.tool_plan, "entity_selectors", {}) or {})
        request_plan = getattr(result.analysis, "request_plan", None)
        context = dict(existing_context or {})
        context.pop("verified_immediate_bot_pair_default", None)
        context.pop("immediate_bot_pair_guard_reason", None)
        from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService

        contract_view = await self._contract_execution_view(
            run_id=getattr(result, "run_id", None) or getattr(verified_response, "run_id", "")
        )
        had_canonical_state = context.get("conversation_state_version") == FinnV2OperationStateService.CONTEXT_STATE_VERSION
        context["conversation_state_version"] = FinnV2OperationStateService.CONTEXT_STATE_VERSION
        verified_context = dict(context.get("last_verified_context") or {})
        # The immutable contract target has already won the explicit-turn,
        # guided-flow, lineage and workspace precedence decision. Never let a
        # later tool selector or workspace projection replace it in durable
        # continuation state.
        resolved_asset = (
            contract_view.get("target_asset")
            or selectors.get("asset")
            or getattr(result.analysis, "explicit_asset", None)
            or verified_context.get("resolved_entities", {}).get("asset")
        )
        evidence_entities = self._resolved_entities_from_tool_results(tool_results)
        resolved_setup_id = selectors.get("setup_id") or getattr(result.analysis, "explicit_setup_id", None) or evidence_entities.get("setup_id") or verified_context.get("resolved_entities", {}).get("setup_id")
        resolved_strategy_id = selectors.get("strategy_id") or getattr(result.analysis, "explicit_strategy_id", None) or evidence_entities.get("strategy_id") or verified_context.get("resolved_entities", {}).get("strategy_id")
        resolved_bot_id = selectors.get("bot_id") or getattr(result.analysis, "explicit_bot_id", None) or evidence_entities.get("bot_id") or verified_context.get("resolved_entities", {}).get("bot_id")
        operation_state = dict(getattr(request_plan, "operation_state", {}) or {})
        response_mode = getattr(verified_response, "mode", None) or result.analysis.interaction_mode
        operation_id = contract_view.get("operation_id") or getattr(request_plan, "operation_id", None)
        # A deterministic unavailable/clarification can be verifier-valid as a
        # delivery, but it is not a reusable factual conclusion for a later
        # turn.  Preserve the last usable grounded context instead.
        provenance = dict(getattr(verified_response, "reasoning_provenance", {}) or {})
        requires_lineage_proof = had_canonical_state
        is_contract_limited = provenance.get("reasoning_source") == "contract_evidence_limitation"
        is_verified = (
            getattr(verified_response, "verifier_status", None) in {"passed", "repaired"}
            and not is_contract_limited
            and response_mode in {"READ", "EVALUATE"}
            and operation_id not in {
                "off_topic", "unsupported_financial_operation",
                "explain_financial_concept", "explain_previous_evidence",
                "reformulate_previous_response",
            }
            and bool(getattr(verified_response, "evidence_refs_used", []) or [])
            and (not requires_lineage_proof or provenance.get("lineage_eligible") is True)
        )
        is_released = (
            getattr(verified_response, "verifier_status", None) in {"passed", "repaired"}
            and response_mode in {"READ", "EVALUATE"}
            and operation_id not in {"off_topic", "unsupported_financial_operation"}
            and bool(getattr(verified_response, "direct_answer", None))
        )
        if is_released:
            # A released response is safe to restyle on a later turn even
            # when it intentionally has no evidence ledger, such as a
            # deterministic financial-concept explanation. It is distinct
            # from verified evidence lineage and cannot authorize evidence
            # explanation or an action.
            context["last_released_context"] = {
                "context_version": "finn_v2.released-lineage.v1",
                "operation_id": operation_id,
                "mode": response_mode,
                "run_id": getattr(verified_response, "run_id", None),
                "response": getattr(verified_response, "direct_answer", None),
                "conclusion": getattr(verified_response, "main_observation", None),
                "evidence_refs": list(getattr(verified_response, "evidence_refs_used", []) or []),
                "resolved_entities": {
                    key: value for key, value in {
                        "asset": resolved_asset, "setup_id": resolved_setup_id,
                        "strategy_id": resolved_strategy_id, "bot_id": resolved_bot_id,
                    }.items() if value is not None
                },
            }
        if is_verified:
            verified_context = {
                "verified_response_id": getattr(verified_response, "verified_response_id", None),
                "operation_id": operation_id,
                "contract_version": getattr(request_plan, "operation_contract_version", None),
                "mode": response_mode,
                "conclusion": getattr(verified_response, "main_observation", None),
                "response": getattr(verified_response, "direct_answer", None),
                "run_id": getattr(verified_response, "run_id", None),
                "evidence_refs": list(getattr(verified_response, "evidence_refs_used", []) or []),
                "required_scopes": list(getattr(request_plan, "required_information_scopes", []) or []),
                "resolved_entities": {
                    key: value for key, value in {
                        "asset": resolved_asset, "setup_id": resolved_setup_id,
                        "strategy_id": resolved_strategy_id, "bot_id": resolved_bot_id,
                    }.items() if value is not None
                },
            }
            context.update(
                {
                "last_user_goal": getattr(request_plan, "user_goal", None),
                "last_mode": response_mode,
                "resolved_asset": resolved_asset,
                "resolved_setup_id": resolved_setup_id,
                "resolved_strategy_id": resolved_strategy_id,
                "resolved_bot_id": resolved_bot_id,
                "last_evidence_refs": list(getattr(verified_response, "evidence_refs_used", []) or []),
                "last_verified_response_id": getattr(verified_response, "verified_response_id", None),
                "open_proposal_id": getattr(verified_response, "proposal_id", None),
                "last_verified_conclusion": getattr(verified_response, "main_observation", None),
                "last_verified_response_text": getattr(verified_response, "direct_answer", None),
                "last_verified_run_id": getattr(verified_response, "run_id", None),
                "last_primary_domains": list(getattr(request_plan, "primary_domains", []) or []),
                "last_required_information_scopes": list(getattr(request_plan, "required_information_scopes", []) or []),
                }
            )
        else:
            # A downgraded analysis cannot become a factual conclusion, but
            # evidence/reformulation follow-ups may safely reference its
            # retained provenance without receiving that conclusion.
            if (
                (
                    response_mode == "EVALUATE"
                    or (
                        getattr(request_plan, "operation_id", None) == "evaluate_plan"
                        and getattr(verified_response, "verifier_status", None) == "downgraded"
                    )
                )
                and operation_id not in {
                    "off_topic", "unsupported_financial_operation",
                    # Follow-ups consume existing lineage; a limited
                    # follow-up must never replace its durable source record.
                    "explain_previous_evidence", "reformulate_previous_response",
                }
            ):
                context["last_degraded_context"] = {
                    "context_version": "finn_v2.degraded-lineage.v1",
                    "operation_id": operation_id,
                    "user_goal": getattr(request_plan, "user_goal", None),
                    "mode": response_mode,
                    "conversation_id": conversation_id,
                    "run_id": getattr(verified_response, "run_id", None),
                    "evidence_refs": list(getattr(verified_response, "evidence_refs_used", []) or []),
                    "evidence_scopes": list(getattr(request_plan, "required_information_scopes", []) or []),
                    "terminal_status": self._degraded_terminal_status(
                        verified_response=verified_response,
                        is_contract_limited=is_contract_limited,
                    ),
                    "verifier_status": getattr(verified_response, "verifier_status", None),
                    "reason_codes": list(getattr(verified_response, "uncertainty_codes", []) or []),
                    "released_response_sections": [
                        {"kind": "verification_limitation", "text": "De eerdere beoordeling is niet als geverifieerde financiële conclusie vrijgegeven."},
                        {"kind": "evidence_availability", "text": "Beschikbare evidence kan wel worden toegelicht."},
                    ],
                    # Only fields already delivered to the user are eligible
                    # for a later safe reformulation.
                    "released_response": {
                        "direct_answer": getattr(verified_response, "direct_answer", None),
                        "main_observation": getattr(verified_response, "main_observation", None),
                        "uncertainty_summary": getattr(verified_response, "uncertainty_summary", None),
                        "next_step": getattr(getattr(verified_response, "next_step", None), "instruction", None),
                    },
                    "financial_conclusion_verified": False,
                    "resolved_entities": {
                        key: value for key, value in {
                            "asset": resolved_asset, "setup_id": resolved_setup_id,
                            "strategy_id": resolved_strategy_id, "bot_id": resolved_bot_id,
                        }.items() if value is not None
                    },
                }
            if operation_id in {"off_topic", "unsupported_financial_operation"}:
                context["last_safe_terminal_context"] = {
                    "context_version": "finn_v2.safe-terminal-boundary.v1",
                    "operation_id": operation_id,
                    "mode": response_mode,
                    "run_id": getattr(verified_response, "run_id", None),
                    "terminal_reason": (
                        "outside_finn_scope"
                        if operation_id == "off_topic"
                        else "unsupported_financial_operation"
                    ),
                }
            context["last_turn_diagnostics"] = {
                "operation_id": getattr(request_plan, "operation_id", None),
                "mode": response_mode,
                "verifier_status": getattr(verified_response, "verifier_status", None),
                "reason_codes": list(getattr(verified_response, "uncertainty_codes", []) or []),
            }
        context["last_verified_context"] = {key: value for key, value in verified_context.items() if value is not None}
        if operation_state.get("status") == "cancelled":
            context.pop("operation_state", None)
            context.pop("active_guided_operation", None)
            context["last_turn_diagnostics"] = {
                "operation_id": operation_state.get("operation_id"),
                "mode": response_mode,
                "verifier_status": getattr(verified_response, "verifier_status", None),
                "reason_codes": ["guided_operation_cancelled"],
            }
        elif operation_state:
            collected_inputs = dict(operation_state.get("collected_inputs") or {})
            input_sources = dict(operation_state.get("input_sources") or {})
            if (
                operation_state.get("operation_id") == "create_setup"
                and input_sources.get("quote_currency") == "explicit"
                and str(collected_inputs.get("symbol") or "").upper()
                and str(collected_inputs.get("quote_currency") or "").upper() in {"EUR", "USDT"}
            ):
                # A completed draft may cease to be the active guided state.
                # Retain only the user's explicit market choice for the same
                # asset in this owner-scoped conversation.
                context["last_setup_pair_choice"] = {
                    "symbol": str(collected_inputs["symbol"]).upper(),
                    "quote_currency": str(collected_inputs["quote_currency"]).upper(),
                }
            previous_guided = dict(context.get("active_guided_operation") or {})
            if operation_state.get("operation_id") == "create_strategy" and operation_state.get("status") == "collecting":
                if previous_guided.get("operation_id") == "create_strategy" and previous_guided.get("original_request"):
                    operation_state["original_request"] = str(previous_guided["original_request"])
                else:
                    current_run = await self.runs.get_by_id_for_user(
                        run_id=result.run_id, user_id=user_id,
                    )
                    if current_run is not None:
                        operation_state["original_request"] = str(current_run.message or "")
            proposal_id = getattr(verified_response, "proposal_id", None)
            if proposal_id:
                operation_state.update(
                    {
                        "status": "proposed",
                        "open_proposal_id": proposal_id,
                        "missing_required_inputs": [],
                        "next_missing_input": None,
                    }
                )
            context["active_guided_operation"] = operation_state
            # New conversations have a single typed guided-operation field.
            # The legacy value is read only for historical planless contexts.
            context.pop("operation_state", None)
        await self.conversations.update_context(
            conversation_id=conversation_id,
            user_id=user_id,
            context={key: value for key, value in context.items() if value is not None},
        )
        if hasattr(self.session, "execute"):
            # context_json is retained as a backward-compatible projection;
            # the next new run reads these continuation records from this
            # run's persisted contract instead.
            await self.runtime_contracts.record_conversation_state(
                run_id=result.run_id,
                lineage_state={
                    key: context[key]
                    for key in (
                        "last_verified_context",
                        "last_released_context",
                        "last_degraded_context",
                        "last_safe_terminal_context",
                    )
                    if key in context
                },
                guided_state=dict(context.get("active_guided_operation") or {}),
            )

    @staticmethod
    def _resolved_entities_from_tool_results(tool_results) -> dict:
        """Project owner-scoped IDs returned by this run's successful tools."""
        resolved = {}
        allowed_fields = ("setup_id", "strategy_id", "bot_id")
        for result in tool_results or ():
            if not getattr(result, "success", False) or getattr(result, "status", None) != "completed":
                continue
            summary = dict(getattr(result, "result_summary", None) or {})
            for field in allowed_fields:
                value = summary.get(field)
                if value is None:
                    continue
                try:
                    resolved[field] = int(value)
                except (TypeError, ValueError):
                    continue
        return resolved

    async def _contract_execution_view(self, *, run_id: str) -> dict:
        """Return authoritative selection fields when a persisted contract exists."""
        get_for_run = getattr(self.runtime_contracts, "get_for_run", None)
        if not callable(get_for_run):
            return {}
        row = await get_for_run(run_id=run_id)
        if row is None:
            return {}
        return FinnV2RuntimeContractRepository.execution_view(row)

    @staticmethod
    def _degraded_terminal_status(*, verified_response, is_contract_limited: bool) -> str:
        if is_contract_limited:
            return "contract_limited"
        if getattr(verified_response, "verifier_status", None) == "rejected":
            return "rejected"
        if getattr(verified_response, "mode", None) == "UNAVAILABLE":
            return "unavailable"
        return "downgraded"

    @staticmethod
    def _rejected_response_lineage(*, rejection: FinnV2VerifierRejected, run_id: str):
        """Project a reject into the common safe terminal lineage boundary."""
        draft = rejection.draft
        return SimpleNamespace(
            verifier_status="rejected",
            mode=normalize_interaction_mode(draft.mode),
            run_id=run_id,
            evidence_refs_used=sorted(set(draft.evidence_refs_used or [])),
            uncertainty_codes=list(rejection.verifier.reason_codes or []),
            reasoning_provenance=dict(draft.reasoning_provenance or {}),
        )

    def consume_phase_outcome(self) -> LifecyclePhaseOutcome:
        if self.phase_outcome is None:
            raise RuntimeError("orchestrator_phase_outcome_missing")
        return self.phase_outcome

    def _build_phase_outcome(self, *, result, verified_response) -> LifecyclePhaseOutcome:
        # A verifier-delivered response is the terminal authority. In
        # particular, a safe limited EVALUATE response can be delivered after
        # request analysis initially identified missing context; retaining the
        # earlier clarification would discard the verified contract response.
        if result.outcome == "clarification_required" and verified_response is None:
            return LifecyclePhaseOutcome(
                terminal_status="clarification_required",
                interaction_mode=result.analysis.interaction_mode,
                orchestrator_result_id=result.orchestrator_result_id,
            )
        if result.outcome == "unavailable" and verified_response is None:
            return LifecyclePhaseOutcome(
                terminal_status="unavailable",
                interaction_mode=result.analysis.interaction_mode,
                orchestrator_result_id=result.orchestrator_result_id,
            )
        if result.outcome == "failed" and verified_response is None:
            return LifecyclePhaseOutcome(
                terminal_status="failed",
                interaction_mode=result.analysis.interaction_mode,
                orchestrator_result_id=result.orchestrator_result_id,
            )
        if verified_response is None:
            raise RuntimeError("orchestrator_phase_outcome_incomplete")
        verifier_status = getattr(verified_response, "verifier_status", None)
        if verifier_status == "downgraded":
            terminal_status = "downgraded"
        elif verifier_status in {"passed", "repaired"}:
            # A repaired response has passed the same terminal verifier after
            # one bounded structural repair. It is a valid delivered result,
            # not an orchestration failure.
            terminal_status = "completed"
        else:
            raise RuntimeError("orchestrator_phase_outcome_invalid_verifier_status")
        return LifecyclePhaseOutcome(
            terminal_status=terminal_status,
            interaction_mode=getattr(verified_response, "mode", None) or result.analysis.interaction_mode,
            orchestrator_result_id=result.orchestrator_result_id,
            verifier_action="deliver",
        )

    async def _append_trace(self, *, run_id: str, user_id: int, trace_id: str, event_type: str, payload_json: dict) -> None:
        await self.traces.append_event(
            run_id=run_id,
            user_id=user_id,
            trace_id=trace_id,
            event_type=event_type,
            payload_json=payload_json,
        )

    def _is_visible_run(self, run) -> bool:
        return getattr(run, "visibility", None) == "visible" or getattr(run, "feature_mode", None) == "visible_readonly"

    def _should_run_policy(self, *, run, user_id: int) -> bool:
        return self._is_visible_run(run) or self.flags.should_run_block5_shadow(user_id)

    def _should_run_reasoning(self, *, run, user_id: int) -> bool:
        return self._is_visible_run(run) or self.flags.should_run_block6_shadow(user_id)

    def _should_run_verifier(self, *, run, user_id: int) -> bool:
        return self._is_visible_run(run) or self.flags.should_run_block7_shadow(user_id)

    async def _transition_phase(
        self,
        *,
        run_id: str,
        user_id: int,
        next_status: str,
        interaction_mode: Optional[str],
    ) -> None:
        if self.phase_transition is None:
            return
        # The owned lifecycle writes its next phase in a fresh session. Commit
        # accumulated tool/evidence state first so that session cannot wait on
        # this session's uncommitted trace sequence.
        await self._commit_persistence_boundary(stage=f"before_{next_status}_transition")
        await self.phase_transition(
            run_id=run_id,
            user_id=user_id,
            next_status=next_status,
            interaction_mode=interaction_mode,
            response_source="v2_runtime",
        )

    async def _commit_persistence_boundary(self, *, stage: str) -> None:
        commit = getattr(self.session, "commit", None)
        if not callable(commit):
            return
        try:
            await commit()
        except Exception:
            rollback = getattr(self.session, "rollback", None)
            if callable(rollback):
                try:
                    await rollback()
                except Exception:
                    logger.exception(
                        "FINN V2 orchestrator boundary rollback failed",
                        extra={"failure_stage": stage},
                    )
            logger.exception(
                "FINN V2 orchestrator persistence boundary failed",
                extra={"failure_stage": stage},
            )
            raise
