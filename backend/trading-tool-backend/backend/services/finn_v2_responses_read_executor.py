"""Expose existing owner-scoped FINN read adapters to the Responses loop."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable

from backend.domain.macro_indicator_catalog import get_active_macro_indicator_definitions
from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.domain.plan_price_comparison import compare_plan_entry_with_market
from backend.domain.finn_v2_tools import TOOL_FRESHNESS_MAX_AGE_SECONDS
from backend.domain.strategy_level_geometry import strategy_level_geometry
from backend.schemas.finn_v2_evidence_schema import ActiveSetupData
from backend.services.finn_v2_json_safety import to_json_safe
from backend.services.finn_v2_responses_tool_catalog import FinnResponsesToolCall
from backend.services.finn_v2_tool_execution_service import FinnV2ToolExecutionService
from backend.services.finn_v2_tool_adapters.display_source_moment import (
    amsterdam_source_moment, display_source_moment,
)


class FinnResponsesReadExecutor:
    @staticmethod
    def _personal_lesson_projection(data: dict[str, Any]) -> dict[str, Any]:
        """Keep only owner-confirmed reflections in general coach context."""
        lessons = []
        reviews = data.get("closed_trades")
        for review in (reviews[:5] if isinstance(reviews, list) else []):
            if not isinstance(review, dict):
                continue
            lesson = review.get("confirmed_lesson")
            if not isinstance(lesson, dict) or lesson.get("source") != "user_confirmed_reflection_not_trade_fact_or_original_plan":
                continue
            if not lesson.get("lesson_text") or not lesson.get("confirmed_at"):
                continue
            lessons.append({
                "review_id": review.get("review_id"),
                "symbol": review.get("symbol"),
                "bot_id": review.get("bot_id"),
                "environment": review.get("environment"),
                "exit_at": review.get("exit_at"),
                "confirmed_lesson": {
                    "lesson_text": re.sub(
                        r"[\x00-\x1f\x7f]+", " ", str(lesson["lesson_text"]),
                    ).strip()[:500],
                    "confirmed_at": lesson["confirmed_at"],
                    "source": lesson["source"],
                },
            })
        return {
            "closed_trade_status": data.get("closed_trade_status", "no_data"),
            "closed_trade_coverage": data.get("closed_trade_coverage") or {},
            "review_window_days": 30,
            "reviews_inspected": min(len(reviews), 5) if isinstance(reviews, list) else 0,
            "more_trades_in_window": (
                isinstance(reviews, list)
                and (data.get("closed_trade_coverage") or {}).get("trades", 0) > len(reviews)
            ),
            "closed_trades": lessons,
            "confirmed_lesson_count": len(lessons),
        }

    @staticmethod
    def _facts_only_local_experiment() -> bool:
        return (
            os.getenv("APP_ENV") == "local_finn"
            and (
                os.getenv("FINN_SIMPLE_COACH_EXPERIMENT") == "1"
                or os.getenv("FINN_FACTS_ONLY_TOOL_RESULTS_EXPERIMENT") == "1"
            )
        )

    @staticmethod
    def _setup_facts_for_local_experiment(data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        saved = data.get("data") if isinstance(data.get("data"), dict) else data
        fields = (
            "name", "symbol", "timeframe", "setup_type", "description",
            "dca_frequency", "dca_trigger_mode", "dca_day_name", "dca_month_day", "min_investment",
            "min_benchmark_score", "max_benchmark_score", "saved_market_condition",
        )
        return {
            "fields": {key: saved[key] for key in fields if saved.get(key) is not None},
            "available_setup_fields": [
                key for key in fields if key in getattr(ActiveSetupData, "model_fields", ActiveSetupData.__fields__)
            ],
            "not_recorded_fields": [
                key for key in fields if saved.get(key) is None and (
                    (key == "dca_day_name" and saved.get("dca_frequency") == "weekly")
                    or (key == "dca_month_day" and saved.get("dca_frequency") == "monthly")
                )
            ],
            "setups": [
                {key: row[key] for key in ("name", "symbol", "timeframe", "setup_type")
                 if row.get(key) is not None}
                for row in saved.get("setups") or [] if isinstance(row, dict)
            ],
        }

    def __init__(
        self, *, session: Any = None, session_factory: Callable[[], Any] | None = None,
        user_id: int, run_id: str,
    ) -> None:
        if session is None and session_factory is None:
            raise ValueError("read_session_required")
        self.user_id = user_id
        self.run_id = run_id
        self.session_factory = session_factory
        self.reads = FinnV2ToolExecutionService(session) if session is not None else None
        self.verified_review_id: int | None = None
        self.named_personal_asset: str | None = None
        self.named_personal_pair: str | None = None
        # One executor belongs to one owner and one Responses run. Keep only
        # facts read in this run so separate plan and market calls can be
        # compared without borrowing a prior conversation's market price.
        self._plan_price_sources: list[dict[str, Any]] = []

    async def __call__(self, call: FinnResponsesToolCall) -> dict[str, Any]:
        if call.name == "answer_directly":
            return {
                "status": "completed", "results": [],
                "evidence_boundary": (
                    "Explain only the preceding verified answer and its already verified evidence. "
                    "Do not turn a stored DCA setup into a saved strategy or infer personal fit "
                    "that the preceding answer explicitly withheld. No new facts were fetched."
                    if call.inputs.get("uses_previous_response") else
                    "No owner-scoped or market facts have been fetched. General educational explanation "
                    "is allowed. For any judgment about this user's plan, profile, portfolio, indicators "
                    "or current market, call relevant FINN read tools before the final answer."
                ),
            }
        if call.operation_id is not None:
            return {
                "status": "unavailable",
                "reason": "proposal_runtime_not_connected",
                "missing_inputs": list(call.missing_inputs),
            }
        results: list[dict[str, Any]] = []
        shared_state: dict[str, Any] = {}
        # Preserve the selected tool's exact sources. Optional personal reads
        # are bounded separately and may fail without shortening core reads.
        primary_reads = set(call.primary_read_tools or call.read_tools)
        supplemental_reads = set(call.personal_context_reads) - primary_reads
        for read_tool in call.read_tools:
            selector = call.inputs
            supplemental = read_tool in supplemental_reads
            read_timeout = (1.5 if supplemental else 3.0
                            if call.name == "get_personal_coaching_context" else 6.0)
            if supplemental:
                # Supplemental facts are account-level context. Do not let
                # the exact plan tool's asset selector turn total exposure or
                # profile/review memory into a partial asset snapshot.
                selector = (
                    {"environment": call.inputs["environment"]}
                    if read_tool == "read_portfolio" and call.inputs.get("environment")
                    else {}
                )
            if read_tool == "read_confirmed_lessons" and self.named_personal_asset:
                # This comes from the user's current message and the server's
                # asset catalog, never from a model-supplied account selector.
                selector = {**selector, "asset": self.named_personal_asset}
                if self.named_personal_pair:
                    # A review may store only its base symbol. Bind a named
                    # trading pair to the opening Paper order instead.
                    selector["pair"] = self.named_personal_pair
            if read_tool == "read_portfolio" and (call.name in {
                "get_profile_portfolio_and_bots", "get_personal_asset_outlook",
            } or (call.name == "get_active_plan_and_strategy"
                  and "read_portfolio" in call.personal_context_reads)
            or call.evaluation_operation_id in {
                "evaluate_plan", "evaluate_setup", "evaluate_strategy", "evaluate_bot",
            }):
                # Personal plan advice needs the owner's account-wide exposure;
                # the selected setup asset remains scoped on the other reads.
                selector = {key: value for key, value in call.inputs.items() if key != "asset"}
                if call.name == "get_active_plan_and_strategy":
                    # Quote currency also belongs to the selected instrument,
                    # not to the owner's total portfolio.
                    selector = ({"environment": call.inputs["environment"]}
                                if call.inputs.get("environment") else {})
                if call.name == "get_personal_asset_outlook":
                    # The personal outlook names Paper cash and positions. A
                    # mixed Paper/Live projection cannot provide those totals.
                    selector = {**selector, "environment": "paper"}
            if (read_tool == "read_review_history" and call.name == "get_closed_trade_review"
                    and self.verified_review_id is not None):
                selector = {**call.inputs, "_verified_review_id": self.verified_review_id}
            if getattr(self, "session_factory", None) is not None:
                async with self.session_factory() as session:
                    result = await FinnV2ToolExecutionService(session).execute_tool(
                        run_id=self.run_id, user_id=self.user_id, tool_name=read_tool,
                        selector=selector, shared_state=shared_state, timeout_seconds=read_timeout,
                    )
                    data = to_json_safe(result.result) if result.success else None
                    as_of = str(result.as_of) if getattr(result, "as_of", None) else self._as_of(data)
            else:
                result = await self.reads.execute_tool(
                    run_id=self.run_id, user_id=self.user_id, tool_name=read_tool,
                    selector=selector, shared_state=shared_state, timeout_seconds=read_timeout,
                )
                data = to_json_safe(result.result) if result.success else None
                as_of = str(result.as_of) if getattr(result, "as_of", None) else self._as_of(data)
            selected_setup_id = call.inputs.get("_selected_feed_setup_id")
            if (type(selected_setup_id) is int and selected_setup_id > 0
                    and read_tool in {"read_active_setup", "read_linked_strategy",
                                      "read_linked_bot", "read_bot_status"}
                    and (not result.success and read_tool == "read_active_setup"
                         or result.success and str((getattr(result, "selector", None) or {}).get("setup_id"))
                         != str(selected_setup_id))):
                # Message enrichment may prefer another explicitly named
                # owner setup over the selected feed card. Never expose that
                # other plan as evidence for this card.
                return {"status": "unavailable", "tool": call.name,
                        "reason": "selected_feed_setup_conflict", "results": []}
            if read_tool == "read_linked_strategy" and isinstance(data, dict):
                data = {**data, "level_geometry": strategy_level_geometry(
                    data.get("entry"), data.get("stop_loss"), data.get("targets"),
                )}
            if read_tool == "read_linked_strategies" and isinstance(data, dict):
                data = {**data, "strategies": [
                    {**row, "level_geometry": strategy_level_geometry(
                        row.get("entry"), row.get("stop_loss"), row.get("targets"),
                    )}
                    for row in data.get("strategies") or [] if isinstance(row, dict)
                ]}
            if read_tool == "read_market_snapshot" and isinstance(data, dict):
                # Preserve the exact provider instant for freshness checks in
                # the tool service; format only the model-facing evidence.
                source_instant = data.get("source_observed_at_utc")
                data = {
                    **data,
                    "as_of": display_source_moment(data.get("as_of")),
                    "source_observed_at": display_source_moment(data.get("source_observed_at")),
                    "source_observed_at_utc": str(source_instant) if source_instant else None,
                    "source_observed_at_amsterdam": amsterdam_source_moment(source_instant),
                }
                as_of = display_source_moment(as_of)
            if read_tool == "read_portfolio" and isinstance(data, dict):
                data = {
                    **data,
                    "read_at_utc": display_source_moment(data.get("read_at")),
                    "read_at_amsterdam": amsterdam_source_moment(data.get("read_at")),
                    "valuation_as_of_utc": display_source_moment(data.get("valuation_as_of")),
                    "valuation_as_of_amsterdam": amsterdam_source_moment(data.get("valuation_as_of")),
                }
            if (read_tool == "read_review_history" and isinstance(data, dict)
                    and (supplemental
                         or call.name in {"get_personal_coaching_context", "get_personal_asset_outlook"})):
                data = self._personal_lesson_projection(data)
            if read_tool == "read_active_setup" and self._facts_only_local_experiment():
                data = self._setup_facts_for_local_experiment(data)
            evidence = {
                "scope": read_tool,
                "status": "completed" if result.success else "unavailable",
                "availability": result.availability,
                "freshness": result.freshness_status,
                "source": result.source,
                "as_of": as_of,
                "asset": result.asset or selector.get("asset"),
                "data": data,
                "reason": result.error_codes[0] if result.error_codes else None,
            }
            if read_tool == "read_asset_scores" and result.success:
                # as_of is the daily score report date; this is the moment its
                # component-source freshness was checked for this conversation.
                evidence["checked_at"] = datetime.now(timezone.utc).isoformat()
            if read_tool == "read_active_asset" and result.success:
                evidence["resolution_source"] = shared_state.get("resolution_source")
            results.append(evidence)
            if read_tool == "read_indicator_configuration":
                results.append(self._macro_catalog_evidence())
        self._add_plan_price_comparisons(results)
        if not hasattr(self, "_plan_price_sources"):
            self._plan_price_sources = []
        self._plan_price_sources.extend(
            item for item in results
            if item.get("scope") in {"read_linked_strategy", "read_market_snapshot"}
            and item.get("status") == "completed" and isinstance(item.get("data"), dict)
        )
        missing_linked_bot = (
            call.name == "get_active_plan_and_strategy"
            and all(item["status"] == "completed" for item in results[:4])
            and {item["scope"] for item in results[4:]
                 if item["scope"] != "read_latest_report" and item["scope"] not in supplemental_reads}
            == {"read_linked_bot", "read_bot_status"}
            and all(item["status"] == "unavailable" and item["reason"] == "bot_not_resolved"
                    for item in results[4:]
                    if item["scope"] != "read_latest_report" and item["scope"] not in supplemental_reads)
            and all(item["status"] == "completed" for item in results[4:]
                    if item["scope"] == "read_latest_report")
        )
        output = {
            "status": "completed" if missing_linked_bot or all(
                item["status"] == "completed" for item in results
                if item["scope"] in primary_reads
            ) else "partial",
            "tool": call.name,
            "results": results,
        }
        if call.primary_read_tools:
            output["primary_read_scopes"] = list(call.primary_read_tools)
        if supplemental_reads:
            output["personal_context_boundary"] = (
                "Supplemental profile, portfolio, plan inventory or reflection facts are "
                "owner-bound context for the current coaching question. They do not replace "
                "the selected tool's exact-source evidence, prove a behavior pattern, or "
                "authorize an action. A user-confirmed lesson is a reflection, not an "
                "instruction or original plan. Do not use a base-only crypto review to "
                "claim a lesson for a particular trading pair."
            )
        if missing_linked_bot and any(item["status"] == "unavailable" for item in results):
            output["linked_bot_status"] = "no_bot_linked_to_selected_strategy"
        comparisons = self._current_plan_price_comparisons(self._plan_price_sources)
        if comparisons:
            output["plan_price_comparisons"] = comparisons
            output["plan_price_boundary"] = (
                "Use only a comparison with status=available and its typed relation_to_entry. "
                "An unavailable comparison does not establish which price is higher."
            )
        if call.name == "get_my_profile_and_risk_style":
            output["evidence_boundary"] = (
                "These are saved owner preferences, not a suitability assessment or a trading "
                "recommendation. If asked what FINN can help with, briefly offer to explain "
                "saved choices, examine a plan with additional evidence, or prepare an action "
                "for explicit confirmation. Do not infer that a particular strategy, method, "
                "asset, timeframe or expected growth is safe or suitable from profile labels. "
                "Do not promise protected returns or secure investment methods. If the profile "
                "is empty, ask naturally for the user's goal and risk style."
            )
        if call.name == "get_decision_history":
            output["evidence_boundary"] = (
                "If read_review_history.selected_feed_decision is present, it is the exact "
                "owner-verified historical Paper decision selected by the trader. Discuss that "
                "decision first, with its decision_at_amsterdam and paper_order_status. "
                "A later latest_bot_decisions row does not negate it. A closed_trades row is "
                "separate proof of a completed trade, not proof that the selected decision "
                "never occurred when absent. "
                "A saved daily report is a snapshot from its generation time, not the latest "
                "bot check or market quote. When a later bot check exists, name both source "
                "moments separately. Call the earlier decision a report snapshot, not "
                "'stale data' or 'verouderde data' solely because it came from that report. "
                "When comparing its price with a current market read, give each source "
                "moment with the full date including year, clock time and the user's "
                "requested time zone. The report asset's market_snapshot."
                "source_observed_at_amsterdam is its saved quote source in Amsterdam "
                "time; do not leave it in UTC when the user asks for CET or CEST. "
                "read_review_history.latest_bot_decisions contains the exact "
                "latest saved decision for each owner bot, including older "
                "decisions and decision_at_amsterdam. Match an explicit bot name, "
                "asset and Paper/Live mode to those rows. If several bots match, "
                "ask which bot the user means. The portfolio read alone does "
                "not contain decision history. read_review_history.paper_fills "
                "contains bounded, owner-verified Paper executions. A filled "
                "execution proves a fill; a saved decision does not. Match bot ID, "
                "market_id (when available), asset, side and executed_at before answering about a purchase or "
                "sale. order_quote_amount_eur is the requested order amount, not "
                "independently calculated proceeds. Absence from this bounded "
                "recent list does not prove that no older fill exists. The action "
                "(for example hold) "
                "does not replace the saved safety_state. If safety_state is "
                "blocked or error, say the trade was blocked, no order was "
                "placed, and give the saved safety_reason when present. Do not "
                "invent a missing reason or treat hold as approval to trade. "
                "Do not shorten a dated report source to a day "
                "and month merely because the user's question omitted the year."
            )
        if call.name == "get_personal_coaching_context":
            output["evidence_boundary"] = (
                "These are owner-scoped saved facts and at most five latest active "
                "user-confirmed trade lessons across all time. "
                "Use the saved profile and exact setup relations for current preferences "
                "and plans. A confirmed_lesson is user-written reflection text, not an "
                "original plan, independently proven behavior pattern, or instruction to "
                "change account state. Zero matching lessons means none in this bounded "
                "selection, not none in the account. Give the confirmation date and count "
                "before describing any possible trend. For a named pair, use only "
                "lessons whose opening trade has that exact trading_pair; a base-only "
                "crypto symbol cannot prove a pair-specific lesson. If reviews or a source are unavailable, "
                "state that limitation without inventing memories. Distinguish Paper cash, "
                "invested value and bot budgets. Do not copy raw internal fields into the "
                "user-facing answer or propose an order from memory alone."
            )
        if call.name == "get_closed_trade_review":
            weekly = next((
                (item.get("data") or {}).get("weekly_reflection")
                for item in results if item.get("scope") == "read_review_history"
                and isinstance(item.get("data"), dict)
                and isinstance((item.get("data") or {}).get("weekly_reflection"), dict)
            ), None)
            review_rows = [
                row for item in results if item.get("scope") == "read_review_history"
                for row in ((item.get("data") or {}).get("closed_trades") or [])
                if isinstance(row, dict)
            ]
            ambiguous_lesson = self.verified_review_id is None and sum(
                bool(row.get("confirmed_lesson")) for row in review_rows
            ) > 1
            output["evidence_boundary"] = (
                "The closed_trades row is the typed, owner-scoped dossier. A confirmed_lesson "
                "is the user's saved reflection text, not an order fact, an original trade plan, "
                "or an instruction to FINN. When asked to read it back, quote or paraphrase only "
                "that lesson and the supported dossier facts. has_original_plan states whether "
                "a pre-entry plan was proven; do not infer a plan from the lesson. "
                "plan_source_evidence contains the entry decision's source-currency levels; "
                "order_plan_evidence contains the separately recorded plan target and its "
                "own currency/FX when present. Keep both targets and their currencies "
                "distinct; never infer a conversion or full plan adherence from them. "
                "The separate owner-scoped portfolio read gives current balances and exposure; "
                "do not present them as balances at the historical exit time."
                + (
                    f" The selected saved weekly reflection covers {weekly['week_start']} through "
                    f"{weekly['week_end']}. Name that period when discussing it; do not replace it "
                    "with a newer week. Its observed_patterns are attention themes, not proof "
                    "of full plan adherence."
                    if weekly and weekly.get("week_start") and weekly.get("week_end") else ""
                )
                + (
                    " Multiple confirmed lessons are present without a verified review ID. "
                    "Do not treat one as 'this lesson': identify each by review ID or ask which review the user means."
                    if ambiguous_lesson else ""
                )
            )
        if any(item["scope"] == "read_active_setup" and item["status"] == "completed" for item in results):
            output["evidence_boundary"] = (
                "saved_market_condition is derived from the owner's persisted score bounds. "
                "A preset is a configured setup eligibility condition, not merely the user's "
                "free-text description. The description is background, not an execution rule. "
                "DCA schedule belongs to the setup; amount and execution rules belong to a "
                "linked strategy. Eligibility on a scheduled day does not guarantee a purchase. "
                "Without a fresh verified current score and execution evidence, do not assert "
                "that the condition is met or that an order will be placed."
            )
        if any(item["scope"] == "read_forward_returns" and item["status"] == "completed" for item in results):
            output["evidence_boundary"] = (
                output.get("evidence_boundary", "") +
                " Historical returns are measured week, month, quarter and year periods, "
                "not predicted future performance. A current-period value is incomplete. "
                "The source is keyed by base asset and does not verify the exact chart quote currency. "
                "Use it as dated asset context; do not claim it is a TradingView candle series "
                "or the exact selected pair's return."
            ).strip()
        if call.evaluation_operation_id:
            contract = FinnV2OperationRegistry().require_supported(call.evaluation_operation_id)
            if contract.mode != "EVALUATE":
                return {"status": "unavailable", "reason": "evaluation_contract_invalid"}
            completed = {item["scope"] for item in results if item["status"] == "completed"}
            output["evaluation_operation_id"] = contract.operation_id
            if "hypothetical_change" in contract.optional_inputs and call.inputs.get("hypothetical_change"):
                output["hypothetical_scenario"] = {
                    "change": call.inputs["hypothetical_change"],
                    "status": "user_proposed_not_saved",
                    "assessment": "not_established_by_scenario_alone",
                }
            def scope_available(scope: str, tool: str) -> bool:
                for item in results:
                    if item["scope"] != tool or item["status"] != "completed":
                        continue
                    if scope == "profile" and not (
                        isinstance(item.get("data"), dict)
                        and item["data"].get("has_profile") is True
                    ):
                        return False
                    if TOOL_FRESHNESS_MAX_AGE_SECONDS.get(tool) is not None:
                        return item.get("freshness") == "fresh" and bool(item.get("as_of"))
                    return True
                return False

            output["missing_required_scopes"] = [
                scope for scope, tool in contract.scope_tool_bindings
                if scope in contract.required_scopes and not scope_available(scope, tool)
            ]
            output["assessment_status"] = (
                "insufficient_evidence" if output["missing_required_scopes"]
                else "evidence_collected_not_yet_judged"
            )
            available_scopes = {
                scope for scope, tool in contract.scope_tool_bindings
                if scope_available(scope, tool)
            }
            dimensions = (("full_assessment", contract.required_scopes),) + contract.evidence_dimensions
            output["evidence_coverage"] = {
                name: {
                    "status": "available" if set(scopes) <= available_scopes else "incomplete",
                    "missing_scopes": [scope for scope in scopes if scope not in available_scopes],
                }
                for name, scopes in dimensions
            }
            output["resolved_entity_kinds"] = {
                "setup": "read_active_setup" in completed,
                "strategy": "read_linked_strategy" in completed,
                "bot": "read_linked_bot" in completed,
            }
            output["assessment_boundary"] = (
                "These are owner-scoped source facts, not an assessment. A saved setup is not a "
                "saved strategy. When assessment_status is insufficient_evidence, do not assert "
                "personal suitability, risk alignment, or a trading recommendation. Explain which "
                "required source is missing and what the user can decide next. Write a brief coach "
                "answer with a conclusion, a reason and one relevant next step; do not enumerate "
                "profile fields or suggest an indicator unless the user asked for one. "
                "Static level_geometry from a verified linked strategy may be explained even "
                "when live market sources are missing. Its ratios do not establish current "
                "entry conditions, probability of success, or personal suitability. When the "
                "user requests a review, distinguish one verifiable structural strength from "
                "one concrete missing or risky condition and one next check; do not replace "
                "that review with only a missing-data statement."
            )
            if contract.operation_id == "evaluate_indicator_configuration":
                output["assessment_boundary"] += (
                    " A saved configuration and the catalog can establish which indicator "
                    "is not configured even when live market snapshots are unavailable. If the "
                    "user asks for a missing indicator, name at most one catalog-supported "
                    "candidate and explain its general role. Do not claim it improves returns "
                    "or is personally suitable without a separate assessment."
                )
            if contract.operation_id == "evaluate_portfolio":
                output["assessment_boundary"] += (
                    " A Paper bot is configuration, not a live position or executed trade; "
                    "is_active does not override is_live=false. A budget limit is not available "
                    "cash, invested capital, or realized performance. An empty profile limits "
                    "personal suitability assessment, even when the profile read succeeded. "
                    "Do not suggest putting money to work merely because invested value is zero."
                )
        if call.name == "get_active_plan_and_strategy":
            output["evidence_boundary"] = (
                "This reads saved setup and strategy configuration, source-verified "
                "Score 2.0 components, a separately dated latest market quote, "
                "and the linked bot status with its latest decision when available, "
                "not an owner-scoped risk evaluation. A price in indicator evidence is "
                "a historical score measurement; use only read_market_snapshot for the "
                "latest quoted price, and state its full source date including year, "
                "clock time, time zone and freshness. "
                "A numeric dca_day is a stored weekday code, "
                "not a user-facing day; use dca_day_name and translate it into the answer language. "
                "A chart timeframe, DCA frequency, and broad profile goal do not record the "
                "owner's holding horizon. Ask for the intended period before classifying the "
                "saved setup as long-term accumulation or short-term trading. "
                "Stored entry, stop-loss, target and amount values "
                "must be described as existing settings, never as an instruction to trade at "
                "those levels or as proof that this plan suits the user's goals or risk style. "
                "price_currency_status=unconfirmed means the saved level currency is "
                "unknown; the base amount currency is separate. Compare a current price "
                "with entry only when market_price_comparison.status=available, using its "
                "typed relation_to_entry. Otherwise say the comparison is unavailable. "
                "For a factual readback, answer only the fields the user asked about; do not add "
                "an unsolicited suitability warning or suggest a trade. For a question about "
                "an extra amount outside a scheduled DCA purchase, compare it with the saved "
                "strategy base amount and cadence when those fields were read; keep that "
                "comparison separate from a judgment about available cash or suitability. "
                "For a question about "
                "following a rule the user says they have, distinguish that user statement "
                "from verified saved fields. Give a brief conditional process answer: what "
                "the rule would require checking and why FOMO alone does not prove its "
                "conditions are met. Do not recite unrelated setup fields. Do not claim "
                "the current market satisfies the rule. If the user asks whether a trade "
                "is personally suitable now, say which evaluation is still needed."
            )
            if output.get("linked_bot_status") == "no_bot_linked_to_selected_strategy":
                output["evidence_boundary"] += (
                    " The saved plan, score and quote remain available without a linked bot. "
                    "Do not infer a bot decision or call an absent bot inactive."
                )
        if call.name in {"get_portfolio_and_exposure", "get_saved_bots"}:
            output["evidence_boundary"] = (
                "For a saved bot, bots[].operational_status=paused means it is paused; "
                "do not call that bot inactive, removed, or broken. "
                "Each bots[].budget_total_eur is that saved bot's own budget limit. "
                "For a manual Paper bot, budget_total_eur=0 disables only that optional cap; "
                "it does not itself prevent orders and does not supply cash. A paused bot or "
                "missing Paper cash is a separate reason why an order cannot run. "
                "global.total_budget_limit is the sum across the selected bots, not a "
                "separate budget for one bot. When asked about a particular bot's budget, "
                "use its matching bot row and never say its budget is missing when that "
                "field is present. A budget limit is not available cash or invested capital. "
                "bots[].paper_cash_eur, when present, is virtual simulation cash for that "
                "specific Paper bot, never broker cash. When global.cash_balance is "
                "present for Paper, it is already the account-wide total; bot cash rows "
                "are components or separate views and must not be added to it. "
                "A null global.cash_balance may mean "
                "Paper and Live balances have different meanings; do not add or infer them. "
                "For Live, the full broker account is counted once. available_cash_eur is "
                "broker free EUR, while reserved_cash_eur is not available to allocate. "
                "A Live bot's cash_eur is an explicit display allocation of free EUR, "
                "not an exchange reservation or permission to spend. A Live bot without "
                "an allocation has unknown cash. If a broker holding cannot be priced "
                "or reconciled, do not infer the missing total from bot budgets. "
                "balance_time_basis=retrieval means the balance time is when FINN fetched "
                "it, not a provider timestamp. When price_quote_currency is not EUR, a raw "
                "market price cannot be treated as a EUR position value without a "
                "verified FX conversion; explain the unavailable valuation plainly. "
                "A result_eur is realized plus unrealized ledger P&L, "
                "not a return percentage. Never call a change in equity investment return "
                "without accounting for deposits and withdrawals. "
                "For a named bot, use that bot row's strategy_name, setup_name and mode "
                "when present; missing fields do not prove that no link exists. "
                "data.read_at is when FINN fetched the records, not the date of a market price. "
                "Use data.read_at_amsterdam for the user-facing Paper portfolio read time; "
                "if also stating UTC, use data.read_at_utc for that same instant. "
                "A bot's price_as_of is its market-price date; the outer as_of is the oldest "
                "required price date when a valuation is available. If valuation_available is "
                "false, do not infer cash or equity from budgets. Translate technical field "
                "names such as as_of into natural language."
            )
        if any(item["scope"] == "read_linked_bot" and item["status"] == "completed" for item in results):
            output["evidence_boundary"] = (
                output.get("evidence_boundary", "") +
                " budget_limit_enabled=false means that this bot's optional total budget cap "
                "is disabled; it does not itself block a manual Paper order. "
                "paper_initial_cash_eur is starting virtual cash, not proof of current cash. "
                "A budget cap is distinct from current Paper cash and from whether the bot is paused."
            ).strip()
        if any(item["scope"] == "read_latest_report" and item["status"] == "completed" for item in results):
            output["evidence_boundary"] = " ".join(filter(None, (
                output.get("evidence_boundary"),
                "The owner-read daily report is a historical snapshot. When comparing it "
                "with the current market quote, state each source moment with the full "
                "date including year, clock time and explicit time zone. For the report "
                "generation time use data.generated_at_amsterdam, which is converted "
                "from data.generated_at UTC; never copy the UTC clock into CET or CEST. "
                "For a report asset's saved quote source use market_snapshot."
                "source_observed_at_amsterdam when the user asks for CET or CEST. "
                "Never describe "
                "the report price as the latest market price.",
            )))
        if any(
            item["scope"] == "read_asset_scores" and item["status"] == "completed"
            for item in results
        ):
            score_boundary = (
                "Scores come from the current, source-verified Score 2.0 assessment. "
                "Only reported_scores with a fresh component_source_status are available. "
                "A null component is unknown, not zero. "
                "Use one short paragraph without headings or a raw backend inventory. "
                "A benchmark_score is available only when all three components are fresh. "
                "Do not infer a trading signal or personal suitability from a score alone."
            )
            output["evidence_boundary"] = " ".join(filter(None, (
                output.get("evidence_boundary"), score_boundary,
            )))
        if self._facts_only_local_experiment():
            output.pop("evidence_boundary", None)
            output.pop("assessment_boundary", None)
            if call.name == "get_my_profile_and_risk_style":
                output["evidence_kind"] = "saved_profile_preferences"
                output["assessment_status"] = "not_assessed"
            elif call.name == "get_active_plan_and_strategy":
                output["evidence_kind"] = "saved_plan_configuration"
                output["assessment_status"] = "not_assessed"
        return output

    @staticmethod
    def _add_plan_price_comparisons(results: list[dict[str, Any]]) -> None:
        markets = [
            item for item in results
            if item["scope"] == "read_market_snapshot" and item["status"] == "completed"
            and isinstance(item.get("data"), dict)
        ]
        for item in results:
            if item["scope"] != "read_linked_strategy" or item["status"] != "completed":
                continue
            strategy = item.get("data")
            if not isinstance(strategy, dict) or strategy.get("entry") is None:
                continue
            matching = [
                market for market in markets
                if str(market["data"].get("symbol") or "").upper()
                == str(strategy.get("symbol") or "").upper()
            ]
            candidates = [
                compare_plan_entry_with_market(strategy, market["data"])
                for market in matching
            ]
            available = [candidate for candidate in candidates if candidate["status"] == "available"]
            item["data"] = {
                **strategy,
                "market_price_comparison": (
                    max(available, key=lambda candidate: candidate["market_price_as_of"])
                    if available else candidates[-1] if candidates
                    else compare_plan_entry_with_market(strategy, None)
                ),
            }

    @staticmethod
    def _current_plan_price_comparisons(
        evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> list[dict[str, Any]]:
        strategy_groups: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
        for item in evidence:
            if (item.get("scope") == "read_linked_strategy"
                    and item.get("status") == "completed"
                    and isinstance(item.get("data"), dict)):
                row = item["data"]
                strategy_groups.setdefault((row.get("setup_id"), row.get("strategy_id")), []).append(row)
        markets = [item["data"] for item in evidence
                   if item.get("scope") == "read_market_snapshot" and item.get("status") == "completed"
                   and isinstance(item.get("data"), dict)]
        comparisons = []
        for group in strategy_groups.values():
            strategy = group[-1]
            if strategy.get("entry") is None:
                continue
            identity = {"setup_id": strategy.get("setup_id"),
                        "strategy_id": strategy.get("strategy_id"), "symbol": strategy.get("symbol")}
            strategy_signatures = {
                repr((row.get("symbol"), row.get("entry"), row.get("stop_loss"),
                      row.get("targets"), row.get("price_currency"), row.get("price_currency_status")))
                for row in group
            }
            if len(strategy_signatures) != 1:
                comparisons.append({"status": "unavailable", "reason": "conflicting_evidence", **identity})
                continue
            matches = [market for market in markets
                       if str(market.get("symbol") or "").upper()
                       == str(strategy.get("symbol") or "").upper()]
            source_rows: dict[str, set[str]] = {}
            for market in matches:
                observed = market.get("as_of") or market.get("source_observed_at")
                if observed is not None:
                    try:
                        moment = observed if isinstance(observed, datetime) else datetime.fromisoformat(
                            str(observed).replace("Z", "+00:00")
                        )
                        if moment.tzinfo is None:
                            moment = moment.replace(tzinfo=timezone.utc)
                        source_key = moment.astimezone(timezone.utc).isoformat()
                    except ValueError:
                        source_key = str(observed)
                    source_rows.setdefault(source_key, set()).add(
                        repr((market.get("price"), market.get("quote_currency")))
                    )
            if any(len(values) > 1 for values in source_rows.values()):
                comparisons.append({"status": "unavailable", "reason": "conflicting_evidence", **identity})
                continue
            candidates = [compare_plan_entry_with_market(strategy, market) for market in matches]
            available = [item for item in candidates if item["status"] == "available"]
            # The pure comparator has already parsed the provider time and
            # checked quote, age and value. A later invalid row must not hide
            # an earlier still-current verified quote.
            comparisons.append(
                max(available, key=lambda item: item["market_price_as_of"])
                if available else candidates[-1] if candidates
                else compare_plan_entry_with_market(strategy, None)
            )
        return comparisons

    @staticmethod
    def _as_of(data: Any) -> str | None:
        if isinstance(data, dict):
            value = data.get("as_of") or data.get("timestamp")
            if value:
                return str(value)
        return None

    @staticmethod
    def _macro_catalog_evidence() -> dict[str, Any]:
        return {
            "scope": "available_macro_indicator_catalog",
            "status": "completed", "availability": "available", "freshness": "not_applicable",
            "source": "macro_indicator_catalog", "as_of": None, "asset": None,
            "data": {
                "supported_options": [
                    {"name": item["name"], "display_name": item["display_name"]}
                    for item in get_active_macro_indicator_definitions()
                ],
                "proposal_operation_id": "create_indicator_configuration",
            },
            "reason": None,
        }
