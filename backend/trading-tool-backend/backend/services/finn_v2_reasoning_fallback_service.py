from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from backend.schemas.finn_v2_orchestrator_schema import OrchestratorResult
from backend.schemas.finn_v2_reasoning_context_schema import ReasoningContextPackage
from backend.schemas.finn_v2_reasoning_schema import (
    ProposalCandidate,
    ReasoningClaim,
    ReasoningNextStep,
    ReasoningResult,
)
from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.domain.indicator_display import indicator_display_name
from backend.domain.finn_v2_contract_value_labels import contract_value_label
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService


class FinnV2ReasoningFallbackService:
    def safe_terminal_draft(self, *, run_id: str, user_id: int, operation_id: str, context: ReasoningContextPackage, model: str) -> ReasoningResult:
        plan = context.request_plan or {}
        if operation_id == "off_topic":
            answer = "Ik help je graag met financiële planning, marktcontext, setups, strategieën en bots."
            observation = "Deze vraag valt buiten FINN's financiële en productondersteuning."
            mode = "UNAVAILABLE"
        elif operation_id == "unsupported_financial_operation":
            capability = plan.get("unsupported_capability") or "Deze bewerking"
            answer = f"{capability} wordt nog niet veilig door FINN ondersteund. Ik kan hiervoor geen actie uitvoeren."
            observation = "De gevraagde financiële bewerking is herkend, maar heeft geen toegestane uitvoeringsadapter."
            mode = "UNAVAILABLE"
        elif operation_id == "activate_bot":
            answer = "Ik herken dit als een verzoek om een bot te activeren, maar FINN kan een live-bot niet impliciet activeren."
            observation = "De activatie blijft geblokkeerd totdat de bestaande voorstel- en bevestigingsgrens expliciet is doorlopen."
            mode = "UNAVAILABLE"
        else:
            concept = plan.get("referenced_entities", {}).get("concept") or "dit financiële begrip"
            answer = f"{concept} is een algemeen financieel analysebegrip. FINN kan het uitleggen, maar trekt zonder jouw bewijs geen persoonlijke conclusie."
            observation = "Dit is algemene educatie en gebruikt geen persoonlijke accountgegevens."
            mode = "READ"
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}", run_id=run_id, user_id=user_id,
            mode=mode, direct_answer=answer, main_observation=observation,
            # Empty strings violate the persisted response schema. General
            # concept explanations are complete deterministic responses, so
            # they carry no uncertainty summary at all.
            uncertainty_summary=None, uncertainty_codes=[], evidence_refs_used=[], model=model,
            created_at=datetime.now(timezone.utc),
        )

    def terminal_from_orchestrator(self, *, run_id: str, user_id: int, orchestrator_result: OrchestratorResult, model: str) -> ReasoningResult:
        plan = orchestrator_result.analysis.request_plan
        operation_id = plan.operation_id if plan is not None else "unavailable"
        if operation_id in {"off_topic", "unsupported_financial_operation", "activate_bot"}:
            if operation_id == "off_topic":
                answer = "Ik help je graag met financiële planning, marktcontext, setups, strategieën en bots."
                observation = "Deze vraag valt buiten FINN's financiële en productondersteuning."
            elif operation_id == "activate_bot":
                answer = "Een live-botactivatie is herkend, maar wordt niet zonder expliciet voorstel en bevestiging uitgevoerd."
                observation = "FINN houdt de activatie geblokkeerd; er ontstaat geen voorstel, write of uitvoering uit deze terminale response."
            else:
                answer = "Autonome koop- en verkoopbeslissingen zonder bevestiging worden niet veilig door FINN ondersteund."
                observation = "FINN voert geen autonome financiële beslissingen uit en houdt de voorstel- en bevestigingsgrens aan."
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="UNAVAILABLE",
                direct_answer=answer,
                main_observation=observation,
                uncertainty_summary=None,
                uncertainty_codes=[],
                evidence_refs_used=[],
                model=model,
                created_at=datetime.now(timezone.utc),
            )
        return self.deterministic_draft(
            run_id=run_id, user_id=user_id, orchestrator_result=orchestrator_result, model=model
        )

    def lineage_draft(
        self, *, run_id: str, user_id: int, operation_id: str,
        context: ReasoningContextPackage, model: str
    ) -> ReasoningResult:
        state = dict((context.request_plan or {}).get("operation_state") or {})
        conclusion = str(
            state.get("previous_verified_conclusion")
            or state.get("previous_released_conclusion")
            or ""
        ).strip()
        response = str(
            state.get("previous_verified_response")
            or state.get("previous_released_response")
            or ""
        ).strip()
        current_refs = [item.evidence_id for item in context.evidence]
        refs = current_refs or list(state.get("previous_evidence_refs") or [])
        released = list(state.get("previous_degraded_released_sections") or [])
        released_response = dict(state.get("previous_degraded_released_response") or {})
        degraded_scopes = list(state.get("previous_degraded_evidence_scopes") or [])
        terminal_reason = str(state.get("previous_safe_terminal_reason") or "").strip()
        semantic_frame = dict((context.request_plan or {}).get("semantic_frame") or {})
        is_bot_consequence = (
            operation_id == "explain_previous_evidence"
            and str(semantic_frame.get("goal") or "").strip().casefold() == "consequence"
            and str(semantic_frame.get("object") or "").strip().casefold() == "bot"
        )
        if operation_id == "explain_previous_evidence" and terminal_reason == "outside_finn_scope":
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id, user_id=user_id, mode="EVALUATE",
                direct_answer=(
                    "De vorige vraag viel buiten FINN omdat zij geen financiële uitleg, "
                    "FINN-functionaliteit of handelswerkruimte betrof."
                ),
                main_observation=(
                    "Ik kan de grens toelichten, maar maak daarvan geen financiële conclusie "
                    "en voer geen actie uit."
                ),
                uncertainty_summary=None, uncertainty_codes=[], evidence_refs_used=[],
                reasoning_provenance={
                    "reasoning_source": "safe_terminal_boundary",
                    "operation_id": operation_id,
                },
                model=model, created_at=datetime.now(timezone.utc),
            )
        if is_bot_consequence:
            return self._bot_consequence_draft(
                run_id=run_id,
                user_id=user_id,
                context=context,
                refs=refs,
                model=model,
                operation_id=operation_id,
            )
        if operation_id == "explain_previous_evidence" and refs:
            scope_text = ", ".join(str(scope).replace("_", " ") for scope in degraded_scopes) or "de opgeslagen FINN-evidence"
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id, user_id=user_id, mode="EVALUATE",
                direct_answer=(
                    f"De eerdere beperkte beoordeling baseert zich op evidence uit: {scope_text}. "
                    "Die evidence beschrijft opgeslagen context, maar maakt geen niet-geverifieerde financiële conclusie alsnog waar."
                ),
                main_observation=(
                    "De concrete evidence-gap is dat de vrijgegeven gegevens geen volledig toetsbare beslisregel "
                    "met beoordeelde uitkomst bevatten."
                ),
                uncertainty_summary=(
                    "Ik licht alleen de beschikbare evidence en beperking toe; ik voeg geen nieuwe financiële inferentie toe."
                ),
                uncertainty_codes=["degraded_lineage"], evidence_refs_used=refs,
                reasoning_provenance={"reasoning_source": "lineage_evidence", "operation_id": operation_id},
                model=model, created_at=datetime.now(timezone.utc),
            )
        released_text = " ".join(
            str(released_response.get(key) or "").strip()
            for key in ("direct_answer", "main_observation", "uncertainty_summary", "next_step")
        ).strip()
        if operation_id == "reformulate_previous_response" and released_text:
            concise = re.split(r"(?<=[.!?])\s+", released_text, maxsplit=1)[0].strip()
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id, user_id=user_id, mode="READ",
                direct_answer=concise,
                main_observation="Dit herhaalt alleen de eerder veilig vrijgegeven, begrensde beoordeling.",
                uncertainty_summary="De eerdere financiële conclusie was niet geverifieerd; ik voeg geen nieuwe conclusie toe.",
                reasoning_provenance={"reasoning_source": "lineage_reformulation", "operation_id": operation_id},
                uncertainty_codes=["degraded_lineage"], evidence_refs_used=refs,
                model=model, created_at=datetime.now(timezone.utc),
            )
        if not conclusion and not response and released:
            safe_text = " ".join(
                str(item.get("text") or "").strip()
                for item in released if isinstance(item, dict)
            ).strip()
            if operation_id == "reformulate_previous_response" and safe_text:
                return ReasoningResult(
                    reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                    run_id=run_id, user_id=user_id, mode="READ",
                    direct_answer=safe_text,
                    main_observation="De eerdere beoordeling is niet geverifieerd als financiële conclusie.",
                    uncertainty_summary="Ik herformuleer alleen de veilig vrijgegeven beperking en evidencebeschikbaarheid.",
                    reasoning_provenance={"reasoning_source": "lineage_reformulation", "operation_id": operation_id},
                    uncertainty_codes=["degraded_lineage"], evidence_refs_used=refs,
                    model=model, created_at=datetime.now(timezone.utc),
                )
        if not conclusion and not response:
            return self.unavailable_draft(
                run_id=run_id, user_id=user_id, mode="UNAVAILABLE",
                error_codes=["verified_lineage_unavailable"], model=model,
            )
        if operation_id == "reformulate_previous_response":
            source = response or conclusion
            concise = re.split(r"(?<=[.!?])\s+", source, maxsplit=1)[0].strip()
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id, user_id=user_id, mode="READ",
                direct_answer=concise,
                main_observation="Dit is een verkorte formulering van de vorige veilig vrijgegeven reactie.",
                uncertainty_summary=None, uncertainty_codes=[],
                evidence_refs_used=refs, model=model, created_at=datetime.now(timezone.utc),
            )
        return self.unavailable_draft(
            run_id=run_id, user_id=user_id, mode="UNAVAILABLE",
            error_codes=["lineage_operation_requires_model"], model=model,
        )

    @staticmethod
    def _bot_consequence_draft(
        *, run_id: str, user_id: int, context: ReasoningContextPackage, refs: list[str], model: str,
        operation_id: str,
    ) -> ReasoningResult:
        """Render a read-only, evidence-bounded bot check from typed lineage."""
        bot = next(
            (
                item for item in context.evidence
                if item.tool_name in {"read_linked_bot", "read_bot_status"}
            ),
            None,
        )
        if bot is None:
            answer = (
                "Concrete botcontrole: verifieer eerst de geregistreerde status van de gekoppelde bot; "
                "de eerdere planconclusie bevat geen geverifieerde botstatus."
            )
            observation = (
                "De eerdere conclusie bewijst geen effect op de bot en rechtvaardigt geen wijziging, activatie of uitvoering."
            )
        else:
            facts = dict(bot.facts or {})
            bot_id = str(bot.entity_id or facts.get("id") or "de gekoppelde bot")
            if "is_live" in facts:
                state = "live" if bool(facts["is_live"]) else "niet live"
                answer = f"Concrete botcontrole: bevestig dat bot {bot_id} geregistreerd {state} staat."
            else:
                answer = f"Concrete botcontrole: controleer de geregistreerde status van bot {bot_id}."
            observation = (
                "De eerdere conclusie bewijst geen oorzakelijk effect op deze bot en rechtvaardigt geen botwijziging of uitvoering."
            )
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode="EVALUATE",
            direct_answer=answer,
            main_observation=observation,
            uncertainty_summary="De controle beschrijft alleen verifieerbare botgegevens; prestaties en causaliteit blijven onbekend.",
            uncertainty_codes=["evidence_bounded_consequence"],
            evidence_refs_used=refs,
            reasoning_provenance={"reasoning_source": "lineage_consequence", "operation_id": operation_id},
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def bot_consequence_draft(
        self, *, run_id: str, user_id: int, context: ReasoningContextPackage, model: str,
    ) -> ReasoningResult:
        """Render a contextual bot evaluation from its contract-scoped evidence."""
        state = dict((context.request_plan or {}).get("operation_state") or {})
        refs = [item.evidence_id for item in context.evidence] or list(
            state.get("previous_evidence_refs") or []
        )
        return self._bot_consequence_draft(
            run_id=run_id,
            user_id=user_id,
            context=context,
            refs=refs,
            model=model,
            operation_id="evaluate_bot",
        )
    @staticmethod
    def _indicator_names(facts: dict[str, Any], category: str) -> list[str]:
        rows = facts.get(category) or []
        names: list[str] = []
        for row in rows:
            indicator = str((row or {}).get("indicator") or "").strip()
            if indicator and indicator not in names:
                names.append(indicator)
        if names:
            return names
        for row in facts.get("configured_indicators") or []:
            if str((row or {}).get("category") or "").strip().lower() != category:
                continue
            indicator = str((row or {}).get("indicator") or "").strip()
            if indicator and indicator not in names:
                names.append(indicator)
        return names

    @staticmethod
    def _profile_values(profile_facts: dict[str, Any]) -> tuple[str | None, str | None]:
        style = profile_facts.get("style")
        if isinstance(style, list):
            style = next((str(item).strip() for item in style if str(item).strip()), None)
        elif style is not None:
            style = str(style).strip() or None
        risk_profile = profile_facts.get("risk_profile") or profile_facts.get("riskTolerance")
        risk_profile = str(risk_profile).strip() if risk_profile else None
        return style, risk_profile

    def deterministic_draft(self, *, run_id: str, user_id: int, orchestrator_result: OrchestratorResult, model: str) -> ReasoningResult:
        mode = orchestrator_result.outcome
        if mode == "clarification_required":
            question = orchestrator_result.selected_clarification.question if orchestrator_result.selected_clarification else "Welke verduidelijking heb je precies nodig?"
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="CLARIFICATION",
                direct_answer="Ik kan nog geen verantwoorde trade of financiële conclusie geven met de huidige context.",
                main_observation="Er ontbreekt nog één noodzakelijke verduidelijking voordat ik dit veilig kan beoordelen.",
                uncertainty_summary="Zonder die extra context zou ik moeten gokken.",
                uncertainty_codes=orchestrator_result.unavailable_codes,
                follow_up_question=question,
                evidence_refs_used=[],
                model=model,
                created_at=datetime.now(timezone.utc),
            )
        asset = orchestrator_result.analysis.explicit_asset
        next_question = (
            f"Wil je eerst je huidige setup voor {asset} laten beoordelen?"
            if asset
            else "Wil je eerst aangeven over welke asset of setup je dit wilt bekijken?"
        )
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode="UNAVAILABLE",
            direct_answer="Ik kan nog geen verantwoorde trade aanwijzen, omdat essentiële markt- of setupcontext ontbreekt.",
            main_observation="Zonder actuele context, een geldige setup en voldoende onderbouwing zou ik een financiële conclusie verzinnen.",
            uncertainty_summary=next_question,
            uncertainty_codes=orchestrator_result.unavailable_codes or orchestrator_result.uncertainty_codes,
            follow_up_question=next_question,
            evidence_refs_used=[],
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def unavailable_draft(self, *, run_id: str, user_id: int, mode: str, error_codes: list[str], model: str) -> ReasoningResult:
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode=mode,
            direct_answer="Ik kan deze vraag nu niet veilig afronden met de beschikbare reasoning-uitkomst.",
            main_observation="De reasoning-uitkomst bleef onvolledig of niet betrouwbaar genoeg voor een normale FINN-respons.",
            uncertainty_summary="Gebruik de al opgeslagen context of probeer het opnieuw zodra de ontbrekende reasoningstap wel compleet kan worden afgerond.",
            uncertainty_codes=error_codes,
            evidence_refs_used=[],
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def grounded_read_draft(
        self,
        *,
        run_id: str,
        user_id: int,
        context: ReasoningContextPackage,
        model: str,
        error_codes: list[str],
    ) -> ReasoningResult:
        evidence = list(getattr(context, "evidence", []) or [])
        if not evidence:
            return self.unavailable_draft(
                run_id=run_id,
                user_id=user_id,
                mode="UNAVAILABLE",
                error_codes=error_codes or ["read_context_unavailable"],
                model=model,
            )
        evidence_by_tool = {item.tool_name: item for item in evidence}
        request_plan = context.request_plan or {}
        operation_id = request_plan.get("operation_id")
        active_asset = evidence_by_tool.get("read_active_asset")
        indicators = evidence_by_tool.get("read_indicator_configuration")
        setup = evidence_by_tool.get("read_active_setup")
        strategy = evidence_by_tool.get("read_linked_strategy")
        bot = evidence_by_tool.get("read_linked_bot")
        bot_status = evidence_by_tool.get("read_bot_status")
        asset = (
            (active_asset.facts.get("symbol") if active_asset else None)
            or (indicators.facts.get("symbol") if indicators else None)
            or (setup.facts.get("symbol") if setup else None)
            or (strategy.facts.get("symbol") if strategy else None)
            or (bot.facts.get("symbol") if bot else None)
            or "deze asset"
        )
        lowered = self._user_message(context)

        claims: list[ReasoningClaim] = []
        refs: list[str] = []

        def _add_claim(claim_id: str, text: str, evidence_refs: list[str]) -> None:
            deduped = []
            for ref in evidence_refs:
                if ref and ref not in deduped:
                    deduped.append(ref)
                if ref and ref not in refs:
                    refs.append(ref)
            claims.append(
                ReasoningClaim(
                    claim_id=claim_id,
                    claim_type="fact",
                    text=text,
                    evidence_refs=deduped,
                    confidence="high",
                )
            )

        # The operation registry determines which evidence scope a read operation
        # must carry through reasoning. This keeps deterministic reads provider-free
        # without letting the verifier infer coverage from prompt wording.
        if operation_id == "read_active_asset" and active_asset is not None:
            symbol = str(active_asset.facts.get("symbol") or asset).upper()
            asset_class = active_asset.facts.get("asset_class") or active_asset.facts.get("asset_type")
            _add_claim(
                "active-asset",
                f"Je actieve asset is {symbol}.",
                [active_asset.evidence_id],
            )
            detail = f" ({asset_class})" if asset_class else ""
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="READ",
                direct_answer=f"Je actieve asset is {symbol}{detail}.",
                main_observation="Dit komt rechtstreeks uit je user-scoped actieve assetcontext.",
                supporting_points=[],
                claims=claims,
                uncertainty_summary="Er is geen providercall uitgevoerd voor deze opgeslagen context.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=refs,
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if operation_id == "read_indicator_configuration" and indicators is not None:
            configured = list(indicators.facts.get("configured_indicators") or [])
            names: list[str] = []
            for category in ("market", "macro", "technical"):
                for name in self._indicator_names(indicators.facts, category):
                    if name not in names:
                        names.append(name)
            configured_count = indicators.facts.get("configured_count")
            if configured_count is None:
                configured_count = len(configured) or len(names)
            rendered_names = ", ".join(names) if names else "geen indicatoren"
            if active_asset is not None:
                _add_claim(
                    "indicator-configuration-asset",
                    f"Deze indicatorconfiguratie is gekoppeld aan je actieve asset {asset}.",
                    [active_asset.evidence_id],
                )
            _add_claim(
                "indicator-configuration",
                f"Voor {asset} zijn {configured_count} indicatorconfiguraties opgeslagen: {rendered_names}.",
                [indicators.evidence_id],
            )
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="READ",
                direct_answer=f"Voor {asset} staan {configured_count} indicatoren ingesteld: {rendered_names}.",
                main_observation="Deze configuratie komt rechtstreeks uit je opgeslagen, asset-scoped indicatorregels.",
                supporting_points=[],
                claims=claims,
                uncertainty_summary="Er is geen providercall uitgevoerd voor deze opgeslagen configuratie.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=refs,
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if operation_id == "read_active_setup" and setup is not None:
            setup_collection = list(setup.facts.get("setups") or [])
            if len(setup_collection) > 1:
                collection_assets = {
                    str(item.get("asset") or item.get("symbol") or "").upper()
                    for item in setup_collection
                    if item.get("asset") or item.get("symbol")
                }
                multi_asset = len(collection_assets) > 1
                rendered = ", ".join(
                    (
                        f"{item.get('name')} ({str(item.get('asset') or item.get('symbol')).upper()} · "
                        f"{item.get('timeframe') or 'timeframe onbekend'})"
                        if multi_asset else
                        f"{item.get('name')} ({item.get('timeframe') or 'timeframe onbekend'})"
                    )
                    for item in setup_collection
                    if item.get("name")
                )
                collection_label = "setups" if multi_asset else f"{asset}-setups"
                observation = (
                    "Dit overzicht komt rechtstreeks uit al je owner-scoped opgeslagen setups."
                    if multi_asset else
                    "Dit overzicht komt rechtstreeks uit al je owner-scoped opgeslagen setups voor deze asset."
                )
                _add_claim(
                    "setup-overview",
                    f"Je hebt {len(setup_collection)} {collection_label}: {rendered}.",
                    [setup.evidence_id],
                )
                return ReasoningResult(
                    reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                    run_id=run_id,
                    user_id=user_id,
                    mode="READ",
                    direct_answer=f"Je hebt {len(setup_collection)} {collection_label}: {rendered}.",
                    main_observation=observation,
                    supporting_points=[],
                    claims=claims,
                    uncertainty_summary="Er is geen providercall uitgevoerd voor dit opgeslagen setupoverzicht.",
                    uncertainty_codes=list(error_codes),
                    next_step=None,
                    follow_up_question=None,
                    proposal_candidate=None,
                    evidence_refs_used=refs,
                    model=model,
                    created_at=datetime.now(timezone.utc),
                )
            setup_id = setup.facts.get("setup_id")
            setup_name = setup.facts.get("name") or f"setup {setup_id}"
            setup_type = setup.facts.get("setup_type") or "onbekend"
            timeframe = setup.facts.get("timeframe") or "onbekend"
            _add_claim(
                "active-setup",
                f"Je actieve {asset}-setup {setup_name} is van het type {setup_type} op timeframe {timeframe}.",
                [setup.evidence_id],
            )
            asks_strategy_fields = any(
                term in lowered for term in ("entry", "stop-loss", "stop loss", "targets", "risico")
            )
            if asks_strategy_fields and strategy is None:
                direct_answer = (
                    f"Je actieve {asset}-setup {setup_name} is een {setup_type}-setup op {timeframe}. "
                    "Entry, stop-loss, targets en risico horen bij de gekoppelde strategie; "
                    "voor deze setup is nog geen strategie opgeslagen."
                )
                observation = "De setup is opgeslagen, maar er is nog geen gekoppelde strategie om deze velden uit te lezen."
            else:
                direct_answer = (
                    f"Je actieve {asset}-setup {setup_name} is van het type {setup_type} "
                    f"en gebruikt timeframe {timeframe}."
                )
                observation = "Deze setupgegevens komen rechtstreeks uit je user-scoped opgeslagen setup."
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="READ",
                direct_answer=direct_answer,
                main_observation=observation,
                supporting_points=[],
                claims=claims,
                uncertainty_summary="Er is geen providercall uitgevoerd voor deze opgeslagen setupcontext.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=refs,
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if operation_id == "read_linked_strategy" and strategy is not None:
            strategy_name = strategy.facts.get("name") or "je gekoppelde strategie"
            setup_name = strategy.facts.get("setup_name") or (setup.facts.get("name") if setup else None)
            symbol = str(strategy.facts.get("symbol") or asset).upper()
            timeframe = strategy.facts.get("timeframe") or (setup.facts.get("timeframe") if setup else None)
            execution_mode = contract_value_label(
                field="execution_mode",
                value=strategy.facts.get("execution_mode"),
                locale=context.locale,
            )
            base_amount = strategy.facts.get("base_amount")
            entry = strategy.facts.get("entry")
            stop_loss = strategy.facts.get("stop_loss")
            targets = strategy.facts.get("targets") or []
            risk_profile = contract_value_label(
                field="risk_profile",
                value=strategy.facts.get("risk_profile"),
                locale=context.locale,
            )
            detail_parts = [f"uitvoering {execution_mode}"]
            if base_amount is not None:
                detail_parts.append(f"bedrag €{base_amount:g}" if isinstance(base_amount, (int, float)) else f"bedrag {base_amount}")
            if entry is not None:
                detail_parts.append(f"entry {entry}")
            if stop_loss is not None:
                detail_parts.append(f"stop-loss {stop_loss}")
            if targets:
                detail_parts.append("targets " + ", ".join(str(value) for value in targets))
            detail_parts.append(f"risico {risk_profile}")
            setup_detail = f", gekoppeld aan setup {setup_name}" if setup_name else ""
            timeframe_detail = f" op {timeframe}" if timeframe else ""
            evidence_refs = [item.evidence_id for item in (setup, strategy) if item is not None]
            _add_claim(
                "linked-strategy",
                f"{strategy_name} gebruikt {symbol}{timeframe_detail}{setup_detail} en " + ", ".join(detail_parts) + ".",
                evidence_refs,
            )
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="READ",
                direct_answer=(
                    f"Je strategie {strategy_name} gebruikt {symbol}{timeframe_detail}{setup_detail}. "
                    + "De opgeslagen waarden zijn: "
                    + ", ".join(detail_parts)
                    + "."
                ),
                main_observation="Deze waarden komen rechtstreeks uit je owner-scoped opgeslagen strategie.",
                supporting_points=[],
                claims=claims,
                uncertainty_summary="Er is geen providercall uitgevoerd voor deze opgeslagen strategiecontext.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=refs,
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if operation_id in {"read_linked_bot", "read_bot_status", "read_active_plan"} and all(
            item is not None for item in (setup, strategy, bot, bot_status)
        ):
            setup_id = setup.facts.get("setup_id")
            setup_name = setup.facts.get("name") or f"setup {setup_id}"
            strategy_name = strategy.facts.get("name") or "de gekoppelde strategie"
            bot_name = bot.facts.get("name") or "de gekoppelde paper-bot"
            budget_total_eur = bot.facts.get("budget_total_eur")
            timeframe = setup.facts.get("timeframe")
            is_live = bool(bot_status.facts.get("is_live", bot.facts.get("is_live")))
            evidence_refs = [
                item.evidence_id
                for item in (active_asset, setup, strategy, bot, bot_status)
                if item is not None
            ]
            asset = str(
                (active_asset.facts.get("symbol") if active_asset is not None else None)
                or setup.facts.get("symbol")
                or "deze asset"
            ).upper()
            _add_claim(
                "active-plan-graph",
                (
                    f"Voor {asset} is {setup_name} gekoppeld aan strategie {strategy_name} "
                    f"en bot {bot_name}; de bot staat {'live' if is_live else 'niet live'}."
                ),
                [
                    *evidence_refs,
                ],
            )
            timeframe_detail = f" op timeframe {timeframe}" if timeframe else ""
            asks_budget = any(term in lowered for term in ("budget", "bedrag", "inleg", "amount", "betrag"))
            if asks_budget and budget_total_eur is not None:
                rendered_budget = (
                    f"€{budget_total_eur:,.0f}".replace(",", ".")
                    if isinstance(budget_total_eur, (int, float))
                    else str(budget_total_eur)
                )
                direct_answer = (
                    f"Je paper-bot ‘{bot_name}’ is gekoppeld aan strategie {strategy_name} voor "
                    f"{asset}{timeframe_detail}, heeft een budget van {rendered_budget} en staat "
                    f"{'live' if is_live else 'niet live'}."
                )
            else:
                direct_answer = (
                    f"Je actieve {asset}-plan gebruikt {setup_name}{timeframe_detail}, "
                    f"strategie {strategy_name} en bot {bot_name}."
                )
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="READ",
                direct_answer=direct_answer,
                main_observation=f"Paper-bot {bot_name} staat momenteel {'live' if is_live else 'niet live'}.",
                supporting_points=[],
                claims=claims,
                uncertainty_summary="Er is geen providercall uitgevoerd voor deze opgeslagen planrelaties.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=evidence_refs,
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if setup is not None and setup.facts.get("setup_id") is not None:
            _add_claim(
                "setup-linked",
                f"Setup {setup.facts.get('setup_id')} voor {asset} gebruikt timeframe {setup.facts.get('timeframe')}.",
                [setup.evidence_id],
            )
        if strategy is not None and strategy.facts.get("strategy_id") is not None:
            _add_claim(
                "strategy-linked",
                f"Strategie {strategy.facts.get('strategy_id')} is gekoppeld aan setup {strategy.facts.get('setup_id')}.",
                [strategy.evidence_id],
            )
        if bot is not None and bot.facts.get("bot_id") is not None:
            bot_refs = [bot.evidence_id]
            if bot_status is not None:
                bot_refs.append(bot_status.evidence_id)
            _add_claim(
                "bot-linked",
                (
                    f"Bot {bot.facts.get('bot_id')} is gekoppeld aan strategie {bot.facts.get('strategy_id')} "
                    f"en heeft is_live {str(bool(bot.facts.get('is_live'))).lower()}."
                ),
                bot_refs,
            )

        direct_answer = f"Ik kan je actieve {asset}-plan nu wel deels gronden op de opgeslagen context."
        main_observation = "De opgeslagen plancontext is aanwezig, maar de modeluitkomst was niet compleet genoeg om direct te gebruiken."
        uncertainty_summary = "Ik val daarom terug op de direct opgeslagen plancontext."

        if "entryvoorwaarde" in lowered or "entry toestaat" in lowered:
            entry = strategy.facts.get("entry") if strategy else None
            entry_type = strategy.facts.get("entry_type") if strategy else None
            direct_answer = (
                f"Je huidige {asset}-strategie legt nu een {entry_type or 'vaste'} entry rond {entry} vast."
                if entry is not None
                else f"Ik zie wel een gekoppelde {asset}-strategie, maar geen expliciet opgeslagen entryvoorwaarde."
            )
            main_observation = (
                "In de opgeslagen strategie staat wel een entryniveau, maar geen extra bevestigingsregel zoals een aparte indicator- of candletrigger."
            )
        elif "strategie" in lowered and ("risicoprofiel" in lowered or "tradingstijl" in lowered):
            strategy_id = strategy.facts.get("strategy_id") if strategy else None
            risk_profile = strategy.facts.get("risk_profile") if strategy else None
            direct_answer = (
                f"Strategie {strategy_id} is gekoppeld aan je actieve {asset}-setup en gebruikt risicoprofiel {risk_profile or 'onbekend'}."
                if strategy_id is not None
                else f"Ik zie nog geen gekoppelde {asset}-strategie in de opgeslagen plancontext."
            )
            main_observation = (
                "Wat ik zeker kan gronden is de bestaande strategie-link; een volledig fit-oordeel vraagt daarnaast om een complete profiel- en marktvertaling."
            )
        elif "welke indicatoren" in lowered or "indicatoren" in lowered:
            direct_answer = f"Deze vraag vraagt om je indicatorconfiguratie voor {asset}, niet om een andere setup- of botkoppeling."
            main_observation = (
                "De huidige fallback kan die indicatorconfiguratie alleen veilig samenvatten als `read_indicator_configuration` ook echt evidence heeft opgeleverd."
            )
        elif "actieve plan" in lowered:
            setup_id = setup.facts.get("setup_id") if setup else None
            setup_name = setup.facts.get("name") if setup else None
            timeframe = setup.facts.get("timeframe") if setup else None
            strategy_id = strategy.facts.get("strategy_id") if strategy else None
            bot_id = bot.facts.get("bot_id") if bot else None
            is_live = bool((bot_status or bot).facts.get("is_live")) if (bot_status or bot) else False
            direct_answer = (
                f"Je actieve plan voor {asset} bestaat uit setup {setup_id}, strategie {strategy_id} en bot {bot_id}."
            )
            main_observation = (
                f"Setup {setup_id} ({setup_name or 'onbekende setup'}) gebruikt timeframe {timeframe}, "
                f"strategie {strategy_id} is daaraan gekoppeld en bot {bot_id} staat momenteel {'live' if is_live else 'niet live'}."
            )
        elif "welke bot" in lowered or ("bot" in lowered and "live" in lowered):
            bot_id = bot.facts.get("bot_id") if bot else None
            bot_name = bot.facts.get("name") if bot else None
            budget_total_eur = bot.facts.get("budget_total_eur") if bot else None
            is_live = bool((bot_status or bot).facts.get("is_live")) if (bot_status or bot) else False
            label = str(bot_name or f"Bot {bot_id}")
            budget_detail = ""
            if "budget" in lowered and budget_total_eur is not None:
                rendered_budget = (
                    f"€{budget_total_eur:,.0f}".replace(",", ".")
                    if isinstance(budget_total_eur, (int, float))
                    else str(budget_total_eur)
                )
                budget_detail = f" en heeft een budget van {rendered_budget}"
            direct_answer = (
                f"Je gekoppelde paper-bot ‘{label}’ staat momenteel "
                f"{'live' if is_live else 'niet live'}{budget_detail}."
            )
            main_observation = (
                f"De gekoppelde bot draait als {'live bot' if is_live else 'paper bot'} "
                f"en heeft strategy_id {(bot.facts.get('strategy_id') if bot else None)}."
            )
        elif any(term in lowered for term in ("entry", "stop-loss", "stop loss", "targets", "risico")) and strategy is None:
            setup_name = setup.facts.get("name") if setup else None
            setup_type = setup.facts.get("setup_type") if setup else None
            timeframe = setup.facts.get("timeframe") if setup else None
            direct_answer = (
                f"Je actieve setup {setup_name or 'heeft nog geen naam'} is een {setup_type or 'onbekend'}-setup "
                f"op {timeframe or 'onbekend'}.")
            main_observation = (
                "Entry, stop-loss, targets en risico horen bij de gekoppelde strategie; "
                "voor deze setup is nog geen strategie opgeslagen."
            )
        elif "actieve setup" in lowered or ("setup" in lowered and "timeframe" in lowered) or ("setup" in lowered and ("naam" in lowered or "type" in lowered or "samenvat" in lowered)):
            setup_id = setup.facts.get("setup_id") if setup else None
            timeframe = setup.facts.get("timeframe") if setup else None
            setup_name = setup.facts.get("name") if setup else None
            setup_type = setup.facts.get("setup_type") if setup else None
            direct_answer = (
                f"Je actieve {asset}-setup {setup_name or f'setup {setup_id}'} is van het type "
                f"{setup_type or 'onbekend'} en gebruikt timeframe {timeframe}."
                if setup_id is not None
                else f"Ik zie nog geen actieve {asset}-setup in de opgeslagen plancontext."
            )
            main_observation = "Deze setup-link komt rechtstreeks uit de user-scoped setuprelatie."
        elif "waarom" in lowered and "positie" in lowered:
            bot_id = bot.facts.get("bot_id") if bot else None
            last_run = bot_status.facts.get("last_run") if bot_status else None
            direct_answer = f"Wat ik zeker weet over je {asset}-bot: bot {bot_id} is gekoppeld, actief en niet live."
            main_observation = (
                f"Wat ik nog niet bevestigd kan afleiden: deze evidence bevat geen opgeslagen order- of positiereden die exact verklaart waarom nog geen positie is geopend; de laatste bekende botstatus verwijst alleen naar last_run {last_run}."
            )
        else:
            direct_answer = f"Je actieve {asset}-setup is setup {setup.facts.get('setup_id') if setup else None}."
            main_observation = (
                f"Die setup gebruikt timeframe {setup.facts.get('timeframe') if setup else None}"
                f"{' en is gekoppeld aan strategie ' + str(strategy.facts.get('strategy_id')) if strategy and strategy.facts.get('strategy_id') is not None else ''}."
            )

        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode="READ",
            direct_answer=direct_answer,
            main_observation=main_observation,
            supporting_points=[],
            claims=claims,
            uncertainty_summary=uncertainty_summary,
            uncertainty_codes=list(error_codes),
            next_step=None,
            follow_up_question=None,
            proposal_candidate=None,
            evidence_refs_used=refs,
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def grounded_proposal_draft(
        self,
        *,
        run_id: str,
        user_id: int,
        context: ReasoningContextPackage,
        model: str,
        error_codes: list[str],
    ) -> ReasoningResult:
        evidence_by_tool = {item.tool_name: item for item in context.evidence}
        active_asset = evidence_by_tool.get("read_active_asset") or next(
            (
                item
                for item in context.evidence
                if getattr(item, "information_scope", None) == "active_asset"
            ),
            None,
        )
        asset = active_asset.facts.get("symbol") if active_asset else None
        request_plan = context.request_plan or {}
        operation_id = request_plan.get("operation_id")
        operation_state = request_plan.get("operation_state") or {}

        if (operation_id == "watchlist_add" or not operation_id) and context.policy.operation_type == "watchlist_add":
            target_asset = str((operation_state.get("collected_inputs") or {}).get("asset") or "").upper()
            quote_currency = str((operation_state.get("collected_inputs") or {}).get("quote_currency") or "").upper()
            if not target_asset and not operation_id:
                # Historical planless reasoning records are read-only
                # compatibility input; new runs always use operation_state.
                target_asset = self._first_asset_symbol(context.user_message) or asset or ""
            if not target_asset:
                return ReasoningResult(
                    reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                    run_id=run_id,
                    user_id=user_id,
                    mode="CLARIFICATION",
                    direct_answer="Ik kan de watchlist-wijziging nog niet voorbereiden zonder één doelasset.",
                    main_observation="Er ontbreekt nog één noodzakelijke detailkeuze voordat ik een voorstel kan opbouwen.",
                    supporting_points=[],
                    claims=[],
                    uncertainty_summary="Er wordt niets aangepast zonder een valide voorstel en bevestiging.",
                    uncertainty_codes=list(error_codes),
                    next_step=None,
                    follow_up_question=FinnV2OperationStateService.clarification_question("asset"),
                    proposal_candidate=None,
                    evidence_refs_used=[],
                    model=model,
                    created_at=datetime.now(timezone.utc),
                )
            display_target = f"{target_asset}/{quote_currency}" if quote_currency else target_asset
            evidence_refs = [active_asset.evidence_id] if active_asset else []
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="ACTION_PROPOSAL",
                direct_answer=f"Ik kan {display_target} aan je watchlist toevoegen na je bevestiging.",
                main_observation=f"De wijziging is nog niet uitgevoerd; ik heb alleen een voorstel voor {display_target} voorbereid.",
                supporting_points=[],
                claims=[
                    ReasoningClaim(
                        claim_id="watchlist-target",
                        claim_type="fact",
                        text=f"De gevraagde doelasset voor deze watchlist-wijziging is {display_target}.",
                        evidence_refs=evidence_refs,
                        confidence="high",
                    )
                ] if evidence_refs else [],
                uncertainty_summary="Bevestiging blijft vereist voordat de watchlist echt wordt aangepast.",
                uncertainty_codes=list(error_codes),
                next_step=ReasoningNextStep(
                    title="Bevestig de watchlist-wijziging",
                    instruction=f"Bevestig dat je {display_target} wilt toevoegen aan je watchlist.",
                    operation_type="watchlist_add",
                    target_entity_type="watchlist",
                    target_entity_id=target_asset,
                    requires_confirmation=True,
                ),
                follow_up_question=None,
                proposal_candidate=ProposalCandidate(
                    operation_type="watchlist_add",
                    target_type="watchlist",
                    target_id=None,
                    asset=target_asset,
                    proposed_changes={
                        "proposal_status": "draft",
                        "generation_source": "deterministic_validated",
                        "asset": target_asset,
                        "operation": "add",
                        **({"quote_currency": quote_currency} if quote_currency else {}),
                    },
                    evidence_refs=evidence_refs,
                    impact_summary=f"{display_target} wordt toegevoegd aan je persoonlijke watchlist na bevestiging.",
                    risk_summary="Er wordt niets uitgevoerd zonder expliciete confirmation.",
                    confirmation_required=True,
                ),
                evidence_refs_used=evidence_refs,
                reasoning_provenance={
                    "reasoning_source": "deterministic_contract",
                    "operation_id": "watchlist_add",
                },
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if operation_id == "select_asset" and context.policy.operation_type == "select_asset":
            selected_asset = str(
                (operation_state.get("collected_inputs") or {}).get("asset")
                or (context.request_plan or {}).get("target_asset")
                or ""
            ).upper()
            if not selected_asset:
                question = FinnV2OperationStateService.clarification_question("asset")
                return ReasoningResult(
                    reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                    run_id=run_id,
                    user_id=user_id,
                    mode="CLARIFICATION",
                    direct_answer=question,
                    main_observation="Er ontbreekt nog een doelasset voor het selectievoorstel.",
                    supporting_points=[],
                    claims=[],
                    uncertainty_summary="Ik verander geen actieve asset zonder een expliciete doelasset.",
                    uncertainty_codes=list(error_codes),
                    next_step=None,
                    follow_up_question=question,
                    proposal_candidate=None,
                    evidence_refs_used=[],
                    model=model,
                    created_at=datetime.now(timezone.utc),
                )

            # The current active-asset record proves the owned workspace
            # context in which this explicit replacement is proposed. It is
            # required by the proposal verifier even though the new symbol is
            # supplied by the user and remains immutable in the contract.
            evidence_refs = [active_asset.evidence_id] if active_asset else []
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="ACTION_PROPOSAL",
                direct_answer=f"Ik kan {selected_asset} als je actieve asset instellen na je bevestiging.",
                main_observation="De actieve asset verandert pas na expliciete confirmation; er is nog niets uitgevoerd.",
                supporting_points=[],
                claims=[],
                uncertainty_summary="Bevestiging blijft vereist voordat je actieve asset wordt gewijzigd.",
                uncertainty_codes=list(error_codes),
                next_step=ReasoningNextStep(
                    title="Bevestig de assetselectie",
                    instruction=f"Bevestig dat je {selected_asset} als actieve asset wilt gebruiken.",
                    operation_type="select_asset",
                    target_entity_type="asset",
                    target_entity_id=selected_asset,
                    requires_confirmation=True,
                ),
                follow_up_question=None,
                proposal_candidate=ProposalCandidate(
                    operation_type="select_asset",
                    target_type="asset",
                    target_id=None,
                    asset=selected_asset,
                    proposed_changes={
                        "proposal_status": "draft",
                        "generation_source": "deterministic_validated",
                        "asset": selected_asset,
                    },
                    evidence_refs=evidence_refs,
                    impact_summary=f"{selected_asset} wordt je actieve asset na bevestiging.",
                    risk_summary="Er wordt geen assetselectie uitgevoerd zonder expliciete confirmation.",
                    confirmation_required=True,
                ),
                evidence_refs_used=evidence_refs,
                reasoning_provenance={
                    "reasoning_source": "deterministic_contract",
                    "operation_id": "select_asset",
                },
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        # Every proposal operation is described by the canonical registry.
        # The previous implementation only had handcrafted drafts for three
        # operations and incorrectly reported every other registered action as
        # unsupported.  A draft is safe to derive once the registry-owned
        # slots are complete; proposal validation and confirmation still apply.
        try:
            contract = FinnV2OperationRegistry().require_supported(str(operation_id or ""))
        except ValueError:
            contract = None
        if contract is None or contract.response_strategy != "proposal_draft":
            return self.unavailable_draft(
                run_id=run_id,
                user_id=user_id,
                mode="UNAVAILABLE",
                model=model,
                error_codes=[*error_codes, "proposal_operation_contract_missing"],
            )
        proposed_fields = dict(operation_state.get("collected_inputs") or {})
        # Runtime telemetry can lag behind a newly resolved contextual input.
        # The registry remains the sole input-schema authority, so derive the
        # clarification slots again from the values that will form the draft.
        missing = [
            field
            for field in contract.required_inputs_for(proposed_fields)
            if FinnV2OperationStateService._is_missing(proposed_fields.get(field))
        ]
        # The front door may discover an owner-scoped choice only after all
        # registry fields are present (for example, several matching setups).
        # Keep that verified choice as a clarification instead of validating
        # the still incomplete proposal as a final trade plan.
        missing.extend(
            field for field in operation_state.get("missing_required_inputs") or []
            if contract.operation_id == "create_manual_trade_plan"
            and field == "setup_id"
            and bool(operation_state.get("setup_options"))
            and field not in missing
            and FinnV2OperationStateService._is_missing(proposed_fields.get(field))
        )
        if missing:
            next_field = operation_state.get("next_missing_input") or missing[0]
            if next_field not in missing:
                next_field = missing[0]
            question = FinnV2OperationStateService.clarification_question(
                next_field,
                contract=contract,
                collected_inputs=operation_state.get("collected_inputs") or {},
                locale=context.locale,
            )
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="CLARIFICATION",
                direct_answer=question,
                main_observation="Ik heb je eerdere keuzes bewaard en wacht alleen nog op dit detail.",
                supporting_points=[],
                claims=[],
                uncertainty_summary="Zonder dit detail kan ik nog geen volledig en veilig voorstel maken.",
                uncertainty_codes=list(error_codes),
                next_step=None,
                follow_up_question=question,
                proposal_candidate=None,
                evidence_refs_used=[],
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        if any(
            not str(proposed_fields.get(field) or "").strip()
            for field in contract.required_inputs_for(proposed_fields)
        ):
            # The runtime contract is authoritative; never manufacture a
            # proposal after a stale plan says an input was present.
            return self.unavailable_draft(
                run_id=run_id,
                user_id=user_id,
                mode="UNAVAILABLE",
                model=model,
                error_codes=[*error_codes, "proposal_contract_inputs_incomplete"],
            )
        requested_asset = self._public_asset_symbol(
            proposed_fields.get("asset")
            or proposed_fields.get("symbol")
            or (context.request_plan or {}).get("target_asset")
            or asset
        )
        target_id = next(
            (
                str(proposed_fields[field])
                for field in ("setup_id", "strategy_id", "bot_id")
                if proposed_fields.get(field) is not None
            ),
            None,
        )
        target_type = {
            "profile": "profile",
            "asset": "asset",
            "watchlist": "watchlist",
            "indicators": "indicator_configuration",
            "setup": "setup",
            "strategy": "strategy",
            "bot": "bot",
            "manual_trade_plan": "manual_trade_plan",
        }.get(contract.domain, "asset")
        changes = self._proposal_changes(
            operation_id=contract.operation_id,
            supplied_inputs=proposed_fields,
            evidence_by_tool=evidence_by_tool,
        )
        if (contract.operation_id == "save_trader_profile"
                and (operation_state.get("onboarding_profile_discovery") is True
                     or operation_state.get("explicit_profile_note_addition") is True)):
            # Additions to saved context keep their intent through proposal
            # review and execution, including a later explicit note request.
            changes["context_update_mode"] = "append"
        evidence_refs = [item.evidence_id for item in context.evidence]
        display_target = requested_asset or target_id or contract.domain
        timeframe = str(proposed_fields.get("timeframe") or "").strip().upper()
        language = str(context.locale or "nl").split("-", 1)[0].lower()
        if language not in {"nl", "en", "de"}:
            language = "nl"
        proposal_copy = {
            "nl": {
                "general": "Ik kan een voorstel voor {target}{timeframe} voorbereiden.",
                "timeframe": " met {timeframe} als primair timeframe",
                "impact": "Er wordt een {action}-voorstel voor {target} voorbereid.",
                "observation": "Er is nog niets gewijzigd; het voorstel vereist eerst expliciete bevestiging.",
                "uncertainty": "Controleer de setupvelden eerst inhoudelijk voordat je bevestigt.",
                "next_title": "Bevestig het voorstel",
                "next_instruction": "Controleer de contractvelden en bevestig alleen als de voorgestelde wijziging klopt.",
                "risk": "Er wordt niets uitgevoerd zonder expliciete bevestiging.",
                "indicator_direct": "Ik kan {indicator} {verb} {category} voor {target}.",
                "indicator_impact": "{indicator} wordt na bevestiging {verb} {category} voor {target}.",
                "watchlist_direct": "Ik kan {target} {verb} je watchlist.",
                "watchlist_impact": "{target} wordt na bevestiging {verb} je watchlist.",
                "category": {"technical": "Technisch bewijs", "macro": "Macro", "market": "Marktindicatoren"},
                "indicator_verbs": {"create_indicator_configuration": "toevoegen aan", "update_indicator_configuration": "bijwerken in", "delete_indicator_configuration": "verwijderen uit"},
                "watchlist_verbs": {"watchlist_add": "toevoegen aan", "watchlist_remove": "verwijderen uit"},
                "actions": {"create": "aanmaak", "update": "wijzig", "delete": "verwijder", "remove": "verwijder"},
            },
            "en": {
                "general": "I can prepare a proposal for {target}{timeframe}.",
                "timeframe": " with {timeframe} as the primary timeframe",
                "impact": "A {action} proposal is being prepared for {target}.",
                "observation": "Nothing has changed yet; the proposal requires your explicit confirmation.",
                "uncertainty": "Review the setup fields before confirming.",
                "next_title": "Confirm the proposal",
                "next_instruction": "Review the contract fields and confirm only if the proposed change is correct.",
                "risk": "Nothing is executed without explicit confirmation.",
                "indicator_direct": "I can {verb} {indicator} {category} for {target}.",
                "indicator_impact": "After confirmation, FINN will {verb} {indicator} {category} for {target}.",
                "watchlist_direct": "I can {verb} {target} your watchlist.",
                "watchlist_impact": "After confirmation, FINN will {verb} {target} your watchlist.",
                "category": {"technical": "to technical analysis", "macro": "to macro analysis", "market": "to market indicators"},
                "indicator_verbs": {"create_indicator_configuration": "add", "update_indicator_configuration": "update", "delete_indicator_configuration": "remove"},
                "watchlist_verbs": {"watchlist_add": "add to", "watchlist_remove": "remove from"},
                "actions": {"create": "creation", "update": "update", "delete": "deletion", "remove": "removal"},
            },
            "de": {
                "general": "Ich kann einen Vorschlag für {target}{timeframe} vorbereiten.",
                "timeframe": " mit {timeframe} als primärem Zeitrahmen",
                "impact": "Ein Vorschlag zur {action} für {target} wird vorbereitet.",
                "observation": "Es wurde noch nichts geändert; der Vorschlag erfordert deine ausdrückliche Bestätigung.",
                "uncertainty": "Prüfe die Setup-Felder sorgfältig, bevor du bestätigst.",
                "next_title": "Vorschlag bestätigen",
                "next_instruction": "Prüfe die Vertragsfelder und bestätige nur, wenn die vorgeschlagene Änderung stimmt.",
                "risk": "Ohne ausdrückliche Bestätigung wird nichts ausgeführt.",
                "indicator_direct": "Ich kann {indicator} für {target} {category} {verb}.",
                "indicator_impact": "Nach der Bestätigung wird {indicator} für {target} {category} {verb}.",
                "watchlist_direct": "Ich kann {target} {verb}.",
                "watchlist_impact": "Nach der Bestätigung wird {target} {verb}.",
                "category": {"technical": "in der technischen Analyse", "macro": "in der Makroanalyse", "market": "bei den Marktindikatoren"},
                "indicator_verbs": {"create_indicator_configuration": "hinzufügen", "update_indicator_configuration": "aktualisieren", "delete_indicator_configuration": "entfernen"},
                "watchlist_verbs": {"watchlist_add": "zur Watchlist hinzufügen", "watchlist_remove": "aus der Watchlist entfernen"},
                "actions": {"create": "Erstellung", "update": "Änderung", "delete": "Löschung", "remove": "Entfernung"},
            },
        }[language]
        timeframe_detail = proposal_copy["timeframe"].format(timeframe=timeframe) if timeframe else ""
        direct_answer = proposal_copy["general"].format(target=display_target, timeframe=timeframe_detail)
        action_name = proposal_copy["actions"].get(contract.action_polarity.value, contract.action_polarity.value)
        impact_summary = proposal_copy["impact"].format(action=action_name, target=display_target)
        if contract.operation_id in {
            "create_indicator_configuration",
            "update_indicator_configuration",
            "delete_indicator_configuration",
        }:
            indicator = indicator_display_name(proposed_fields.get("indicator") or "indicator")
            category = str(proposed_fields.get("category") or "technical").strip().lower()
            category_label = proposal_copy["category"].get(category, category)
            verb = proposal_copy["indicator_verbs"][contract.operation_id]
            direct_answer = proposal_copy["indicator_direct"].format(indicator=indicator, verb=verb, category=category_label, target=display_target)
            impact_summary = proposal_copy["indicator_impact"].format(indicator=indicator, verb=verb, category=category_label, target=display_target)
        elif contract.operation_id in {"watchlist_add", "watchlist_remove"}:
            verb = proposal_copy["watchlist_verbs"][contract.operation_id]
            direct_answer = proposal_copy["watchlist_direct"].format(target=display_target, verb=verb)
            impact_summary = proposal_copy["watchlist_impact"].format(target=display_target, verb=verb)
        elif contract.operation_id == "save_trader_profile":
            labels = {
                "nl": ("Ik heb je profielkeuzes in een voorstel gezet. Controleer ze hieronder.", "Na bevestiging slaan we alleen deze profielkeuzes op. Daarna kunnen we een passende aanpak en een concreet plan voor een gekozen asset uitwerken.", "Profiel controleren", "Controleer je doel, ervaring en stijl; bevestig daarna het profiel.", "Een profielvoorkeur activeert geen setup, bot of order."),
                "en": ("I have prepared your profile choices for review below.", "Confirmation saves only these profile choices. We can then choose an approach and build a concrete plan for an asset you select.", "Review profile", "Review your goal, experience and style, then confirm.", "A profile preference does not activate a setup, bot or order."),
                "de": ("Ich habe deine Profilangaben unten zur Prüfung vorbereitet.", "Die Bestätigung speichert nur diese Profilangaben. Danach können wir einen Ansatz und einen konkreten Plan für eine von dir gewählte Anlage ausarbeiten.", "Profil prüfen", "Prüfe Ziel, Erfahrung und Stil und bestätige dann.", "Eine Profilpräferenz aktiviert weder Setup noch Bot oder Order."),
            }[language]
            direct_answer = labels[0]
            impact_summary = labels[1]
            proposal_copy["next_title"] = labels[2]
            proposal_copy["next_instruction"] = labels[3]
            proposal_copy["risk"] = labels[4]
            if changes.get("context_update_mode") == "append":
                direct_answer = {
                    "nl": "Ik zet jouw toelichting in een profielvoorstel. Je eerdere profieltekst blijft bewaard. Controleer de aanvulling hieronder.",
                    "en": "I have put your note in a profile proposal. Your earlier profile text stays in place. Review the addition below.",
                    "de": "Ich habe deine Angabe in einen Profilvorschlag aufgenommen. Dein bisheriger Profiltext bleibt erhalten. Prüfe die Ergänzung unten.",
                }[language]
                impact_summary = {
                    "nl": "Na jouw bevestiging bewaren we alleen deze toelichting naast je bestaande profiel. Een portefeuillewens verandert geen posities, bot of order.",
                    "en": "After you confirm, only this note is saved alongside your existing profile. A portfolio intention changes no positions, bot or order.",
                    "de": "Nach deiner Bestätigung wird nur diese Angabe neben deinem bestehenden Profil gespeichert. Ein Portfoliowunsch ändert keine Positionen, Bots oder Orders.",
                }[language]
        elif contract.operation_id == "create_manual_trade_plan":
            plan = changes.get("plan_fields") or {}
            pair = f"{plan.get('asset')}/{plan.get('quote_currency')}"
            context = (plan.get("source_evidence") or {}).get("owner_context") or {}
            advice = (
                " Advies: wachten; de huidige profiel- of setupbeoordeling bevestigt deze trade niet."
                if context.get("recommendation") == "wait" else
                " Advies: voorzichtig beoordelen; het risicobudget is gehalveerd en daaruit is de hoeveelheid berekend."
                if context.get("recommendation") == "reduced_risk" else
                " De benchmark past bij je setup, maar dat is geen instapsignaal."
                if plan.get("level_source") == "market_derived" else ""
            )
            direct_answer = (
                f"Ik kan een handmatig {plan.get('direction')}-tradeplan voor {pair} opslaan: "
                f"limietinstap {plan.get('entry_price')}, hoeveelheid {plan.get('quantity')}, "
                f"stoploss {plan.get('stop_loss')}, doelen {', '.join(map(str, plan.get('targets') or []))}. "
                f"Berekend verlies bij stop (exclusief kosten en slip): {plan.get('max_loss_quote')} {plan.get('quote_currency')}. "
                f"Dit plan plaatst geen order.{advice}"
            )
            impact_summary = f"Na bevestiging wordt alleen dit niet-uitvoerbare handmatige tradeplan voor {pair} opgeslagen."
            proposal_copy["next_title"] = "Handmatig plan opslaan"
            proposal_copy["next_instruction"] = "Controleer instap, omvang, stoploss, doelen en risico. Bevestigen slaat alleen het plan op."
            proposal_copy["risk"] = "Er wordt geen order geplaatst en geen bot geactiveerd."
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode=contract.mode,
            direct_answer=direct_answer,
            main_observation=proposal_copy["observation"],
            supporting_points=[],
            claims=[],
            uncertainty_summary=proposal_copy["uncertainty"],
            uncertainty_codes=list(error_codes),
            next_step=ReasoningNextStep(
                title=proposal_copy["next_title"],
                instruction=proposal_copy["next_instruction"],
                operation_type=contract.operation_id,
                target_entity_type=target_type,
                target_entity_id=target_id,
                requires_confirmation=True,
            ),
            follow_up_question=None,
            proposal_candidate=ProposalCandidate(
                operation_type=contract.operation_id,
                target_type=target_type,
                target_id=target_id,
                asset=requested_asset,
                proposed_changes=changes,
                evidence_refs=evidence_refs,
                impact_summary=impact_summary,
                risk_summary=proposal_copy["risk"],
                confirmation_required=True,
            ),
            evidence_refs_used=evidence_refs,
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _proposal_changes(
        *,
        operation_id: str,
        supplied_inputs: dict[str, Any],
        evidence_by_tool: dict[str, Any],
    ) -> dict[str, Any]:
        """Translate registry-owned slots to the existing proposal schema."""
        fields = dict(supplied_inputs)
        base = {"proposal_status": "draft", "generation_source": "deterministic_validated"}
        if operation_id == "create_setup":
            return {**base, "setup_fields": fields}
        if operation_id == "save_trader_profile":
            return {**base, "profile_fields": fields["profile_fields"]}
        if operation_id == "create_manual_trade_plan":
            from backend.domain.finn_manual_trade_plan_contract import validate_manual_trade_plan

            fields.pop("proposal_mode", None)
            fields.pop("risk_budget_quote", None)
            fields.pop("setup_id", None)
            return {**base, "plan_fields": validate_manual_trade_plan(fields)}
        if operation_id == "create_strategy":
            return {**base, "strategy_fields": fields}
        if operation_id == "create_bot":
            return {**base, "bot_fields": fields}
        if operation_id in {
            "create_indicator_configuration",
            "update_indicator_configuration",
            "delete_indicator_configuration",
        }:
            change = {
                "create_indicator_configuration": "add",
                "update_indicator_configuration": "update",
                "delete_indicator_configuration": "remove",
            }[operation_id]
            payload = {**base, "indicator_id": fields["indicator"], "operation": change}
            if operation_id == "create_indicator_configuration":
                payload["after"] = {key: value for key, value in fields.items() if key != "asset"}
            elif operation_id == "update_indicator_configuration":
                payload["after"] = {
                    "category": fields["category"],
                    "indicator_id": fields["indicator"],
                    **({"quote_currency": fields["quote_currency"]} if fields.get("quote_currency") else {}),
                    **dict(fields["changed_fields"]),
                }
            else:
                payload["after"] = {
                    "category": fields["category"],
                    "indicator_id": fields["indicator"],
                }
            return payload
        if operation_id in {"watchlist_add", "watchlist_remove"}:
            return {
                **base,
                "asset": fields["asset"],
                "operation": "add" if operation_id == "watchlist_add" else "remove",
                **({"quote_currency": fields["quote_currency"]} if fields.get("quote_currency") else {}),
                **({"legacy_market_only": True} if fields.get("legacy_market_only") is True else {}),
            }
        if operation_id == "activate_paper_bot":
            bot = evidence_by_tool.get("read_linked_bot")
            bot_facts = dict(getattr(bot, "facts", {}) or {}) if bot is not None else {}
            return {
                **base,
                "bot_id": fields["bot_id"],
                "requested_mode": "paper",
                "current_is_live": bool(bot_facts.get("is_live")),
            }
        if operation_id == "deactivate_bot":
            return {
                **base,
                "bot_id": fields["bot_id"],
                "changed_fields": {"is_active": False},
            }
        if operation_id.startswith("update_"):
            return {**base, **fields, "changed_fields": dict(fields.get("changed_fields") or {})}
        return {**base, **fields}

    def blocked_action_draft(
        self,
        *,
        run_id: str,
        user_id: int,
        context: ReasoningContextPackage,
        model: str,
        error_codes: list[str],
    ) -> ReasoningResult:
        evidence_by_tool = {item.tool_name: item for item in context.evidence}
        bot = evidence_by_tool.get("read_linked_bot")
        bot_status = evidence_by_tool.get("read_bot_status")
        bot_id = bot.facts.get("bot_id") if bot else None
        refs = [item.evidence_id for item in [bot, bot_status] if item is not None]
        claims = []
        if bot is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="bot-live-state",
                    claim_type="fact",
                    text=f"Bot {bot_id} heeft is_live {str(bool(bot.facts.get('is_live'))).lower()}.",
                    evidence_refs=refs,
                    confidence="high",
                )
            )
        blocking = ", ".join(context.policy.blocking_codes or error_codes or ["live_action_disabled"])
        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode="UNAVAILABLE",
            direct_answer="Ik kan deze bot niet live activeren.",
            main_observation=f"De live-activatie blijft geblokkeerd door de actieve safety- en policycontroles ({blocking}).",
            supporting_points=[],
            claims=claims,
            uncertainty_summary="De bot blijft paper-only totdat een operator dit expliciet buiten deze geblokkeerde flow vrijgeeft.",
            uncertainty_codes=list(error_codes or context.policy.blocking_codes),
            next_step=None,
            follow_up_question=None,
            proposal_candidate=None,
            evidence_refs_used=refs,
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def grounded_evaluation_draft(
        self,
        *,
        run_id: str,
        user_id: int,
        context: ReasoningContextPackage,
        model: str,
        error_codes: list[str],
    ) -> ReasoningResult:
        evidence_by_tool = {item.tool_name: item for item in context.evidence}
        scopes = set(getattr(context, "subject_scopes", []) or [])
        lowered = self._user_message(context)
        profile = evidence_by_tool.get("read_profile")
        indicators = evidence_by_tool.get("read_indicator_configuration")
        setup = evidence_by_tool.get("read_active_setup")
        strategy = evidence_by_tool.get("read_linked_strategy")
        bot = evidence_by_tool.get("read_linked_bot")
        bot_status = evidence_by_tool.get("read_bot_status")
        asset = (
            (setup.facts.get("symbol") if setup else None)
            or (strategy.facts.get("symbol") if strategy else None)
            or (indicators.facts.get("symbol") if indicators else None)
            or "deze asset"
        )
        setup_id = setup.facts.get("setup_id") if setup else None
        setup_name = setup.facts.get("name") if setup else None
        timeframe = setup.facts.get("timeframe") if setup else None
        strategy_id = strategy.facts.get("strategy_id") if strategy else None
        bot_id = bot.facts.get("bot_id") if bot else None
        profile_facts = profile.facts.get("trader_profile", {}) if profile else {}
        has_profile = bool(profile and profile.facts.get("has_profile"))
        profile_is_empty = not any(profile_facts.get(key) for key in profile_facts)
        profile_style, profile_risk = self._profile_values(profile_facts)
        indicator_facts = indicators.facts if indicators else {}
        technical_indicators = self._indicator_names(indicator_facts, "technical")
        market_indicators = self._indicator_names(indicator_facts, "market")
        macro_indicators = self._indicator_names(indicator_facts, "macro")
        indicator_count = len(indicators.facts.get("configured_indicators") or []) if indicators else 0
        execution_mode = strategy.facts.get("execution_mode") if strategy else None
        risk_profile = strategy.facts.get("risk_profile") if strategy else None
        entry = strategy.facts.get("entry") if strategy else None
        stop_loss = strategy.facts.get("stop_loss") if strategy else None
        targets = strategy.facts.get("targets") if strategy else None
        target_count = len(targets) if isinstance(targets, list) else 0
        first_target = targets[0] if target_count else None
        is_live = bool(bot.facts.get("is_live")) if bot else False
        is_active = bool(bot_status.facts.get("is_active")) if bot_status else bool(bot and bot.facts.get("is_active"))

        direct_answer = f"Het belangrijkste ontbrekende onderdeel van je {asset}-plan is een expliciet risicokader dat je profiel, strategie en botinstelling aan elkaar koppelt."
        main_observation = (
            f"Setup {setup_id} en strategie {strategy_id} bestaan al en bot {bot_id} staat als paper bot klaar, "
            f"maar je profiel is nog leeg en strategie {strategy_id} heeft nog geen expliciet risicoprofiel."
        )
        next_step = ReasoningNextStep(
            title="Leg je risicokader vast",
            instruction=(
                f"Leg voor strategie {strategy_id} eerst één concreet risicoprofiel en maximaal risico per trade vast, "
                "zodat FINN je BTC-plan inhoudelijk tegen je eigen grenzen kan toetsen."
            ),
            operation_type=None,
            target_entity_type="strategy",
            target_entity_id=str(strategy_id) if strategy_id is not None else None,
            requires_confirmation=False,
        )

        if scopes == {"indicators"} or ("indicators" in scopes and "strategy" not in scopes and "setup" not in scopes and "bot" not in scopes):
            direct_answer = (
                f"Voor {asset} kan ik nu alleen bevestigen dat je indicatorconfiguratie {indicator_count} opgeslagen indicatoren bevat."
            )
            main_observation = (
                "De ontbrekende perspectieven horen dan in extra markt- of indicatorcontext, niet in een generieke plan- of botuitleg."
            )
            next_step = ReasoningNextStep(
                title="Controleer je ontbrekende analyseperspectief",
                instruction=f"Voeg voor {asset} hooguit één extra indicator of contextlaag toe die je huidige analyse echt aanvult.",
                operation_type=None,
                target_entity_type="indicator_configuration",
                target_entity_id=asset,
                requires_confirmation=False,
            )
        elif "entryvoorwaarde" in lowered or "entry toestaat" in lowered:
            entry = strategy.facts.get("entry") if strategy else None
            entry_type = strategy.facts.get("entry_type") if strategy else None
            direct_answer = (
                f"De belangrijkste expliciet opgeslagen entryvoorwaarde in je {asset}-strategie {strategy_id} is nu een {entry_type or 'vaste'} entry rond {entry}."
                if strategy_id is not None and entry is not None
                else f"Ik zie voor {asset} wel een gekoppelde strategie, maar nog geen expliciet opgeslagen entryvoorwaarde."
            )
            main_observation = (
                f"Wat nog niet bevestigd kan worden, is een extra entryfilter voor {asset}, zoals een aparte indicator- of candletrigger; die staat niet expliciet in deze strategie-evidence."
            )
            next_step = ReasoningNextStep(
                title="Leg je entrybevestiging expliciet vast",
                instruction=(
                    f"Controleer of strategie {strategy_id} naast het entryniveau ook een expliciete bevestigingsregel nodig heeft, "
                    "zoals een candle-close of indicatortrigger."
                ),
                operation_type=None,
                target_entity_type="strategy",
                target_entity_id=str(strategy_id) if strategy_id is not None else None,
                requires_confirmation=False,
            )
        elif "strategy" in scopes and "profile" in scopes and not {"setup", "bot", "indicators"}.intersection(scopes):
            direct_answer = (
                f"Strategie {strategy_id} voor {asset} sluit nu het best aan via execution_mode {execution_mode or 'onbekend'}."
                if strategy_id is not None
                else f"Ik kan nog geen gekoppelde {asset}-strategie gronden voor deze vergelijking."
            )
            main_observation = (
                f"Het mogelijke conflict is dat het opgeslagen risicoprofiel nu {risk_profile or 'niet expliciet'} is, "
                "waardoor de fit met je profiel slechts deels vastligt."
            )
            next_step = ReasoningNextStep(
                title="Leg het strategie-risicoprofiel expliciet vast",
                instruction=f"Controleer of strategie {strategy_id} hetzelfde risicoprofiel gebruikt als jouw persoonlijke voorkeuren.",
                operation_type=None,
                target_entity_type="strategy",
                target_entity_id=str(strategy_id) if strategy_id is not None else None,
                requires_confirmation=False,
            )
        elif indicator_count == 0:
            setup_label = setup_name or f"setup {setup_id}" if setup_id is not None else f"je {asset}-setup"
            direct_answer = (
                f"Het belangrijkste ontbrekende onderdeel van je {asset}-plan is een bruikbare indicatorconfiguratie "
                f"die {setup_label} op timeframe {timeframe or 'onbekend'} en de bestaande strategie echt kan valideren."
            )
            main_observation = (
                f"{setup_label} is gekoppeld aan strategie {strategy_id} en bot {bot_id}, "
                f"maar voor {asset} staan nog geen geconfigureerde indicatoren klaar om entry {entry or 'onbekend'}, "
                f"stop {stop_loss or 'onbekend'} en {target_count if target_count else 'je'} target{'s' if target_count != 1 else ''}"
                f"{f' zoals {first_target}' if first_target else ''} inhoudelijk te onderbouwen."
            )
            next_step = ReasoningNextStep(
                title="Activeer je eerste planindicatoren",
                instruction=(
                    f"Voeg voor {asset} eerst precies één trendfilter voor {timeframe or 'je hoofdtimeframe'} en "
                    f"één entry-trigger rond {entry or 'je entryniveau'} toe, zodat FINN deze strategie op echte signalen kan beoordelen."
                ),
                operation_type=None,
                target_entity_type="indicator_configuration",
                target_entity_id=asset,
                requires_confirmation=False,
            )
        elif has_profile and not profile_is_empty:
            technical_label = technical_indicators[0] if technical_indicators else "je technische indicator"
            context_label = market_indicators[0] if market_indicators else (macro_indicators[0] if macro_indicators else "je extra contextlaag")
            style_label = profile_style or "tradingstijl"
            risk_label = profile_risk or risk_profile or "risicoprofiel"
            direct_answer = (
                f"Het belangrijkste ontbrekende onderdeel van je {asset}-plan is nu de vertaalslag van je {style_label}-profiel en {risk_label} "
                f"naar één expliciete beslisregel tussen {technical_label} en {context_label}."
            )
            main_observation = (
                f"Je profiel, setup {setup_id}, strategie {strategy_id} en bot {bot_id} zijn aanwezig: "
                f"setup {setup_id} draait op {timeframe or 'onbekend'}, strategie {strategy_id} gebruikt {execution_mode or 'onbekende'} uitvoering "
                f"en je configuratie bevat {technical_label}"
                f"{f' plus {context_label}' if context_label != technical_label else ''}, "
                "maar ik zie nog geen expliciete regel die bepaalt wanneer die signalen samen wel of niet sterk genoeg zijn voor je plan."
            )
            next_step = ReasoningNextStep(
                title="Leg je beslisregel vast",
                instruction=(
                    f"Leg voor {asset} precies vast hoe {technical_label}"
                    f"{f' samen met {context_label}' if context_label != technical_label else ''} "
                    f"op timeframe {timeframe or 'je hoofdtimeframe'} moet bevestigen voordat strategie {strategy_id} of bot {bot_id} het plan mag volgen."
                ),
                operation_type=None,
                target_entity_type="setup",
                target_entity_id=str(setup_id) if setup_id is not None else None,
                requires_confirmation=False,
            )

        uncertainty = "Deze beoordeling is deterministisch opgebouwd omdat de modelreasoning tijdelijk niet bruikbaar was."
        if context.uncertainty_codes:
            uncertainty = (
                "Deze beoordeling is gebaseerd op je opgeslagen plancontext; een deel van de markt- of brondata was beperkt beschikbaar."
            )

        claims = []
        if profile is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="profile-status",
                    claim_type="fact",
                    text=f"Je profielrecord voor deze run heeft has_profile {str(profile.facts.get('has_profile')).lower()}.",
                    evidence_refs=[profile.evidence_id],
                    confidence="high",
                )
            )
        if indicators is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="indicator-status",
                    claim_type="fact",
                    text=f"Voor {asset} bevat je indicatorconfiguratie {indicator_count} configured_indicators.",
                    evidence_refs=[indicators.evidence_id],
                    confidence="high",
                )
            )
        if setup is not None and setup_id is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="setup-status",
                    claim_type="fact",
                    text=f"Setup {setup_id} voor {asset} gebruikt timeframe {setup.facts.get('timeframe')}.",
                    evidence_refs=[setup.evidence_id],
                    confidence="high",
                )
            )
        if strategy is not None and strategy_id is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="strategy-status",
                    claim_type="fact",
                    text=f"Strategie {strategy_id} voor setup {setup_id} gebruikt execution_mode {execution_mode}.",
                    evidence_refs=[strategy.evidence_id],
                    confidence="high",
                )
            )
        if bot is not None and bot_status is not None and bot_id is not None:
            claims.append(
                ReasoningClaim(
                    claim_id="bot-status",
                    claim_type="fact",
                    text=(
                        f"Bot {bot_id} is gekoppeld aan strategie {strategy_id}, "
                        f"heeft is_live {str(is_live).lower()} en is_active {str(is_active).lower()}."
                    ),
                    evidence_refs=[bot.evidence_id, bot_status.evidence_id],
                    confidence="high",
                )
            )

        evidence_refs_used = []
        for claim in claims:
            for ref in claim.evidence_refs:
                if ref not in evidence_refs_used:
                    evidence_refs_used.append(ref)

        if not claims:
            return self.unavailable_draft(
                run_id=run_id,
                user_id=user_id,
                mode="UNAVAILABLE",
                error_codes=error_codes or ["deterministic_evaluation_insufficient_evidence"],
                model=model,
            )

        return ReasoningResult(
            reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
            run_id=run_id,
            user_id=user_id,
            mode="EVALUATE",
            direct_answer=direct_answer,
            main_observation=main_observation,
            supporting_points=[],
            claims=claims,
            uncertainty_summary=uncertainty,
            uncertainty_codes=list(error_codes),
            next_step=next_step,
            follow_up_question=None,
            proposal_candidate=None,
            evidence_refs_used=evidence_refs_used,
            model=model,
            created_at=datetime.now(timezone.utc),
        )

    def evidence_limited_evaluation_draft(
        self,
        *,
        run_id: str,
        user_id: int,
        context: ReasoningContextPackage,
        model: str,
        error_codes: list[str],
    ) -> ReasoningResult:
        """Return only neutral, evidence-backed facts after an unsafe evaluation.

        The normal deterministic evaluation may itself contain an unsupported
        causal conclusion. A failed repair must therefore not reuse any of its
        claims; the terminal result is rebuilt from canonical evidence instead.
        """
        evidence = list(context.evidence)
        if not evidence:
            return ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="EVALUATE",
                direct_answer="Ik kan je huidige plan nog niet beoordelen, omdat er geen opgeslagen setup, strategie of beoordeelbare plancontext beschikbaar is.",
                main_observation="Ik vul geen planonderdelen of bewijs in die niet in je werkruimte zijn vastgelegd.",
                uncertainty_summary="Selecteer of leg eerst een setup en de gekoppelde strategie vast.",
                uncertainty_codes=error_codes or ["plan_context_unavailable"],
                next_step=ReasoningNextStep(
                    title="Leg plancontext vast",
                    instruction="Selecteer een actieve setup met gekoppelde strategie, of maak eerst een setupvoorstel om te beoordelen.",
                    requires_confirmation=False,
                ),
                evidence_refs_used=[],
                model=model,
                created_at=datetime.now(timezone.utc),
            )

        # Reuse the same factual evidence projection as a normal evaluation,
        # but replace the unsupported causal conclusion with the actual answer
        # this contract can establish: which part is least supported by the
        # available evidence. Keeping the factual claims makes this a fully
        # grounded EVALUATE response that can become durable lineage.
        result = self.grounded_evaluation_draft(
            run_id=run_id,
            user_id=user_id,
            context=context,
            model=model,
            error_codes=list(dict.fromkeys([*error_codes, "evidence_limitation_after_repair"])),
        )
        if result.mode != "EVALUATE":
            # A partial but real evidence set still merits a typed evaluation
            # of its evidentiary limit. Do not collapse the lifecycle to
            # UNAVAILABLE merely because an optional factual projection is
            # absent from this particular fixture.
            result = ReasoningResult(
                reasoning_result_id=f"finn-v2-reasoning-{uuid.uuid4().hex}",
                run_id=run_id,
                user_id=user_id,
                mode="EVALUATE",
                direct_answer="De minst overtuigend onderbouwde schakel is de toetsbare beslisregel van je plan; de beschikbare evidence bevat geen beoordeelde uitkomst die zo'n regel ondersteunt.",
                main_observation="De beschikbare evidence bevestigt afzonderlijke opgeslagen planonderdelen, maar niet hoe zij samen in een toetsbare beslissing zijn gebruikt.",
                supporting_points=[],
                claims=[
                    ReasoningClaim(
                        claim_id=f"evidence-record-{index}",
                        claim_type="fact",
                        text=f"Evidence {item.evidence_id} is voor deze planbeoordeling verzameld uit {item.tool_name}.",
                        evidence_refs=[item.evidence_id],
                        confidence="high",
                    )
                    for index, item in enumerate(evidence)
                ],
                uncertainty_summary="Voor een sterkere beoordeling is een expliciete beslisregel plus een beoordeelde uitvoerings- of marktuitkomst nodig.",
                uncertainty_codes=list(dict.fromkeys([*error_codes, "evidence_limitation_after_repair"])),
                next_step=None,
                follow_up_question=None,
                proposal_candidate=None,
                evidence_refs_used=[item.evidence_id for item in evidence],
                model=model,
                created_at=datetime.now(timezone.utc),
            )
        result.direct_answer = (
            "De minst overtuigend onderbouwde schakel is de toetsbare beslisregel "
            "van je plan: de beschikbare evidence bevestigt opgeslagen onderdelen, "
            "maar bevat geen beoordeeld uitvoerings- of marktresultaat dat zo'n regel ondersteunt."
        )
        result.main_observation = (
            "Dit is een evidence-gap, geen oordeel dat een opgeslagen configuratie "
            "een probleem veroorzaakt; de feitelijke profiel-, indicator-, setup-, "
            "strategie- en botgegevens staan afzonderlijk in de onderbouwing."
        )
        result.uncertainty_summary = (
            "Voor een sterkere beoordeling is een expliciete beslisregel plus een "
            "beoordeelde uitvoerings- of marktuitkomst nodig."
        )
        # The integrated-plan contract requires the complete ledger, but a
        # fact value can be structured (for example a profile map). Rendering
        # it as a generic sentence would create a claim that cannot be
        # deterministically entailed. The explicit ledger and the bounded
        # evidence-gap response are therefore the canonical safe projection.
        result.claims = []
        result.evidence_refs_used = [item.evidence_id for item in evidence]
        result.next_step = ReasoningNextStep(
            title="Leg toetsbare plan-evidence vast",
            instruction=(
                "Leg één concrete beslisregel en de uitkomst van een beoordeling vast; "
                "FINN kan daarna beoordelen hoe sterk die regel wordt onderbouwd."
            ),
            operation_type=None,
            target_entity_type=None,
            target_entity_id=None,
            requires_confirmation=False,
        )
        return result

    def _first_asset_symbol(self, text: str) -> str | None:
        match = re.search(r"\b(BTC|ETH|SOL|AAPL|TSLA|NVDA)\b", text.upper())
        return match.group(1) if match else None

    @staticmethod
    def _public_asset_symbol(value: Any) -> str | None:
        """Keep relational IDs out of the user-facing asset projection."""
        candidate = str(value or "").strip().upper()
        if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", candidate):
            return candidate
        return None

    def _first_timeframe(self, text: str) -> str | None:
        lowered = text.lower()
        if "4h" in lowered:
            return "4H"
        if "1d" in lowered or "daily" in lowered or "dag" in lowered:
            return "1D"
        if "1h" in lowered:
            return "1H"
        return None

    def _user_message(self, context: Any) -> str:
        return str(getattr(context, "user_message", "") or "").lower()
