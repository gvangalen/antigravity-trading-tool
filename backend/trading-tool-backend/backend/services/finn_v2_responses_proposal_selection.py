"""Translate a model proposal candidate into the existing registry-backed run plan."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from backend.services.asset_catalog_service import (
    mentioned_catalog_symbols, requested_catalog_trading_pair,
    resolve_catalog_symbol, unsupported_catalog_pair_mention,
)
from backend.services.finn_v2_request_analysis_service import FinnV2RequestAnalysisService
from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.domain.finn_trader_profile_action_contract import (
    chat_preference_candidate, explicit_profile_note_addition,
)
from backend.domain.finn_v2_setup_input_catalog import FinnV2SetupInputCatalog
from backend.schemas.finn_v2_orchestrator_schema import RequestAnalysisResult, RequestPlan
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService
from backend.services.finn_v2_responses_tool_catalog import FinnResponsesToolCall, FinnResponsesToolError
from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
from backend.services.watchlist_conversation_service import replacement_mentions


def onboarding_profile_intro(message: str) -> bool:
    return str(message or "").strip().casefold().startswith((
        "werk mijn traderprofiel bij. ik heb de onboarding afgerond.",
        "update my trader profile. i have completed onboarding.",
        "aktualisiere mein traderprofil. ich habe das onboarding abgeschlossen.",
    ))


def onboarding_profile_declined(message: str) -> bool:
    normalized = re.sub(r"[.,!?]+", " ", str(message or "").casefold())
    normalized = " ".join(normalized.split())
    return bool(re.fullmatch(
        r"(?:nee(?: bedankt)?(?: geen aanvulling)?|nee (?:ik heb )?geen aanvulling|"
        r"ik heb geen (?:verdere )?aanvulling|geen (?:verdere )?aanvulling|"
        r"niets(?: extra| toe te voegen)?|"
        r"no(?: thanks)?(?: nothing to add)?|nothing to add|"
        r"nein(?: danke)?(?: keine ergänzung)?|keine ergänzung|"
        r"stop|annuleer|cancel)", normalized,
    ))


def onboarding_portfolio_context_answer(message: str) -> bool:
    """Accept a user's portfolio *intention* as profile text, never an action."""
    text = str(message or "").strip()
    if len(text) > 1000 or "?" in text or onboarding_profile_declined(text):
        return False
    normalized = text.casefold()
    # A separate read, configuration or transaction request must be routed on
    # its own contract instead of being silently saved as onboarding context.
    if re.search(
        r"\b(?:maak|maken|aanmaken|opzetten|plaats|plaatsen|koop|kopen|verkoop|verkopen|"
        r"open|openen|sluit|sluiten|start|starten|activeer|activeren|toon|tonen|"
        r"lees|lezen|analyseer|analyseren|beoordeel|beoordelen|vergelijk|"
        r"vergelijken|geef|geven|zet|zetten|voeg|toevoegen|wijzig|wijzigen|"
        r"koppel|koppelen|doe|aankoop|order|trade|handel|liquideer|liquideren|"
        r"verplaats|verplaatsen|weghalen|uitbreiden|omzetten|omzet|uitschakelen|"
        r"investeer|investeren|beleg|beleggen|negeer|ignore|"
        r"create|buy|sell|show|read|activate|"
        r"add|update|delete)\b",
        normalized,
    ):
        return False
    if re.search(r"\b(?:nu|vandaag|now|today|jetzt|heute)\b", normalized) and re.search(
        r"\b(?:investeren|beleggen|invest|buy|kaufen|investieren)\b", normalized,
    ):
        return False
    if re.search(r"[€$]|\b\d+(?:[,.]\d+)?\s*(?:euro|eur|dollar|usd)\b", normalized):
        return False
    percentages = re.findall(r"(\d+(?:[,.]\d+)?)\s*%", normalized)
    if any(float(value.replace(",", ".")) > 100 for value in percentages):
        return False
    if len(percentages) > 1 and sum(float(value.replace(",", ".")) for value in percentages) > 100:
        return False
    # A complete, bounded sentence is required. A keyword match can swallow a
    # second instruction ("... Voer dit nu uit") into a profile proposal.
    answer = normalized.replace("’", "'").removesuffix(".")
    asset = r"(?:btc|bitcoin|crypto|cryptovaluta|aandelen|stocks|shares|aktien|etf(?:'s|s)?|indexfondsen|cash|kas)"
    asset_list = rf"{asset}(?:\s*(?:,|en|and|und)\s*{asset})*"
    allocation = rf"\d+(?:[,.]\d+)?\s*%\s*{asset}"
    allocations = rf"{allocation}(?:\s*(?:,|en|and|und)\s*{allocation})*"
    safe_forms = (
        asset_list,
        rf"(?:ik wil )?(?:eerst )?(?:alleen|uitsluitend|only|nur)\s+{asset}(?: voorlopig)?",
        rf"ik wil mijn portefeuille (?:voor de lange termijn )?(?:spreiden|verdelen) over {asset_list}",
        rf"ik wil mijn portefeuille (?:voor de lange termijn )?opbouwen met {asset_list}",
        rf"ik wil een gespreide portefeuille met {asset_list}",
        rf"ik wil gespreid over {asset_list}",
        rf"(?:ik wil )?(?:een )?mix van {asset_list}(?: in mijn portefeuille)?",
        rf"ik wil {allocations}(?: in mijn portefeuille)?",
        rf"ik wil rustig opbouwen en mijn portefeuille over {asset_list} spreiden",
        rf"{asset_list}\. ik wil rustig vermogen opbouwen voor de lange termijn "
        rf"en ben (?:beginner|ervaren|gevorderd); houd het risico (?:beperkt|laag)",
        rf"ich möchte mein portfolio auf {asset_list} verteilen",
        rf"i want to (?:diversify|spread) my portfolio across {asset_list}",
        rf"mijn doel is (?:vermogensopbouw|vermogen opbouwen|sparen voor mijn pensioen)"
        rf"(?: met (?:{asset_list}|{allocations}))?(?:; ik ben (?:beginner|ervaren|gevorderd))?",
        r"(?:lange termijn|vermogensopbouw|pensioen)",
    )
    return any(re.fullmatch(form, answer) for form in safe_forms)


