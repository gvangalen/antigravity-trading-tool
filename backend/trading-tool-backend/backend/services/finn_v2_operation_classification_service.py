"""Registry-backed semantic operation selection for new FINN V2 runs.

Only the structured provider selects an operation for free user text.  This
module may normalize and validate facts, but must never turn those facts back
into a second local intent router.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry, OperationContract
from backend.domain.finn_trader_profile_action_contract import explicit_profile_note_addition
from backend.services.finn_v2_request_preprocessor_service import (
    FinnV2PreprocessedRequest,
    FinnV2RequestPreprocessorService,
)
from backend.services.finn_v2_structured_operation_selector_service import (
    FinnV2StructuredOperationSelectorService,
)
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService
from backend.services.finn_v2_operation_resolver_service import FinnV2OperationResolverService
from backend.services.finn_v2_target_asset_resolver import FinnV2TargetAssetResolver
from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
from backend.services.watchlist_conversation_service import replacement_mentions
from backend.utils import openai_client


@dataclass(frozen=True)
class SemanticOperationClassification:
    operation_id: str
    action: str
    domain: str
    discourse: str
    confidence: str
    selector_source: str = "deterministic"
    candidate_operation_ids: tuple[str, ...] = ()
    supported: bool = True
    reason_code: Optional[str] = None
    unsupported_capability: Optional[str] = None
    selected_entities: Mapping[str, str] = field(default_factory=dict)
    selected_target_asset: Optional[str] = None
    selected_conversation_reference: Optional[str] = None
    required_inputs: tuple[str, ...] = ()
    supplied_inputs: Mapping[str, object] = field(default_factory=dict)
    derived_inputs: Mapping[str, object] = field(default_factory=dict)
    selected_missing_inputs: tuple[str, ...] = ()
    clarification_required: bool = False
    semantic_frame: Mapping[str, object] = field(default_factory=dict)


class FinnV2OperationClassificationService:
    """Select an operation from registry metadata and conversation lineage."""

    def __init__(
        self,
        registry: Optional[FinnV2OperationRegistry] = None,
        preprocessor: Optional[FinnV2RequestPreprocessorService] = None,
        structured_selector: Optional[FinnV2StructuredOperationSelectorService] = None,
        resolver: Optional[FinnV2OperationResolverService] = None,
    ):
        self.registry = registry or FinnV2OperationRegistry()
        self.preprocessor = preprocessor or FinnV2RequestPreprocessorService()
        self.structured_selector = structured_selector or FinnV2StructuredOperationSelectorService()
        self.resolver = resolver or FinnV2OperationResolverService(self.registry)
        self.operation_state = FinnV2OperationStateService()

    def classify(
        self,
        *,
        message: str,
        conversation_context: Optional[Mapping[str, object]] = None,
        workspace_hints: Optional[Mapping[str, object]] = None,
        client_context: Optional[Mapping[str, object]] = None,
        selector_timeout_seconds: Optional[int] = None,
        selector_max_output_tokens: Optional[int] = None,
    ) -> SemanticOperationClassification:
        facts = self.preprocessor.preprocess(
            message=message, workspace_hints=workspace_hints, client_context=client_context
        )
        if self._explicit_denied_creation_request(message):
            contract = self.registry.require_supported("clarify_request")
            return self._result(
                contract.operation_id, facts, "high", "registry_constraint", (contract,),
                conversation_context=conversation_context,
            )
        guided_contract = self._guided_continuation_contract(facts=facts, context=conversation_context or {})
        if guided_contract is not None:
            return self._result(
                guided_contract.operation_id,
                facts,
                "high",
                "guided_state",
                (guided_contract,),
                conversation_context=conversation_context,
            )
        feed_event = (conversation_context or {}).get("feed_event") or {}
        if (
            isinstance(feed_event, Mapping)
            and feed_event.get("read_only_context") is True
            and feed_event.get("action_authorized") is False
            and feed_event.get("target_id") is not None
            and facts.action_polarity in {"read", "evaluate"}
            and re.search(r"\b(?:lees|read|lies|toon|show|zeige)\b", facts.normalized_text)
        ):
            # A feed proposal ID is not a plan ID. When the user explicitly
            # asks to reread its owner-resolved target, select that read
            # contract before a generic plan assessment can swallow it.
            read_operation = {
                "setup": "read_active_setup",
                "strategy": "read_linked_strategy",
                "bot": "read_linked_bot",
            }.get(str(feed_event.get("target_type") or ""))
            if read_operation:
                contract = self.registry.require_supported(read_operation)
                return self._result(
                    contract.operation_id, facts, "high", "feed_target_read_constraint",
                    (contract,), conversation_context=conversation_context,
                )
        if self._is_explicit_setup_collection_read(message) or self._is_explicit_saved_setup_read(message, facts):
            contract = self.registry.require_supported("read_active_setup")
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_read_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        if self._is_score_explanation(message, facts):
            contract = self.registry.require_supported("explain_score")
            return self._result(
                contract.operation_id, facts, "high", "registry_constraint", (contract,),
                conversation_context=conversation_context,
            )
        explicit_create_operation = self._explicit_guided_create_operation(message=message, facts=facts)
        if explicit_create_operation:
            # An explicit create verb plus one typed domain object maps to one
            # existing registry contract. This starts guided collection without
            # paying for a redundant provider classification; the action
            # contract still owns every input, policy and execution decision.
            contract = self.registry.require_supported(explicit_create_operation)
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        candidates = self._selector_manifest()
        if self._is_workspace_setup_field_read(
            message=message,
            facts=facts,
            workspace_hints=workspace_hints,
            client_context=client_context,
        ):
            contract = self.registry.require_supported("read_active_setup")
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "workspace_setup_contract",
                (contract,),
                conversation_context=conversation_context,
            )
        explicit_mutation_operation = self._explicit_mutation_operation(
            message=message,
            facts=facts,
            workspace_hints=workspace_hints,
            client_context=client_context,
        )
        if explicit_mutation_operation:
            contract = self.registry.require_supported(explicit_mutation_operation)
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_mutation_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        replacement = replacement_mentions(message, DEFAULT_ASSET_CATALOG)
        if replacement:
            # A two-asset replacement is a mutation request. With an explicit
            # watchlist/follow cue, collect the destination through the
            # registered add contract. Without a scope, ask before acting.
            operation_id = "watchlist_add" if "watchlist" in facts.explicit_entities else "clarify_request"
            contract = self.registry.require_supported(operation_id)
            return self._result(
                operation_id, facts, "high", "registry_mutation_constraint" if operation_id == "watchlist_add"
                else "registry_constraint", (contract,), conversation_context=conversation_context,
            )
        if (
            facts.discourse_act == "operation_request"
            and facts.action_polarity == "update"
            and facts.primary_entity is None
            and not facts.explicit_entities
            and not facts.referenced_asset
            and not (conversation_context or {}).get("active_guided_operation")
            and not (conversation_context or {}).get("previous_action_result")
        ):
            # A request to change an unspecified trading approach has no
            # owner-scoped target or concrete outcome. Ask what to change;
            # do not let a model turn the mutation into an unrelated review.
            contract = self.registry.require_supported("clarify_request")
            return self._result(
                contract.operation_id, facts, "high", "registry_constraint",
                (contract,), conversation_context=conversation_context,
            )
        if facts.discourse_act == "capability":
            # Capability is a registry-defined informational operation once
            # the deterministic preprocessor has identified the discourse
            # act. Do not make this safe read depend on provider availability.
            contract = self.registry.require_supported("capability")
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_capability_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        if (
            facts.discourse_act == "evaluation"
            and facts.primary_entity == "plan"
            and facts.explicit_plan_subject
        ):
            # The multilingual preprocessor has already produced the complete
            # typed semantic frame for an explicit plan assessment. Repeating
            # that same classification through the provider consumes the
            # reasoning budget without adding ambiguity resolution. The
            # evaluation itself still uses the real reasoning provider.
            contract = self.registry.require_supported("evaluate_plan")
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_evaluation_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        deterministic_read_operation = self._deterministic_graph_read_operation(facts)
        if deterministic_read_operation:
            # These registry reads are fully identified by typed request facts
            # and have model_policy="never". Avoid making their availability
            # depend on a redundant selector-provider round trip. Persisted
            # guided state has priority, so slot answers cannot become reads.
            contract = self.registry.require_supported(deterministic_read_operation)
            return self._result(
                contract.operation_id,
                facts,
                "high",
                "registry_read_constraint",
                (contract,),
                conversation_context=conversation_context,
            )
        candidates = self._guided_candidates(facts=facts, context=conversation_context or {}, candidates=candidates)
        candidates = self._lineage_candidates(facts=facts, context=conversation_context or {}, candidates=candidates)
        selection, error = self.structured_selector.select(
            message=message,
            candidate_contracts=candidates,
            facts={
                "entities": facts.explicit_entities,
                "action_polarity": facts.action_polarity,
                "discourse_act": facts.discourse_act,
                "referenced_asset": facts.referenced_asset,
                "normalized_text": facts.normalized_text,
                "domain_hint": facts.domain_hint,
                "financial_concept": facts.financial_concept,
            },
            verified_context=self._safe_conversation_state(conversation_context or {}),
            timeout_seconds=selector_timeout_seconds,
            max_output_tokens=selector_max_output_tokens,
        )
        if selection is not None:
            selection = self.resolver.resolve(
                selection=selection,
                candidates=candidates,
                conversation_context=conversation_context or {},
                request_facts={
                    "domain_hint": facts.domain_hint,
                    "action_polarity": facts.action_polarity,
                    "discourse_act": facts.discourse_act,
                    "financial_execution_intent": facts.financial_execution_intent,
                    "ambiguous_reference": facts.ambiguous_reference,
                    "explicit_entities": facts.explicit_entities,
                    "explicit_plan_subject": facts.explicit_plan_subject,
                    "linked_graph_relationship": facts.linked_graph_relationship,
                    "primary_entity": facts.primary_entity,
                    "financial_concept": facts.financial_concept,
                    "normalized_text": facts.normalized_text,
                },
            )
        safe_terminal_operations = {
            "clarify_request", "off_topic", "unsupported_financial_operation",
        }
        # A context-bound lineage request has an independently persisted safe
        # source record. Do not discard a schema-valid model selection merely
        # because it is less certain than a fresh action request; the
        # downstream registry validator still requires that source record.
        lineage_operations = {
            "explain_previous_evidence", "reformulate_previous_response", "evaluate_bot",
        }
        has_safe_lineage = bool(
            (conversation_context or {}).get("last_verified_context")
            or (conversation_context or {}).get("last_released_context")
            or (conversation_context or {}).get("last_verified_conclusion")
            or (conversation_context or {}).get("last_degraded_context")
        )
        safe_terminal_explanation = bool(
            selection is not None
            and selection.operation_id == "explain_previous_evidence"
            and isinstance((conversation_context or {}).get("last_safe_terminal_context"), Mapping)
        )
        if selection is not None and (
            selection.confidence >= 0.75
            or selection.operation_id in safe_terminal_operations
            or (
                selection.operation_id in lineage_operations
                and (has_safe_lineage or safe_terminal_explanation)
            )
        ):
            return self._result(
                selection.operation_id, facts, "high", "structured", candidates,
                selection=selection, conversation_context=conversation_context,
            )
        # A malformed, unavailable, or low-confidence selector response is a
        # typed terminal outcome.  Do not choose a nearby local operation:
        # doing so would reintroduce the retired keyword/default router.
        return self._result(
            "unavailable",
            facts,
            "none",
            "provider_unavailable",
            candidates,
            unsupported_capability=error or "selector_confidence_insufficient",
            conversation_context=conversation_context,
        )

    async def classify_async(
        self,
        *,
        message: str,
        conversation_context: Optional[Mapping[str, object]] = None,
        workspace_hints: Optional[Mapping[str, object]] = None,
        client_context: Optional[Mapping[str, object]] = None,
        selector_timeout_seconds: Optional[int] = None,
        selector_max_output_tokens: Optional[int] = None,
    ) -> SemanticOperationClassification:
        """Execute the unchanged classifier with an async provider boundary."""
        captured: dict[str, Any] = {}

        def capture_provider(**kwargs: Any) -> Mapping[str, Any]:
            captured.update(kwargs)
            return {"error": "selector_request_captured"}

        probe = FinnV2OperationClassificationService(
            registry=self.registry,
            preprocessor=self.preprocessor,
            structured_selector=FinnV2StructuredOperationSelectorService(provider=capture_provider),
            resolver=self.resolver,
        )
        arguments = {
            "message": message,
            "conversation_context": conversation_context,
            "workspace_hints": workspace_hints,
            "client_context": client_context,
            "selector_timeout_seconds": selector_timeout_seconds,
            "selector_max_output_tokens": selector_max_output_tokens,
        }
        probe_result = probe.classify(**arguments)
        if not captured:
            return probe_result
        response = await openai_client.ask_gpt_structured_response_async(**captured)
        resolved = FinnV2OperationClassificationService(
            registry=self.registry,
            preprocessor=self.preprocessor,
            structured_selector=FinnV2StructuredOperationSelectorService(provider=lambda **_kwargs: response),
            resolver=self.resolver,
        )
        return resolved.classify(**arguments)

    def _selector_manifest(self) -> tuple[OperationContract, ...]:
        """Return the versioned registry manifest, not retrieved local guesses."""
        return self.registry.list()

    @staticmethod
    def _explicit_mutation_operation(
        *,
        message: str,
        facts: FinnV2PreprocessedRequest,
        workspace_hints: Optional[Mapping[str, object]],
        client_context: Optional[Mapping[str, object]],
    ) -> Optional[str]:
        """Resolve one explicit registry mutation without a provider round-trip."""
        entities = set(facts.explicit_entities).intersection({"setup", "strategy", "bot"})
        polarity = str(facts.action_polarity or "")
        normalized_message = str(message or "").casefold()
        if (
            facts.discourse_act == "operation_request"
            and polarity in {"add", "update"}
            and explicit_profile_note_addition(message)
            and not entities
        ):
            return "save_trader_profile"
        if (
            facts.discourse_act == "operation_request"
            and polarity == "update"
            and facts.primary_entity == "profile"
            and "profile" in facts.explicit_entities
        ):
            # The profile is an owner-scoped singleton. Its existing action
            # contract still collects typed fields and requires confirmation.
            return "save_trader_profile"
        if (
            facts.discourse_act == "operation_request"
            and polarity in {"add", "update"}
            and "setup" in entities
            and not ({"strategy", "bot"} & entities)
            and FinnV2OperationStateService.explicit_weekly_dca_day_update(message)
        ):
            # Adding a buying day to an existing Smart DCA changes its saved
            # cadence; it is not a new-object add operation.
            return "update_setup"
        if (
            facts.discourse_act == "operation_request"
            and polarity == "update"
            and facts.primary_entity == "indicator_configuration"
            and "indicator_configuration" in facts.explicit_entities
        ):
            # A typed change to an indicator cannot become a watchlist write.
            # The proposal still needs its owner, exact market and confirmation.
            return "update_indicator_configuration"
        if (
            facts.discourse_act == "operation_request"
            and polarity in {"delete", "remove"}
            and "indicator_configuration" in facts.explicit_entities
            and re.search(
                r"\b(?:indicatorconfiguratie|indicator\s+configuration|"
                r"indikator(?:en)?konfiguration)\b",
                normalized_message,
            )
            and not re.search(r"\b(?:niet|not|nicht)\b", normalized_message)
        ):
            # A named indicator configuration is an exact action target, even
            # when the model also sees a setup in the current workspace.
            return "delete_indicator_configuration"
        # A direct change request remains an action even when its second
        # sentence asks FINN to clarify the target. The choice is still
        # owner-scoped and no write happens before proposal confirmation.
        imperative_update = bool(re.match(
            r"\s*(?:(?:please|bitte)\s+)?(?:wijzig|verander|change|update|modify|"
            r"ändere|aendere|aktualisiere)\b",
            str(message or ""), re.IGNORECASE,
        )) and not bool(re.match(
            r"\s*(?:(?:please|bitte)\s+)?(?:wijzig|verander|change|update|modify|"
            r"ändere|aendere|aktualisiere)\s+(?:niets|nothing|nichts)\b",
            str(message or ""), re.IGNORECASE,
        ))
        setup_mentioned = bool(re.search(r"\bsetups?\b", str(message or ""), re.I))
        strategy_mentioned = bool(re.search(
            r"\b(?:strategies|strategy|strategieën|strategie|strategien)\b",
            str(message or ""), re.I,
        ))
        bot_mentioned = bool(re.search(r"\bbots?\b", str(message or ""), re.I))
        if imperative_update and setup_mentioned and not (strategy_mentioned or bot_mentioned):
            return "update_setup"
        if imperative_update and strategy_mentioned and not (setup_mentioned or bot_mentioned):
            return "update_strategy"
        role_match = re.search(
            r"\b(?:wijzig(?!ing)|verander|update|change|aktualisiere|ändere|verwijder|delete|remove|"
            r"lösche|deactiveer|deactivate|deaktiviere)\w*\s+"
            r"(?:mijn|my|deze|dit|this|the|meine[nr]?|den|die|das|de)?\s*"
            r"(setup|strategie|strategy|bot)\b",
            str(message or ""),
            re.IGNORECASE,
        )
        if role_match:
            entity = {"strategie": "strategy"}.get(
                role_match.group(1).casefold(), role_match.group(1).casefold()
            )
            operation = {
                ("update", "setup"): "update_setup",
                ("delete", "setup"): "delete_setup",
                ("remove", "setup"): "delete_setup",
                ("update", "strategy"): "update_strategy",
                ("delete", "strategy"): "delete_strategy",
                ("remove", "strategy"): "delete_strategy",
                ("update", "bot"): "update_bot",
                ("delete", "bot"): "delete_bot",
                ("remove", "bot"): "delete_bot",
                ("deactivate", "bot"): "deactivate_bot",
            }.get((polarity, entity))
            if operation:
                return operation
        if len(entities) == 1:
            entity = next(iter(entities))
            operation = {
                ("update", "setup"): "update_setup",
                ("delete", "setup"): "delete_setup",
                ("remove", "setup"): "delete_setup",
                ("update", "strategy"): "update_strategy",
                ("delete", "strategy"): "delete_strategy",
                ("remove", "strategy"): "delete_strategy",
                ("update", "bot"): "update_bot",
                ("delete", "bot"): "delete_bot",
                ("remove", "bot"): "delete_bot",
                ("deactivate", "bot"): "deactivate_bot",
            }.get((polarity, entity))
            if operation:
                return operation
        if polarity != "update" or entities:
            return None
        contexts = (workspace_hints or {}, client_context or {})
        has_setup = any(context.get("setup_id") is not None for context in contexts)
        if has_setup and re.search(
            r"\b(?:timeframe|time\s*frame|tijdframe|zeitrahmen)\b",
            facts.normalized_text.casefold(),
        ):
            return "update_setup"
        return None

    @staticmethod
    def _is_explicit_setup_collection_read(message: str) -> bool:
        """Recognize an explicit plural setup overview, with or without asset.

        This does not resolve targets or infer an action from ambiguous prose;
        it binds an unambiguous collection request to the existing registry
        read contract. Owner and optional asset filtering remain resolver-owned.
        """
        normalized = " ".join(str(message or "").casefold().split())
        return bool(re.search(
            r"\b(?:welke|toon|noem|overzicht|which|show|list|what|welche|zeige|liste)\b"
            r".*\b(?:setups|plannen|set-ups)\b",
            normalized,
        ))

    @staticmethod
    def _is_explicit_saved_setup_read(message: str, facts: FinnV2PreprocessedRequest) -> bool:
        """A direct saved-setup read stays a read even when its name says Plan.

        Product names and the requested timeframe can look like create inputs
        to the field extractor. Neither changes the user's read-only verb.
        Resolution of the named setup still belongs to the owner-scoped tool.
        """
        if facts.action_polarity != "read" or facts.discourse_act != "information_request":
            return False
        normalized = " ".join(str(message or "").casefold().split())
        return bool(re.search(
            r"^(?:lees|read|lies)\b.{0,100}\b"
            r"(?:opgeslagen|saved|gespeicherte[nr]?)\s+setup\b",
            normalized,
        )) and not bool(re.search(
            r"\b(?:maak|creëer|create|erstelle|wijzig|verander|update|change|"
            r"verwijder|delete|lösche)\b", normalized,
        ))

    @staticmethod
    def _is_score_explanation(message: str, facts: FinnV2PreprocessedRequest) -> bool:
        """Map an explicit score explanation to its sole registry contract."""
        text = str(message or "").casefold()
        score_subject = "scores" in facts.explicit_entities or bool(
            re.search(r"\b(?:total(?:e)?score|totaalscore|score|scores|punktzahl|bewertung)\b", text)
        )
        return score_subject and bool(
            re.search(r"\b(?:explain|erklaere|erkläre)\b|\bleg(?:\s+\w+){0,8}\s+uit\b", text)
        )

    def _deterministic_graph_read_operation(
        self,
        facts: FinnV2PreprocessedRequest,
    ) -> Optional[str]:
        """Resolve unambiguous provider-free graph reads through the registry."""
        explicit_summary_request = bool(
            re.search(
                r"\b(?:toon|laat\s+zien|show|summari[sz]e|display|zeige|zusammenfassen|fasse)\b|"
                r"\bvat(?:\s+\S+){0,16}\s+samen\b",
                facts.normalized_text.casefold(),
            )
        )
        if (
            (facts.action_polarity != "read" and not explicit_summary_request)
            or (
                facts.discourse_act not in {"information_request", "contextual_follow_up"}
                and not explicit_summary_request
            )
            or (facts.explicit_plan_subject and not explicit_summary_request)
            or facts.ambiguous_reference
        ):
            return None
        entities = set(facts.explicit_entities)
        if facts.explicit_plan_subject and explicit_summary_request:
            return "read_active_plan"
        if re.search(
            r"\b(?:activeer|activeren|activate|enable|einschalten|deactiveer|deactiveren|"
            r"deactivate|disable|ausschalten|maak|aanmaken|create|erstellen|wijzig|aanpassen|"
            r"update|change|modify|aktualisieren|verwijder|delete|remove|löschen)\b|"
            r"\b(?:orders?\s+(?:gaat\s+|gaan\s+)?(?:versturen|uitvoeren)|(?:send|place)\s+orders?)\b",
            facts.normalized_text.casefold(),
        ):
            return None
        if "review" in entities and entities <= {"review", "asset", "bot", "portfolio"}:
            return "read_review_history"
        if "bot_status" in entities and facts.discourse_act == "information_request":
            return "read_bot_status"
        if "portfolio" in entities:
            return None
        if "setup" in entities and entities <= {"setup", "asset"}:
            setup_inputs = self.operation_state.explicit_inputs(
                contract=self.registry.require_supported("create_setup"),
                message=facts.original_text,
                explicit_asset=facts.referenced_asset,
            )
            if set(setup_inputs).intersection({"name", "setup_type", "timeframe"}):
                return None
            return "read_active_setup"
        if (
            "bot" in entities
            and entities <= {"bot", "asset"}
            and (
                facts.discourse_act == "information_request"
                or "contextual_entity" in facts.conversation_reference_markers
            )
        ):
            return "read_linked_bot"
        if (
            "strategy" in entities
            and entities <= {"asset", "setup", "strategy", "plan"}
            and (facts.linked_graph_relationship or explicit_summary_request)
        ):
            return "read_linked_strategy"
        if (
            "bot" in entities
            and entities <= {"asset", "setup", "strategy", "bot", "plan"}
            and (facts.linked_graph_relationship or explicit_summary_request)
        ):
            return "read_linked_bot"
        return None

    @staticmethod
    def _direct_create_object(text: str) -> str | None:
        object_pattern = (
            r"(?:(?:nieuwe?|tweede|andere|new|neu(?:e|en|er|es)?|"
            r"[a-z0-9]+/[a-z0-9]+|smart|dca|swing|trade|paper|"
            r"handmatig(?:e)?|wekelijkse?|vaste?)\s+){0,6}"
            r"(?:(?:[\w]+-)?(?P<setup>setup)|(?P<strategy>strategie|strategy)|"
            r"(?P<bot>bot(?:configuratie)?))\b"
        )
        verb = r"^\s*(?:maak|create|erstelle)\s+"
        article = r"(?:een|a|an|ein(?:e|en|er|es)?)\s+"
        match = re.match(verb + article + object_pattern, text)
        if match is None:
            match = re.match(
                # Stop at the first article after "voor/bij". Otherwise the
                # regex can skip "een setup" and treat an excluded later
                # "een bot" as the object of "Maak".
                verb + r"(?:voor|bij)\s+"
                r"(?:(?!\b(?:een|a|an|ein(?:e|en|er|es)?)\b)[^.!?;]){0,80}"
                + article + object_pattern,
                text,
            )
        if match is None:
            # An explicitly existing parent may itself start with an article:
            # "Maak voor een bestaande strategie een bot" creates the bot,
            # while the parent is only context. Stop at the next article and
            # never cross a negation such as "zonder een bot".
            match = re.match(
                verb + r"(?:voor|bij)\s+" + article
                + r"(?:bestaande|opgeslagen|existing|saved)\s+"
                + r"(?:[\w]+-)?(?:strategie|strategy|setup)\b"
                + r"(?:(?!\b(?:een|a|an|ein(?:e|en|er|es)?|"
                r"zonder|geen|niet|without|ohne)\b)[^.!?;]){0,80}"
                + article + object_pattern,
                text,
            )
        if match is None:
            return None
        return ("create_setup" if match.group("setup") else
                "create_strategy" if match.group("strategy") else "create_bot")

    @staticmethod
    def _explicit_denied_creation_request(message: str) -> bool:
        text = str(message or "").casefold()
        if re.match(r"^\s*(?:please\s+)?(?:do\s+not|don['’]t)\s+create\b", text):
            return True
        # Names inside quotes are data: a semicolon, period or word such as
        # "Update" inside a name must not terminate the user's first action.
        scan_text = re.sub(
            r"‘(?:[^’]|(?<=\w)’(?=\w))*’|“[^”]*”|„[^“]*“"
            r"|(?<!\w)'(?:[^']|(?<=\w)'(?=\w))*'(?!\w)|\"[^\"]*\"",
            lambda match: " " * len(match.group()), text,
        )
        parts = re.split(
            r";|\.(?=\s)|,\s*(?:maar\s+)?(?=maak\b)|\b(?:maar|en)\s+(?=maak\b)",
            scan_text, maxsplit=1,
        )
        first_object = FinnV2OperationClassificationService._direct_create_object(parts[0])
        if first_object and len(parts) == 2:
            if re.search(
                r"\bmaak\s+(?:hem|haar|die|dat|het)\s+"
                r"(?:(?:toch|voorlopig|nu|nog|eerst|liever)\s+){0,3}"
                r"niet\s+aan\b",
                parts[1],
            ):
                return True
            target = {
                "create_setup": r"(?:[\w]+-)?setup",
                "create_strategy": r"(?:strategie|strategy)",
                "create_bot": r"bot(?:configuratie)?",
            }[first_object]
            if re.search(
                rf"\b(?:maak|create|erstelle)\s+"
                rf"(?:die|de|het|dit|diezelfde|dezelfde|that|the)\s+"
                rf"{target}\b(?:(?![;.!?]|\b(?:maak|create|erstelle|wijzig|"
                rf"verander|update)\b|(?:\b(?:en|maar)\s+|,\s*)pas\s+"
                rf"(?:de|het|mijn|een|geen)\s+"
                rf"(?:(?:bestaande|opgeslagen|oude|andere)\s+){{0,2}}"
                rf"(?:bot|strategie|strategy|setup)\b).){{0,120}}?"
                rf"\b(?:niet\s+aan|not\s+create|nicht)\b"
                rf"|\bmaak\s+(?:toch\s+)?geen\s+{target}\b",
                parts[1],
            ):
                return True
        first_verb = re.match(r"^\s*(?:maak|create|erstelle)\b", scan_text)
        if first_verb is None:
            return False
        remainder = scan_text[first_verb.end():]
        boundary = re.search(
            r"\b(?:maak|create|erstelle|wijzig|verander|update|pas)\s+"
            r"(?:de|het|mijn|een|geen)\b|[!?;]|\.(?=\s|$)",
            remainder,
        )
        first_clause = remainder[:boundary.start()] if boundary else remainder
        target = re.search(
            r"\b(?:bot(?:configuratie)?|(?:[\w]+-)?setup|strategie|strategy)\b",
            first_clause,
        )
        if target is None:
            return False
        before = first_clause[:target.start()]
        after = first_clause[target.end():]
        return bool(
            re.search(r"\b(?:geen|niet|no|not|kein(?:e|en|er|es)?)\b", before)
            or re.search(r"\b(?:niet\s+aan|not\s+create|nicht(?:\s+anlegen)?)\b", after)
        )

    @staticmethod
    def _explicit_guided_create_operation(
        *, message: str, facts: FinnV2PreprocessedRequest
    ) -> Optional[str]:
        text = str(message or "").casefold()
        if FinnV2OperationClassificationService._explicit_denied_creation_request(message):
            return None
        def target_negated(target: str) -> bool:
            return bool(re.search(
                rf"\b(?:geen|niet|zonder|no|not|without|ohne|kein(?:e|en|er|es)?)\s+"
                rf"(?:(?:een|de|het|die|dit|mijn|nieuwe?|bestaande|opgeslagen|oude|andere|new|neu(?:e|en|er|es)?|paper|smart|dca)[\s-]+){{0,3}}"
                rf"(?:[a-z0-9]+/[a-z0-9]+\s+)?\b(?:{target})\b"
                rf"|\b(?:{target})\b\s+"
                rf"\b(?:niet\s+aan|not\s+create|nicht\s+anlegen)\b",
                text,
            ))
        create_verb = bool(
            re.search(
                r"\b(?:maak|maken|aanmaken|make|cre(?:ate|eer)|erstelle|erstellen|lege\s+an)\b",
                text,
            )
        )
        if not create_verb:
            return None
        # A complete setup -> strategy -> score request names the strategy as
        # a later result. The setup is the first object to create, even when
        # "mijn BTC-setup" lacks the article used by the new_setup heuristic.
        from backend.services.finn_v2_task_chain_service import requested_task
        task = requested_task(message)
        if (task and task.get("requested_results") == ["setup", "strategy", "score"]
                and not re.search(r"\b(?:bestaande|opgeslagen|existing|saved)\b", text)):
            return "create_setup"
        if "bot" in facts.explicit_entities and facts.action_polarity == "activate":
            return None
        if re.search(
            r"\b(?:handmatig(?:e)?|manual|manuell(?:e|er|es)?)\b"
            r"[^.!?\n]{0,90}\b(?:trade(?:voorstel|plan)?|trading[ -]?plan|orderplan)\b",
            text,
        ) and not re.search(r"\b(?:plaats|voer\s+uit|execute|place)\b", text):
            return "create_manual_trade_plan"
        # A new trader's request for a trading plan starts the same typed
        # setup draft as an explicit setup request. The contract then asks for
        # missing slots and retains them across subsequent turns.
        if re.search(r"\b(?:trading|trade|handels|beleggings)[-\s]*plan\b", text):
            return "create_setup"
        if re.search(
            r"^\s*(?:maak|create|erstelle)\b[^.!?\n]{0,100}\b"
            r"(?:voorstelkaart|conceptkaart|proposal\s+card)\b[^.!?\n]{0,120}\b"
            r"(?:nieuw(?:e)?|new|neu(?:e|en|er|es)?)\b[^.!?\n]{0,75}\b"
            r"(?:[\w]+-)?setup\b",
            text,
        ):
            return "create_setup"
        # The pair between "nieuwe" and "Smart DCA-setup" is part of the
        # requested setup, not a strategy reference. Decide the direct object
        # before a later negative instruction such as "maak geen bot".
        if not target_negated(r"(?:[\w]+-)?setup") and re.match(
            r"^\s*(?:maak|create|erstelle)\s+"
            r"(?:een|a|an|ein(?:e|en|er|es)?)\s+"
            r"(?:nieuwe?|new|neu(?:e|en|er|es)?)\s+"
            r"(?:[a-z0-9]+/[a-z0-9]+\s+)?smart\s+dca[-\s]*setup\b",
            text,
        ):
            return "create_setup"
        # A newly requested setup is the parent of the strategy in one plan
        # draft. Route the whole request through create_setup, which owns both
        # objects; create_strategy only attaches to an already saved setup.
        new_setup = re.search(
            r"\b(?:een|a|an|ein(?:e|en|er|es)?)\s+"
            r"(?:(?!(?:strategie|strategy|bestaande|opgeslagen|existing|saved)\b)[\w-]+\s+){0,5}"
            r"(?:[\w]+-)?setup\b",
            text,
        )
        if not new_setup:
            new_setup = re.search(
                r"\b(?:een|a|an|ein(?:e|en|er|es)?)\s+"
                r"(?:nieuwe?|new|neu(?:e|en|er|es)?)[,\s]+"
                r"(?:nog\s+niet\s+opgeslagen\s+|not\s+yet\s+saved\s+)?"
                r"(?:[\w-]+\s+){0,4}(?:[\w]+-)?setup\b",
                text,
            )
        strategy_after_setup = bool(
            new_setup and re.search(r"\b(?:strategie|strategy)\b", text[new_setup.end():])
        )
        explicitly_new_setup = bool(
            new_setup and re.search(
                r"\b(?:nieuw(?:e)?|new|neu(?:e|en|er|es)?)\b", new_setup.group(0)
            )
        )
        strategy_before_new_setup = bool(
            explicitly_new_setup and re.search(r"\b(?:strategie|strategy)\b", text[:new_setup.start()])
        )
        if strategy_after_setup or strategy_before_new_setup:
            return "create_setup"
        # In "maak een bot voor een strategie" the strategy is the existing
        # parent, not the object being created. Match the direct object before
        # the broader parent-before-strategy heuristic below.
        if not target_negated(r"bot(?:configuratie)?") and re.search(
            r"^\s*(?:maak|create|erstelle)\s+(?:(?:een|a|an|ein(?:e|en|er|es)?)\s+)?"
            r"(?:(?:nieuwe?|new|neu(?:e|en|er|es)?|handmatig(?:e)?|manual|paper)[-\s]+){0,3}"
            r"bot(?:configuratie)?\b",
            text,
        ):
            return "create_bot"
        # A user can state the object before the create verb: "Ik wil een
        # nieuwe BTC-setup maken. Help me stap voor stap." That is still a
        # request to start guided collection, even when no slots are known.
        if (
            explicitly_new_setup
            and re.search(r"^\s*(?:ik\s+wil|i\s+want|ich\s+m[oö]chte)\b", text)
            and re.search(r"\b(?:maak|maken|make|create|cre[eë]ren|erstellen)\b", text[new_setup.end():])
            and not re.search(r"\b(?:niet|not|kein(?:e|en|er|es)?)\b", text[:new_setup.end()])
            and not re.search(r"\b(?:weten|know|wissen)\s+(?:hoe|how|wie)\b", text[:new_setup.start()])
        ):
            return "create_setup"
        # The setup can be a named parent rather than the requested object.
        # Allow that parent phrase before an indefinite strategy target,
        # without promoting a bare mention of an existing strategy to CREATE.
        if not target_negated(r"(?:strategie|strategy)") and re.search(
            r"\b(?:maak|aanmaken|cre(?:ate|eer)|erstelle|erstellen|lege\s+an)\b"
            r"[^.!?]{0,160}\b(?:een|a|an|ein(?:e|en|er|es)?)\s+"
            r"(?:(?:tweede|nieuwe|andere|second|new|another|zweite|neue)\s+)?"
            r"(?:paper[-\s]+)?(?:strategie|strategy)\b",
            text,
        ):
            return "create_strategy"
        # The direct object of "maak een ..." outranks references in later
        # restrictions, such as "laat mijn bot ongemoeid" in the same clause.
        direct_object = FinnV2OperationClassificationService._direct_create_object(text)
        if direct_object:
            return direct_object
        create_target_patterns = (
            ("create_bot", r"(?:bot(?:configuratie)?|automation)", r"\b(?:maak|aanmaken|cre(?:ate|eer)|erstelle|erstellen|lege\s+an)\b.{0,48}\b(?:bot(?:configuratie)?|automation)\b"),
            ("create_strategy", r"(?:strategie|strategy)", r"\b(?:maak|aanmaken|cre(?:ate|eer)|erstelle|erstellen|lege\s+an)\b.{0,48}\b(?:strategie|strategy)\b"),
            ("create_setup", r"(?:[\w]+-)?setup", r"\b(?:maak|aanmaken|cre(?:ate|eer)|erstelle|erstellen|lege\s+an)\b.{0,48}\b(?:[\w]+-)?setup\b"),
        )
        # Generic proximity matching must stay in the first requested clause.
        # A later "niet de bestaande bot" or "laat mijn bot ongemoeid" only
        # names an excluded object; it is never the object of the first maak.
        first_request_clause = re.split(r"[,;.!?\n]", text, maxsplit=1)[0]
        for operation_id, target, pattern in create_target_patterns:
            if not target_negated(target) and re.search(pattern, first_request_clause):
                return operation_id
        if re.search(
            r"\b(?:maak|create|erstelle)\s+(?:eerst\s+)?(?:alleen\s+)?"
            r"(?:een\s+|a\s+|ein\s+)?(?:concept|voorstel|draft|proposal|entwurf)\b",
            text,
        ):
            # Entry, stop and target are strategy fields. A request to make
            # only their draft is still a create_strategy collection turn,
            # even when the owner has not yet named the strategy or setup.
            fields = FinnV2OperationStateService._strategy_trade_inputs(message)
            if {"entry", "stop_loss", "targets"}.issubset(fields):
                return "create_strategy"
        return None

    @staticmethod
    def _is_workspace_setup_field_read(
        *,
        message: str,
        facts: FinnV2PreprocessedRequest,
        workspace_hints: Optional[Mapping[str, object]],
        client_context: Optional[Mapping[str, object]],
    ) -> bool:
        """Use the setup read contract for unconfigured strategy fields."""
        if facts.discourse_act != "information_request":
            return False
        # A setup surface is only context. An explicitly named bot or strategy
        # remains the grammatical subject, even when its product name contains
        # words such as "Target" or "Risk" that resemble setup fields.
        if set(facts.explicit_entities).intersection({"bot", "strategy"}):
            return False
        contexts = (workspace_hints or {}, client_context or {})
        setup_id = next((context.get("setup_id") for context in contexts if context.get("setup_id") is not None), None)
        strategy_id = next((context.get("strategy_id") for context in contexts if context.get("strategy_id") is not None), None)
        try:
            has_setup = int(setup_id) > 0
        except (TypeError, ValueError):
            has_setup = False
        try:
            has_strategy = int(strategy_id) > 0
        except (TypeError, ValueError):
            has_strategy = False
        if not has_setup or has_strategy:
            return False
        text = str(message or "").casefold()
        return bool(re.search(r"\b(entry|instap|einstieg|stop(?:-loss| loss)?|targets?|ziele?|doelen?|risico|risk)\b", text))

    def _guided_candidates(
        self,
        *,
        facts: FinnV2PreprocessedRequest,
        context: Mapping[str, object],
        candidates: tuple[OperationContract, ...],
    ) -> tuple[OperationContract, ...]:
        """Constrain a typed slot answer without selecting an operation locally."""
        active = context.get("active_guided_operation") or (
            context.get("operation_state") if not context.get("conversation_state_version") else None
        )
        if not isinstance(active, Mapping):
            return candidates
        operation_id = str(active.get("operation_id") or "")
        try:
            contract = self.registry.require_supported(operation_id)
        except ValueError:
            return candidates
        if not contract.required_inputs or not active.get("missing_required_inputs"):
            return candidates
        continues_slot_collection = self._is_guided_continuation(facts)
        if not continues_slot_collection:
            return candidates
        safe = tuple(
            item for item in candidates
            if item.operation_id in {contract.operation_id, "clarify_request", "unavailable"}
        )
        return safe or candidates

    def _lineage_candidates(
        self,
        *,
        facts: FinnV2PreprocessedRequest,
        context: Mapping[str, object],
        candidates: tuple[OperationContract, ...],
    ) -> tuple[OperationContract, ...]:
        """Keep a typed released-response follow-up within its safe contract family."""
        released = context.get("last_released_context") or context.get("last_verified_context")
        if (
            facts.discourse_act != "reformulation"
            or not isinstance(released, Mapping)
            or not released.get("run_id")
        ):
            return candidates
        # A typed reformulation marker with a persisted released response has
        # an unambiguous antecedent. Clarification would discard that safe
        # lineage instead of applying the registry's reformulation contract.
        allowed = {"reformulate_previous_response", "unavailable"}
        constrained = tuple(item for item in candidates if item.operation_id in allowed)
        return constrained or candidates

    def _guided_continuation_contract(
        self, *, facts: FinnV2PreprocessedRequest, context: Mapping[str, object],
    ) -> OperationContract | None:
        active = context.get("active_guided_operation") or (
            context.get("operation_state") if not context.get("conversation_state_version") else None
        )
        if not isinstance(active, Mapping) or not active.get("missing_required_inputs"):
            return None
        try:
            contract = self.registry.require_supported(str(active.get("operation_id") or ""))
        except ValueError:
            return None
        # A persisted guided flow already identifies the operation and its
        # missing slot. A reply belongs to that contract when it is either a
        # short clarification answer or supplies one of the contract's still
        # missing typed fields. This keeps natural multi-field replies (for
        # example a name plus timeframe) in the flow without turning generic
        # information requests into a local operation router.
        supplied = self.operation_state.explicit_inputs(
            contract=contract,
            message=facts.original_text,
            explicit_asset=facts.referenced_asset,
            continuation=True,
            requested_slot=str(active.get("next_missing_input") or "") or None,
        )
        fills_pending_slot = bool(
            set(supplied).intersection(set(active.get("missing_required_inputs") or ()))
        )
        active_inputs = active.get("collected_inputs") or {}
        if (contract.operation_id == "create_setup"
                and isinstance(active_inputs, Mapping)
                and active_inputs.get("setup_type") == "dca"
                and active_inputs.get("dca_amount_mode") == "score_bands"
                and set(active.get("missing_required_inputs") or ()).intersection({
                    "low_threshold", "high_threshold", "low_score_percent",
                    "mid_score_percent", "high_score_percent", "benchmark_zone_percents",
                })
                and self.operation_state.requests_smart_dca_ladder_suggestion(facts.original_text)):
            # A request for proposed values answers the open Smart DCA draft;
            # it does not target one of the user's saved setups.
            return contract
        # A name or numeric amount can be a complete slot answer without
        # being recognisable as an entity before owner-scoped resolution. Keep
        # it inside the persisted flow rather than reclassifying it as a read
        # or off-topic request. Explicit new requests and lineage questions
        # remain free to select their own registry contract.
        short_slot_answer = (
            len(facts.original_text.strip()) <= 80
            and facts.domain_hint != "off_topic"
            and facts.discourse_act not in {
                "capability", "evaluation", "evidence_follow_up", "reformulation",
            }
        )
        if (
            facts.discourse_act != "clarification_answer"
            and not fills_pending_slot
            and (not short_slot_answer or self._starts_new_action_command(facts.original_text))
        ):
            return None
        return contract

    @staticmethod
    def _starts_new_action_command(message: str) -> bool:
        """Keep a named slot value from becoming a new action by accident."""
        first = str(message or "").strip().casefold().split(maxsplit=1)
        if not first:
            return False
        return first[0].strip(".,:;!?") in {
            "activeer", "activate", "aktiviere", "wijzig", "update", "aktualisiere",
            "verwijder", "delete", "loesch", "deactiveer", "deactivate", "deaktiviere",
            "maak", "create", "erstelle", "toon", "show", "zeige", "beoordeel",
            "evaluate", "bewerte", "voeg", "add", "fuege", "haal", "remove",
        }

    @staticmethod
    def _is_guided_continuation(facts: FinnV2PreprocessedRequest) -> bool:
        return facts.discourse_act == "clarification_answer" or (
            facts.action_polarity == "read"
            and facts.discourse_act not in {
                "capability", "evaluation", "operation_request",
                "evidence_follow_up", "reformulation",
            }
            and facts.domain_hint != "off_topic"
            and set(facts.explicit_entities).issubset({"asset", "setup", "watchlist"})
        )

    @staticmethod
    def _safe_conversation_state(context: Mapping[str, object]) -> Mapping[str, object]:
        state = {
            key: context[key]
            for key in (
                "last_verified_context", "last_degraded_context", "active_guided_operation",
                "operation_state", "last_safe_terminal_context", "last_turn_diagnostics",
                "last_released_context",
                "feed_event",
            )
            if key in context
        }
        # Older persisted records contain only a verified conclusion. Present
        # it as read-only lineage to the selector without reviving legacy
        # intent routing or allowing it to overwrite canonical V2 state.
        if (
            "last_verified_context" not in state
            and not context.get("conversation_state_version")
            and context.get("last_verified_conclusion")
        ):
            state["last_verified_context"] = {
                "conclusion": context.get("last_verified_conclusion"),
                "evidence_refs": context.get("last_evidence_refs") or (),
            }
        return state

    def _result(
        self,
        operation_id: str,
        facts: FinnV2PreprocessedRequest,
        confidence: str,
        source: str,
        candidates: tuple[OperationContract, ...],
        unsupported_capability: Optional[str] = None,
        selection=None,
        conversation_context: Optional[Mapping[str, object]] = None,
    ) -> SemanticOperationClassification:
        contract = self.registry.get(operation_id)
        selected_entities = dict(getattr(selection, "entities", {}) or {})
        context = conversation_context or {}
        active_guided = context.get("active_guided_operation") or (
            context.get("operation_state") if not context.get("conversation_state_version") else None
        )
        guided_requested_slot = (
            str(active_guided.get("next_missing_input") or "")
            if isinstance(active_guided, Mapping)
            and active_guided.get("operation_id") == operation_id
            else ""
        )
        binds_non_asset_slot = bool(
            source == "guided_state"
            and guided_requested_slot
            and guided_requested_slot not in {"asset", "symbol"}
        )
        target_resolution = FinnV2TargetAssetResolver().resolve(
            explicit_target_asset=None if binds_non_asset_slot else facts.referenced_asset,
            selector_target_asset=None if binds_non_asset_slot else getattr(selection, "target_asset", None),
            verified_context=conversation_context,
            allow_workspace_fallback=False,
        )
        # The target resolver applies the product-wide precedence contract to
        # this early semantic projection as well as to runtime request plans.
        # No downstream consumer may receive a selector asset that conflicts
        # with the current user's explicit catalog-backed target.
        if target_resolution.target_asset:
            selected_entities["asset"] = target_resolution.target_asset
        if operation_id in {"explain_financial_concept", "read_indicator_configuration"} and facts.financial_concept:
            # An indicator explicitly named by the owner is a typed read
            # target even when the selector omits it from its entity frame.
            selected_entities["concept"] = facts.financial_concept
        supplied_inputs, derived_inputs, selected_missing_inputs = self._resolved_inputs(
            contract=contract,
            facts=facts,
            selected_entities=selected_entities,
            selector_missing=tuple(getattr(selection, "missing_inputs", ()) or ()),
            conversation_context=conversation_context,
        )
        # The typed input collector is authoritative for every registry slot.
        # Preserve its values in the semantic projection only where the
        # structured selector omitted a corresponding safe entity field.
        for field in contract.input_fields:
            if not selected_entities.get(field) and supplied_inputs.get(field):
                selected_entities[field] = str(supplied_inputs[field])
        if not selected_entities.get("asset") and supplied_inputs.get("symbol"):
            selected_entities["asset"] = str(supplied_inputs["symbol"])
        selected_reference = getattr(selection, "conversation_reference", None)
        if not selected_reference and "contextual_entity" in facts.conversation_reference_markers:
            verified = dict((conversation_context or {}).get("last_verified_context") or {})
            resolved = dict(verified.get("resolved_entities") or {})
            if any(
                field in supplied_inputs and str(supplied_inputs[field]) == str(resolved.get(field))
                for field in contract.contextual_reference_inputs
            ):
                selected_reference = "previous_verified_response"
        action_result = dict((conversation_context or {}).get("previous_action_result") or {})
        if (
            not selected_reference
            and action_result.get("result_status") == "succeeded"
            and any(
                field in supplied_inputs
                for field in contract.contextual_reference_inputs
            )
        ):
            selected_reference = "previous_action_result"
        return SemanticOperationClassification(
            operation_id=operation_id,
            action=self._contract_action(contract, facts.action_polarity),
            domain=contract.domain,
            discourse=facts.discourse_act,
            confidence=confidence,
            selector_source=source,
            candidate_operation_ids=tuple(item.operation_id for item in candidates),
            supported=contract.supported,
            reason_code=unsupported_capability or ("off_topic" if operation_id == "off_topic" else None),
            unsupported_capability=unsupported_capability,
            selected_entities=selected_entities,
            selected_target_asset=target_resolution.target_asset,
            selected_conversation_reference=selected_reference,
            required_inputs=contract.required_inputs_for(supplied_inputs),
            supplied_inputs=supplied_inputs,
            derived_inputs=derived_inputs,
            selected_missing_inputs=selected_missing_inputs,
            clarification_required=(
                operation_id == "clarify_request"
                or (
                    facts.guidance_requested
                    and bool(selected_missing_inputs)
                    and contract.mode in {"CREATE_PROPOSAL", "ACTION_PROPOSAL"}
                )
            ),
            semantic_frame=dict(getattr(selection, "semantic_frame", {}) or {}),
        )

    @staticmethod
    def _resolved_inputs(
        *,
        contract: OperationContract,
        facts: FinnV2PreprocessedRequest,
        selected_entities: Mapping[str, str],
        selector_missing: tuple[str, ...],
        conversation_context: Optional[Mapping[str, object]],
    ) -> tuple[Mapping[str, object], Mapping[str, object], tuple[str, ...]]:
        if contract.operation_id == "clarify_request":
            return {}, {}, ("requested_change",)
        if not contract.required_inputs:
            return {}, {}, ()
        active = (conversation_context or {}).get("active_guided_operation")
        active_matches = bool(
            isinstance(active, Mapping) and active.get("operation_id") == contract.operation_id
        )
        requested_slot = str(active.get("next_missing_input") or "") if active_matches else ""
        supplied = FinnV2OperationStateService().explicit_inputs(
            contract=contract,
            # Input collection must retain display values such as a setup
            # name. ``normalized_text`` is for semantic comparison only.
            message=facts.original_text,
            explicit_asset=(
                None
                if active_matches and requested_slot not in {"asset", "symbol"}
                else facts.referenced_asset
            ),
            continuation=bool(active_matches and active.get("missing_required_inputs")),
            requested_slot=requested_slot or None,
        )
        if active_matches:
            retained = {
                field: value
                for field, value in dict(active.get("collected_inputs") or {}).items()
                if field in contract.input_fields
                and not FinnV2OperationStateService._is_missing(value)
            }
            supplied = {**retained, **supplied}
        if facts.financial_concept and "concept" in contract.required_inputs:
            supplied.setdefault("concept", facts.financial_concept)
        # Identifiers are not free-text write payloads: when the structured
        # selector identifies one, the later canonical resolver still checks
        # ownership before it can reach proposal construction or execution.
        for field in ("setup_id", "strategy_id", "bot_id"):
            if field in contract.required_inputs and selected_entities.get(field):
                try:
                    supplied.setdefault(field, int(str(selected_entities[field])))
                except (TypeError, ValueError):
                    pass
        # A contextual action can use only an identifier already persisted in
        # verified lineage and only when the structured selector returned the
        # same typed identifier. Model text alone never supplies a write slot.
        verified = dict((conversation_context or {}).get("last_verified_context") or {})
        resolved = dict(verified.get("resolved_entities") or {})
        for field in contract.contextual_reference_inputs:
            value = resolved.get(field)
            if value is not None and str(selected_entities.get(field) or "") == str(value):
                supplied.setdefault(field, value)
            elif value is not None and "contextual_entity" in facts.conversation_reference_markers:
                # The user explicitly points to the immediately verified
                # object. Its persisted typed ID is safer than asking the
                # provider to reproduce an internal database identifier.
                supplied.setdefault(field, value)
                selected_entities.setdefault(field, str(value))
        # A confirmed action result is authoritative lineage. The runtime
        # already hydrates these typed values before proposal construction;
        # retain the same safe projection at the selector boundary rather
        # than requiring the provider to echo an internal database ID.
        action_result = dict((conversation_context or {}).get("previous_action_result") or {})
        if str(action_result.get("result_status") or "") == "succeeded":
            action_entity_type = str(action_result.get("entity_type") or "")
            action_entity_id = action_result.get("entity_id")
            parent_entity_type = str(action_result.get("parent_entity_type") or "")
            parent_entity_id = action_result.get("parent_entity_id")
            lineage_values = {
                f"{action_entity_type}_id": action_entity_id,
                f"{parent_entity_type}_id": parent_entity_id,
            }
            for field in contract.contextual_reference_inputs:
                value = lineage_values.get(field)
                if value is not None:
                    supplied.setdefault(field, value)
                    if not selected_entities.get(field):
                        selected_entities[field] = str(value)
        # A structured selector may propose a useful display name, but that
        # does not prove the user supplied a required setup slot. Explicit
        # input extraction remains the only authority for user-provided
        # fields; the canonical request asset is handled above.
        unresolved = [
            field for field in contract.required_inputs_for(supplied)
            if FinnV2OperationStateService._is_missing(supplied.get(field))
        ]
        # The contract and proven inputs are authoritative. Selector telemetry
        # may narrow ambiguity but cannot mark an explicitly supplied slot as
        # missing or invent a slot outside the selected contract.
        missing = tuple(field for field in unresolved if field in selector_missing or field not in supplied)
        derived = {"target_asset": selected_entities["asset"]} if selected_entities.get("asset") else {}
        return supplied, derived, missing

    @staticmethod
    def _contract_action(contract: OperationContract, raw_action: str) -> str:
        """Project through the immutable registry, never through local verbs."""
        del raw_action
        return contract.action_polarity.value


class FinnV2OperationClassificationValidator:
    """Validate a selected contract against deterministic request facts.

    This is the final selection boundary.  It deliberately validates only
    contract metadata and user-provided facts: it must not infer a different
    operation, mode, scope, tool or policy after selection.
    """

    def __init__(self, registry: Optional[FinnV2OperationRegistry] = None):
        self.registry = registry or FinnV2OperationRegistry()

    def validate(
        self,
        classification: SemanticOperationClassification,
        *,
        facts: Optional[FinnV2PreprocessedRequest] = None,
        conversation_context: Optional[Mapping[str, object]] = None,
    ) -> bool:
        return self.validation_error(
            classification,
            facts=facts,
            conversation_context=conversation_context,
        ) is None

    def validation_error(
        self,
        classification: SemanticOperationClassification,
        *,
        facts: Optional[FinnV2PreprocessedRequest] = None,
        conversation_context: Optional[Mapping[str, object]] = None,
    ) -> Optional[str]:
        try:
            contract = self.registry.require_supported(classification.operation_id)
        except ValueError:
            return "operation_not_supported"
        if classification.selector_source not in {
            "structured",
            "provider_unavailable",
            "guided_state",
            "registry_constraint",
            "registry_capability_constraint",
            "registry_evaluation_constraint",
            "registry_read_constraint",
            "feed_target_read_constraint",
            "registry_mutation_constraint",
            "workspace_setup_contract",
        }:
            return "selector_source_invalid"
        if classification.action != contract.action_polarity.value:
            return "operation_canonical_action_mismatch"
        if facts is None:
            return None
        # A structured selector may validly continue a persisted guided
        # contract for a short slot answer. This validates lineage only; it
        # never selects an operation without the provider result.
        context = conversation_context or {}
        active = context.get("active_guided_operation") or (
            context.get("operation_state") if not context.get("conversation_state_version") else None
        )
        if (
            classification.selector_source == "guided_state"
            and isinstance(active, Mapping)
            and active.get("operation_id") == contract.operation_id
        ):
            return None
        # Selection metadata guides the model before it picks a contract. It
        # must not be replayed against lossy lexical facts afterwards: the
        # selected contract already owns the canonical typed polarity above.
        # `any_entities` guides the model candidate manifest. Values such as
        # setup, plan and bot are semantic subjects, not fields in the typed
        # selector entity schema, so re-checking them with local vocabulary
        # after a schema-valid model selection would reintroduce a shadow
        # keyword router at the validation boundary.
        if contract.requires_verified_context:
            context = conversation_context or {}
            degraded = context.get("last_degraded_context")
            has_degraded_evidence = (
                classification.operation_id in {
                    "explain_previous_evidence", "reformulate_previous_response", "evaluate_bot",
                }
                and isinstance(degraded, Mapping)
                and bool(degraded.get("evidence_refs"))
            )
            has_safe_terminal_boundary = (
                classification.operation_id == "explain_previous_evidence"
                and isinstance(context.get("last_safe_terminal_context"), Mapping)
                and bool(context["last_safe_terminal_context"].get("terminal_reason"))
            )
            has_released_response = (
                classification.operation_id in {
                    "explain_previous_evidence",
                    "reformulate_previous_response",
                }
                and isinstance(context.get("last_released_context"), Mapping)
                and bool(context["last_released_context"].get("run_id"))
            )
            if not (
                context.get("last_verified_context")
                or context.get("last_verified_conclusion")
                or has_degraded_evidence
                or has_safe_terminal_boundary
                or has_released_response
            ):
                return "operation_verified_context_missing"
        # An action contract that receives an explicit target must retain that
        # target; a workspace asset is context, not an action substitute.
        if contract.operation_id in {"watchlist_add", "watchlist_remove"}:
            if facts.explicit_target_asset and not facts.referenced_asset:
                return "operation_target_asset_invalid"
        return None