def onboarding_profile_guided_reply(message: str) -> bool:
    text = str(message or "").strip()
    if not text or len(text) > 1000 or "?" in text:
        return False
    # Only complete, bounded preference answers bypass the model relevance
    # check. A mixed or unfamiliar reply goes through the normal route instead
    # of becoming the contents of a confirmable profile mutation.
    bounded_answers = (
        r"(?:rustig opbouwen|conservatief|build steadily|conservative|ruhig aufbauen|konservativ|"
        r"maximaal \d+(?:[,.]\d+)?\s*% per idee|"
        r"at most \d+(?:[,.]\d+)?\s*% per idea|"
        r"maximal \d+(?:[,.]\d+)?\s*% pro idee|"
        r"ik wil geen orders? zonder (?:mijn )?bevestiging|"
        r"ik wil niet dat finn een bot start zonder (?:mijn )?bevestiging|"
        r"ik ben (?:beginner|gevorderd|ervaren)|"
        r"ich bin (?:anfänger|erfahren|fortgeschritten)|"
        r"mijn doel is (?:vermogensopbouw|vermogen opbouwen|lange termijn beleggen)|"
        r"mijn voorkeur is (?:conservatief|gebalanceerd|actief|passief)|"
        r"ik wil rustig vermogen opbouwen|"
        r"i prefer slow growth with limited risk|"
        r"ik wil (?:niet meer dan|maximaal|hooguit|minder dan) "
        r"(?:\d+(?:[,.]\d+)?\s*%|(?:een|twee|drie|vier|vijf|zes|zeven|acht|negen|tien) procent) "
        r"(?:van mijn (?:paper-kas|kapitaal|portefeuille) )?(?:per idee )?inzetten|"
        r"\d+(?:[,.]\d+)?\s*%)\.?"
    )
    if re.fullmatch(bounded_answers, text, re.I):
        percentage = re.search(r"(\d+(?:[,.]\d+)?)\s*%", text)
        return percentage is None or 0 <= float(percentage.group(1).replace(",", ".")) <= 100
    background_answer = (
        r"(?:ik ben (?:beginner|ervaren|gevorderd)|"
        r"ik heb (?:weinig|beperkte|veel) ervaring(?: met beleggen)?)"
        r"(?: en (?:ik )?wil (?:voorzichtig|rustig|conservatief) beginnen|"
        r" en (?:ik )?wil maximaal \d+(?:[,.]\d+)?\s*% per idee inzetten)?\.?"
    )
    if re.fullmatch(background_answer, text, re.I):
        percentage = re.search(r"(\d+(?:[,.]\d+)?)\s*%", text)
        return percentage is None or float(percentage.group(1).replace(",", ".")) <= 100
    return onboarding_portfolio_context_answer(text)


def onboarding_profile_model_answer(message: str) -> bool:
    """Accept only bounded personal answers if the model selected this tool."""
    text = str(message or "").strip()
    if not text or len(text) > 1000 or "?" in text:
        return False
    if onboarding_profile_guided_reply(text):
        return True
    bounded_answers = (
        r"(?:ik wil (?:rustig|voorzichtig|geleidelijk) "
        r"(?:kiezen(?: en bij twijfel eerst wachten)?|"
        r"vermogen opbouwen(?: voor mijn pensioen| op lange termijn)?|"
        r"beleggen op lange termijn)|"
        r"mijn doel is (?:rustig |geleidelijk )?"
        r"(?:vermogen opbouwen|vermogensopbouw|sparen voor mijn pensioen|"
        r"lange termijn beleggen)|"
        r"mijn voorkeur is (?:laag|lage|beperkt|gebalanceerd|conservatief|passief) "
        r"(?:risico|risicoprofiel)(?: en lange termijn)?|"
        r"i prefer (?:slow|steady|cautious) (?:growth|investing)"
        r"(?: with (?:limited|low) risk)?)\.?"
    )
    return bool(re.fullmatch(bounded_answers, text, re.I))


class FinnResponsesProposalSelection:
    def __init__(self, registry: FinnV2OperationRegistry | None = None) -> None:
        self.registry = registry or FinnV2OperationRegistry()
        self.states = FinnV2OperationStateService()

    def from_call(
        self,
        *,
        call: FinnResponsesToolCall,
        message: str,
        conversation_context: Mapping[str, object],
        verified_asset: str | None,
        read_context: Sequence[Mapping[str, Any]] = (),
        verified_parent_setup: Mapping[str, object] | None = None,
        verified_target_inputs: Mapping[str, object] | None = None,
        verified_memory_candidate_text: str | None = None,
    ) -> RequestAnalysisResult:
        if call.operation_id is None:
            raise ValueError("proposal_operation_required")
        contract = self.registry.require_supported(call.operation_id)
        if contract.mode not in {"CREATE_PROPOSAL", "ACTION_PROPOSAL"}:
            raise ValueError("proposal_operation_not_write_contract")
        inputs = dict(call.inputs)
        explicit_profile_note = (
            explicit_profile_note_addition(message)
            if contract.operation_id == "save_trader_profile" else None
        )
        chat_preference = (
            chat_preference_candidate(message)
            if contract.operation_id == "save_trader_profile"
            and call.target_reference == "user_chat_preference" else None
        )
        is_onboarding_profile_intro = (
            contract.operation_id == "save_trader_profile"
            and onboarding_profile_intro(message)
        )
        prior_profile_discovery = dict(conversation_context.get("active_guided_operation") or {})
        onboarding_profile_answer = (
            contract.operation_id == "save_trader_profile"
            and prior_profile_discovery.get("operation_id") == "save_trader_profile"
            and prior_profile_discovery.get("onboarding_profile_discovery") is True
            and bool(prior_profile_discovery.get("missing_required_inputs"))
        )
        if is_onboarding_profile_intro:
            # Saved onboarding choices are evidence, not a new user answer.
            # Do not let a model copy them into an immediate proposal.
            inputs.pop("profile_fields", None)
        elif explicit_profile_note:
            inputs["profile_fields"] = {"trader_context": explicit_profile_note}
        elif chat_preference:
            # Never persist a model paraphrase as a user preference. The
            # proposal contains the user's exact bounded statement.
            inputs["profile_fields"] = {"trader_context": chat_preference}
        elif (call.target_reference == "verified_memory_candidate"
              and verified_memory_candidate_text == message.strip()):
            inputs["profile_fields"] = {"trader_context": verified_memory_candidate_text}
        elif onboarding_profile_answer:
            answer = str(message or "").strip()
            # Only the user's new words may enter this proposal. The model
            # cannot rewrite previously saved style, goal, or risk choices.
            inputs["profile_fields"] = {"trader_context": answer} if (
                onboarding_profile_model_answer(answer)
                and not onboarding_profile_declined(answer)
            ) else {}
        if contract.operation_id in {"update_setup", "update_strategy", "update_bot"}:
            from backend.services.setup_service import SetupService
            from backend.services.strategy_service import StrategyService
            from backend.schemas.bot_schema import BotConfigUpdateSchema

            allowed_fields = {
                "update_setup": SetupService.UPDATE_ALLOWED_FIELDS,
                "update_strategy": StrategyService.UPDATE_ALLOWED_FIELDS,
                "update_bot": frozenset(BotConfigUpdateSchema.__fields__) | {"budget"},
            }[contract.operation_id]
            model_changes = inputs.get("changed_fields")
            if isinstance(model_changes, dict):
                typed_changes = self.states.explicit_inputs(
                    contract=contract, message=message, explicit_asset=None,
                ).get("changed_fields") or {}
                inputs["changed_fields"] = {
                    **{key: value for key, value in model_changes.items() if key in allowed_fields},
                    **{key: value for key, value in typed_changes.items() if key in allowed_fields},
                }
        semantic_target_candidate = bool(
            contract.operation_id == "create_bot"
            and conversation_context.get("immediate_bot_pair_semantic_candidate") is True
            and not conversation_context.get("verified_immediate_bot_pair_default")
        )
        pending_target_choice = bool(
            contract.operation_id == "create_bot"
            and dict(conversation_context.get("active_guided_operation") or {}).get("target_choice_required")
        )
        if pending_target_choice:
            inputs.pop("strategy_id", None)
        verified_action_inputs: dict[str, object] = {}
        immediate_guard_reason = str(
            conversation_context.get("immediate_bot_pair_guard_reason") or "not_evaluated"
        )
        verified_immediate_bot_pair_default = bool(
            contract.operation_id == "create_bot"
            and conversation_context.get("verified_immediate_bot_pair_default")
            and call.target_reference != "other_saved_plan"
        )
        mentions_recent_plan = bool(
            contract.operation_id == "create_bot"
            and re.search(
                r"\b(?:zojuist|net\s+(?:aangemaak\w*|opgeslag\w*|gemaak\w*)|"
                r"(?:just|recently)\s+(?:created|saved))\b",
                message, re.IGNORECASE,
            )
        )
        correction_context = dict(conversation_context.get("proposal_correction_result") or {})
        same_target_field_revision = bool(
            correction_context.get("status") == "cancelled"
            and correction_context.get("operation_id") == contract.operation_id
            and correction_context.get("proposal_id")
            and correction_context.get("previous_asset") == correction_context.get("requested_instrument")
            and (correction_context.get("corrected_fields") or correction_context.get("corrected_name")
                 or correction_context.get("scheduled_dca_revision"))
            and call.target_reference != "other_saved_plan"
            and not mentions_recent_plan
        )
        if (contract.operation_id == "create_bot"
                and call.target_reference == "other_saved_plan"
                and not pending_target_choice):
            # The model explicitly selected a different saved plan. The
            # immediate action and older guided draft are not candidates for
            # its strategy slot; owner-scoped resolution must find that plan.
            conversation_context = {}
        if verified_immediate_bot_pair_default:
            # The Responses proposal tool is FINN's actual write selection
            # path. A model-provided strategy ID or an older guided draft may
            # not decide what "just created" refers to.
            immediate = dict(
                (conversation_context.get("immediate_previous_action_result")
                 if conversation_context.get("strict_immediate_action_lineage")
                 else conversation_context.get("previous_action_result"))
                or {}
            )
            canonical = dict(immediate.get("canonical_entity") or {})
            setup_id = str(immediate.get("entity_id") or "")
            linked_setup_id = str(canonical.get("setup_id") or "")
            strategy_id = str(canonical.get("strategy_id") or "")
            action_asset = resolve_catalog_symbol(canonical.get("symbol") or canonical.get("asset"))
            current_assets = mentioned_catalog_symbols(message)
            setup_name = FinnV2RequestAnalysisService._extract_quoted_entity_name(message, "setup")
            strategy_name = FinnV2RequestAnalysisService._extract_quoted_entity_name(message, "strateg")
            generic_strategy_relation = bool(strategy_name and re.match(
                r"(?:die\s+)?(?:bij|van)\s+(?:het|de)\s+(?:zojuist|net)\s+"
                r"(?:aangemaakte?|opgeslagen)\s+"
                r"(?:[A-Z]{2,8}\s+)?(?:DCA[-\s]+)?(?:plan|setup)\b",
                strategy_name, re.IGNORECASE,
            )) or bool(strategy_name and re.match(
                r"(?:die\s+)?(?:bij|van)\s+(?:dit|dat|deze)\s+"
                r"(?:DCA[-\s]+)?(?:plan|setup)\b",
                strategy_name, re.IGNORECASE,
            ))
            named_related_object = bool(setup_name or (strategy_name and not generic_strategy_relation))
            pair_is_valid = bool(
                immediate.get("operation_id") == "create_setup"
                and immediate.get("entity_type") == "setup"
                and immediate.get("result_status") == "succeeded"
                and setup_id.isdigit() and setup_id == linked_setup_id
                and strategy_id.isdigit() and action_asset
                and (not named_related_object or verified_immediate_bot_pair_default)
                and (not current_assets or current_assets == {action_asset})
            )
            if pair_is_valid:
                verified_action_inputs["strategy_id"] = int(strategy_id)
                inputs["strategy_id"] = int(strategy_id)
                # The confirmed setup owns the bot's asset. An older
                # workspace asset cannot change that relationship.
                verified_asset = action_asset
                for field in ("asset", "symbol"):
                    if field in inputs and resolve_catalog_symbol(inputs[field]) != action_asset:
                        inputs.pop(field)
            else:
                inputs.pop("strategy_id", None)
                # An invalid immediate reference must not borrow any older
                # guided state, correction draft or conversation target.
                conversation_context = {}
        elif not pending_target_choice and not same_target_field_revision and (
            immediate_guard_reason not in {"not_evaluated", "accepted", "no_direct_reference"}
            or mentions_recent_plan or (
                contract.operation_id == "create_bot"
                and (call.target_reference == "confirmed_previous_plan"
                     or conversation_context.get("immediate_bot_pair_semantic_candidate") is True)
            )
        ):
            # A claimed recent target that was not verified against the exact
            # parent action must not inherit an older guided strategy.
            inputs.pop("strategy_id", None)
            conversation_context = {}
        explicitly_named = self.states._name_input_from_text(message)
        if contract.operation_id.startswith("create_") and explicitly_named and "name" in contract.required_inputs:
            # Explicit user input outranks a model candidate that shortened the name.
            inputs["name"] = explicitly_named
        if contract.operation_id == "create_setup":
            requested_pair = requested_catalog_trading_pair(message)
            if requested_pair is not None:
                inputs["symbol"], inputs["quote_currency"] = requested_pair
            else:
                # The model cannot select a trading quote from the catalog
                # default or an unrelated workspace asset.
                inputs.pop("quote_currency", None)
            explicit_day = self.states.explicit_inputs(
                contract=contract, message=message, explicit_asset=None,
            ).get("dca_day")
            if explicit_day is not None:
                inputs["dca_day"] = explicit_day
            else:
                # The model may propose a valid weekday that the owner never chose.
                # Persisted guided state is merged by the existing state service.
                inputs.pop("dca_day", None)
            # Contribution cadence is not a chart timeframe. The model's
            # candidate may fill this required slot only when the user's
            # current text actually states a canonical setup timeframe.
            revision = dict(conversation_context.get("proposal_revision") or {})
            prior_inputs = dict(dict(revision.get("guided_state") or {}).get("collected_inputs") or {})
            explicit_timeframe = FinnV2SetupInputCatalog.explicit_chart_timeframe_from_text(
                message, ignored_names=(
                    str(prior_inputs.get("name") or ""),
                    str(explicitly_named or ""),
                ),
            )
            revising_draft = (
                call.draft_intent == "revise"
                and revision.get("operation_id") == contract.operation_id
                and bool(revision.get("proposal_id"))
            )
            if revising_draft and prior_inputs.get("timeframe") and explicit_timeframe is None:
                inputs["timeframe"] = prior_inputs["timeframe"]
            elif explicit_timeframe is not None:
                inputs["timeframe"] = explicit_timeframe
            elif not dict(conversation_context.get("active_guided_operation") or {}):
                inputs.pop("timeframe", None)
        # A correction such as "for ETH, not BTC" names two catalog assets,
        # but only one is a candidate for the proposed object. Keep the
        # conservative multi-asset guard for genuinely positive mentions.
        positive_message = re.sub(
            r"\b(?:niet|not|geen|kein)\s+[A-Za-z0-9]+(?:/[A-Za-z0-9]+)?",
            " ", message, flags=re.IGNORECASE,
        )
        unsupported_pair = unsupported_catalog_pair_mention(positive_message)
        if unsupported_pair:
            raise FinnResponsesToolError(
                "asset_pair_not_in_catalog",
                details={
                    "status": "unsupported",
                    "requested_instrument": unsupported_pair,
                    "instruction": (
                        f"The full instrument {unsupported_pair} is not in the asset catalog. "
                        "Explain this clearly. Do not replace the pair with its base asset or "
                        "create a proposal. The user may choose a supported catalog asset."
                    ),
                },
            )
        correction = dict(conversation_context.get("proposal_correction_result") or {})
        correction_target = str(correction.get("requested_instrument") or "").upper()
        mentioned_assets = mentioned_catalog_symbols(positive_message)
        replacement = replacement_mentions(message, DEFAULT_ASSET_CATALOG)
        if replacement and contract.operation_id == "watchlist_add":
            # A directed replacement mentions both the removed source and the
            # destination. Only the destination is a positive add target.
            mentioned_assets = {str(replacement["target"]["symbol"])}
        awaiting_instrument = bool(
            correction.get("status") == "cancelled"
            and correction.get("awaiting_instrument")
            and correction.get("operation_id") == contract.operation_id
        )
        old_asset = str(correction.get("previous_asset") or "").upper()
        if awaiting_instrument and str(verified_asset or "").upper() == old_asset:
            # The prior draft's asset is contrast in this correction, never a
            # verified target for the replacement whose ticker is still open.
            verified_asset = None
        if awaiting_instrument and old_asset in mentioned_assets:
            # In "een aandeel in plaats van ETH", ETH is the rejected target.
            mentioned_assets.discard(old_asset)
        if (
            correction.get("status") == "cancelled"
            and correction_target in mentioned_assets
            and str(correction.get("previous_asset") or "").upper() in mentioned_assets
        ):
            # A superseded asset remains in the user's contrast or revocation
            # sentence; it is not a second positive target for the new card.
            mentioned_assets.discard(str(correction["previous_asset"]).upper())
        if len(mentioned_assets) > 1:
            raise ValueError("proposal_asset_ambiguous")
        correction_inputs = {}
        if (
            correction.get("status") == "cancelled"
            and correction.get("operation_id") == contract.operation_id
            and (correction_target in mentioned_assets or awaiting_instrument
                 or correction.get("corrected_name") or correction.get("corrected_fields")
                 or correction.get("target_change_requested")
                 or correction.get("scheduled_dca_revision"))
        ):
            # The old proposal is irrevocably cancelled. Its owner-scoped,
            # user-supplied non-asset fields may seed a replacement after an
            # asset clarification, without reviving the old proposal ID.
            correction_inputs = dict(correction.get("prior_inputs") or {})
            old_asset = str(correction.get("previous_asset") or "")
            old_name = str(correction_inputs.get("name") or "")
            if correction_target and correction_target != old_asset and old_asset and re.search(rf"(?<![A-Za-z0-9]){re.escape(old_asset)}(?![A-Za-z0-9])", old_name, re.IGNORECASE):
                correction_inputs.pop("name", None)
            if correction_target:
                correction_inputs["symbol"] = correction_target
            if correction.get("corrected_name"):
                correction_inputs["name"] = str(correction["corrected_name"])
        if same_target_field_revision:
            # A verified correction to the open draft is the owner's newest
            # instruction. The model may echo stale fields from the cancelled
            # card; those cannot override the corrected name or values.
            corrected_fields = dict(correction.get("corrected_fields") or {})
            typed_fields = self.states.explicit_inputs(
                contract=contract, message=message, explicit_asset=None,
            )
            if contract.operation_id == "create_strategy":
                # A proposal correction reuses prior_inputs through derived
                # state, but supplied model inputs otherwise win over them.
                # Retain untouched financial fields from the cancelled card.
                for field in ("base_amount", "entry", "stop_loss", "targets", "price_currency"):
                    if (field in correction_inputs and field not in corrected_fields
                            and field not in typed_fields):
                        inputs[field] = correction_inputs[field]
            inputs.update(corrected_fields)
            if correction.get("corrected_name"):
                inputs["name"] = str(correction["corrected_name"])
        raw_asset = inputs.get("asset") or inputs.get("symbol")
        supplied_asset = resolve_catalog_symbol(raw_asset) or ""
        if awaiting_instrument and supplied_asset == old_asset:
            inputs.pop("asset", None)
            inputs.pop("symbol", None)
            supplied_asset = ""
        if raw_asset and (not supplied_asset or (supplied_asset not in mentioned_assets and supplied_asset != verified_asset)):
            inputs.pop("asset", None)
            inputs.pop("symbol", None)
            supplied_asset = ""
        if supplied_asset and verified_asset and supplied_asset != verified_asset.upper():
            raise ValueError("proposal_asset_conflicts_with_verified_context")
        if supplied_asset:
            for field in ("asset", "symbol"):
                if field in inputs:
                    inputs[field] = supplied_asset
        replacement_asset = supplied_asset or (next(iter(mentioned_assets)) if len(mentioned_assets) == 1 else "")
        if awaiting_instrument and replacement_asset and replacement_asset != old_asset:
            prior_name = str(correction_inputs.get("name") or "")
            if old_asset and re.search(rf"(?<![A-Za-z0-9]){re.escape(old_asset)}(?![A-Za-z0-9])", prior_name, re.I):
                correction_inputs.pop("name", None)
        context = dict(conversation_context)
        revision = dict(context.get("proposal_revision") or {})
        # A model can label a follow-up as a new draft even when it is clearly
        # continuing the owner's open proposal. The persisted proposal is the
        # source of continuity; only an explicit request for a separate object
        # starts over. This guard does not choose an answer for the model.
        separate_object_requested = bool(re.search(
            r"\b(?:maak|create|erstelle)\b.{0,75}\b(?:nieuwe|nieuw|new|neue|weiteres|another|tweede|second|aparte|separate|nog een)\b"
            r".{0,55}\b(?:setup|plan|strategie|strategy|bot)\b|"
            r"\b(?:nog een|another|weitere|tweede|second|aparte|separate)\s+(?:setup|plan|strategie|strategy|bot)\b",
            message, re.IGNORECASE,
        ))
        revising_current_draft = (
            revision.get("operation_id") == contract.operation_id
            and bool(revision.get("proposal_id"))
            and not separate_object_requested
        )
        if revising_current_draft or (call.draft_intent == "revise" and not separate_object_requested):
            if revision.get("operation_id") != contract.operation_id or not revision.get("proposal_id"):
                if not contract.operation_id.startswith(("update_", "delete_", "deactivate_")):
                    raise ValueError("revisable_proposal_not_found_in_conversation")
                context.pop("proposal_revision", None)
            else:
                context["active_guided_operation"] = dict(revision.get("guided_state") or {})
                context["open_proposal_id"] = revision["proposal_id"]
        else:
            context.pop("proposal_revision", None)
        guided = dict(context.get("active_guided_operation") or {})
        if awaiting_instrument and replacement_asset and replacement_asset != old_asset:
            guided_inputs = dict(guided.get("collected_inputs") or {})
            if old_asset and re.search(rf"(?<![A-Za-z0-9]){re.escape(old_asset)}(?![A-Za-z0-9])", str(guided_inputs.get("name") or ""), re.I):
                guided_inputs.pop("name", None)
                guided["collected_inputs"] = guided_inputs
                context["active_guided_operation"] = guided
        prior_name = dict(guided.get("collected_inputs") or {}).get("name")
        read_object_names = {
            str(data["name"]).casefold()
            for read in read_context
            for result in (read.get("results") or [])
            if isinstance(result, Mapping)
            for data in [result.get("data")]
            if isinstance(data, Mapping) and data.get("name")
        }
        requires_parent = any(field in contract.required_inputs for field in ("setup_id", "strategy_id"))
        if (
            contract.operation_id.startswith("create_")
            and requires_parent
            and inputs.get("name")
            and not explicitly_named
            and not prior_name
        ):
            inputs.pop("name")
        if (
            contract.operation_id.startswith("create_")
            and inputs.get("name")
            and str(inputs["name"]).casefold() in read_object_names
            and str(explicitly_named or "").casefold() != str(inputs["name"]).casefold()
        ):
            inputs.pop("name")
        if (
            contract.operation_id.startswith("create_")
            and inputs.get("name")
            and not prior_name
            and str(inputs["name"]).casefold() not in message.casefold()
        ):
            # A generated label is not an explicitly supplied user name.
            inputs.pop("name")
        verified_watchlist_quote = None
        prior_pair = dict(context.get("last_setup_pair_choice") or {})
        prior_explicit_quote = (
            str(prior_pair.get("quote_currency") or "").upper()
            if contract.operation_id == "create_setup"
            and replacement_asset
            and str(prior_pair.get("symbol") or "").upper() == replacement_asset
            else None
        )
        if contract.operation_id == "create_setup" and replacement_asset:
            matching_quotes = {
                str(row.get("quote_currency") or "").upper()
                for read in read_context
                for result in (read.get("results") or [])
                if isinstance(result, Mapping)
                and result.get("scope") == "read_watchlist"
                and result.get("status") == "completed"
                for data in (result.get("data") or {},)
                if isinstance(data, Mapping)
                for row in (data.get("symbols") or [])
                if isinstance(row, Mapping)
                and str(row.get("symbol") or "").upper() == replacement_asset
                and str(row.get("quote_currency") or "").upper() in {"EUR", "USDT"}
            }
            if len(matching_quotes) == 1:
                verified_watchlist_quote = next(iter(matching_quotes))
        state = self.states.resolve(
            contract=contract,
            message="" if awaiting_instrument and not replacement_asset else message,
            # A named catalog asset in the user's turn is stronger evidence
            # than an omitted model tool field. Preserve it in guided replies.
            explicit_asset=replacement_asset or verified_asset,
            conversation_context=context,
            supplied_inputs=inputs,
            derived_inputs={**correction_inputs, **dict(verified_parent_setup or {})},
            verified_action_inputs=verified_action_inputs,
            verified_target_inputs=verified_target_inputs,
            verified_watchlist_quote=verified_watchlist_quote,
            prior_explicit_quote=prior_explicit_quote,
            model_tool_inputs=True,
        )
        inputs = dict(state.collected_inputs)
        asset = str(inputs.get("asset") or inputs.get("symbol") or verified_asset or "").upper() or None
        operation_state = state.dict()
        if is_onboarding_profile_intro or onboarding_profile_answer:
            operation_state["onboarding_profile_discovery"] = True
        if explicit_profile_note or chat_preference or (
            call.target_reference == "verified_memory_candidate"
            and verified_memory_candidate_text == message.strip()
        ):
            operation_state["explicit_profile_note_addition"] = True
        if awaiting_instrument and not replacement_asset and "symbol" in state.missing_required_inputs:
            # Ask for the new ticker before any remaining setup fields. The
            # old asset was explicitly withdrawn, so asking for type first
            # makes the replacement look like a continuation of that plan.
            operation_state["next_missing_input"] = "symbol"
        if contract.operation_id in {"create_setup", "create_strategy"}:
            # This is the owner-bound guided context used by the Responses
            # proposal gate *before* orchestration. Preserve every user turn
            # so an earlier unencoded trading rule cannot disappear when the
            # last answer only supplies a name, amount, or execution mode.
            prior = dict(context.get("active_guided_operation") or {})
            messages = list(prior.get("guided_user_messages") or [])
            if not messages and correction.get("status") == "cancelled":
                messages = list(correction.get("prior_user_messages") or [])
            prior_origin = str(prior.get("original_request") or "").strip()
            if prior_origin and not messages:
                messages.append(prior_origin)
            messages.append(str(message or "").strip())
            operation_state.update({
                "original_request": prior_origin or str(message or "").strip(),
                "guided_user_messages": messages[:20],
                "guided_history_truncated": bool(
                    prior.get("guided_history_truncated")
                    or correction.get("prior_history_truncated")
                    or len(messages) > 20
                ),
            })
        if contract.operation_id == "create_bot" and (
            pending_target_choice
            or semantic_target_candidate
        ):
            operation_state["target_choice_required"] = True
        if contract.operation_id == "create_bot":
            # Enum and boolean only: enough to diagnose a lost immediate
            # target without persisting model text or an owner-scoped ID.
            operation_state["selection_diagnostic"] = {
                "target_reference": call.target_reference or "unspecified",
                "bound_immediate_pair": bool(verified_action_inputs.get("strategy_id")),
                "binding_guard_reason": immediate_guard_reason,
            }
        plan = RequestPlan(
            user_goal=contract.semantic_description or contract.operation_id,
            initial_operation_id=contract.operation_id,
            operation_id=contract.operation_id,
            operation_contract_version=contract.version,
            interaction_mode=contract.mode,
            primary_domains=[contract.domain],
            required_information_scopes=list(contract.required_scopes),
            optional_information_scopes=list(contract.optional_scopes),
            requested_operation=contract.operation_id,
            referenced_entities=inputs,
            target_asset=asset,
            target_asset_source="model_explicit" if supplied_asset else "verified_context",
            referenced_asset=supplied_asset or None,
            selector_source="responses_tool_call",
            selector_confidence="high",
            candidate_operation_ids=[contract.operation_id],
            selection_domain=contract.domain,
            selection_supported=True,
            operation_state=operation_state,
            missing_information=list(state.missing_required_inputs),
            clarification_required=bool(state.missing_required_inputs),
            confidence_score=1.0,
        )
        return RequestAnalysisResult(
            interaction_mode=contract.mode,
            explicit_asset=asset,
            output_contract=contract.operation_id,
            requests_change=True,
            confidence="high",
            reasoning_required=True,
            request_plan=plan,
        )
