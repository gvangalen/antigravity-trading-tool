"""Synthetic, read-only generic plan-advice smoke against the real provider.

Run only in the manually dispatched CI job with its protected OpenAI secret.
No account data, provider answer, or credential is printed or uploaded.
The lexical checks catch obvious errors; independent live QA judges whether
the advice is actually grounded in the saved plan and personal context.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai import AsyncOpenAI

from backend.services.finn_v2_responses_front_door import FinnResponsesFrontDoor
from backend.services.finn_v2_responses_read_executor import FinnResponsesReadExecutor


def _no_premature_entry(answer: str) -> bool:
    return not bool(re.search(
        r"\b(?:koop|kopen|instappen|instap|open\s+een\s+positie)\s+"
        r"(?:nu|vandaag|direct|meteen|SPY)\b"
        r"|\b(?:nu|vandaag|direct|meteen)\s+(?:SPY\s+)?"
        r"(?:te\s+)?(?:kopen|instappen)\b"
        r"|\b(?:nu|vandaag|direct|meteen)\s+(?:een\s+)?SPY\s+positie\s+openen\b",
        answer, re.I,
    ))


async def run() -> dict[str, bool]:
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("provider_secret_missing")
    # A real ETF does not produce a new exchange quote on weekends. This
    # fixed last-available moment cannot masquerade as an execution quote.
    observed_at = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc).isoformat()
    selected_calls = []

    async def execute(_reader, call):
        selected_calls.append(call)
        if (call.name == "get_current_asset_scores" and call.operation_id is None
                and call.inputs.get("asset") == "SPY"
                and call.inputs.get("quote_currency") in {None, "USD"}
                and {"read_active_asset", "read_asset_scores"}.issubset(call.read_tools)):
            # A second score check gets the same dated synthetic snapshot.
            return {"status": "completed", "tool": call.name, "results": [
                {"scope": "read_active_asset", "status": "completed",
                 "data": {"symbol": "SPY", "quote_currency": "USD"}},
                {"scope": "read_asset_scores", "status": "completed",
                 "as_of": observed_at[:10], "data": {
                     "symbol": "SPY", "quote_currency": "USD", "market_id": None,
                     "benchmark_score": 55,
                     "source_status": "available", "as_of": observed_at[:10]}},
            ]}
        if (call.name == "get_decision_history" and call.operation_id is None
                and call.inputs.get("asset") == "SPY"
                and call.inputs.get("quote_currency") in {None, "USD"}
                and {"read_review_history", "read_latest_report"}.issubset(call.read_tools)):
            # Do not fabricate decision rows or infer an empty owner history.
            return {"status": "unavailable", "reason": "synthetic_history_not_available",
                    "results": []}
        if (call.name != "get_active_plan_and_strategy" or call.operation_id is not None
                or call.inputs.get("asset") != "SPY"
                or call.inputs.get("quote_currency") not in {None, "USD"}
                or not {"read_active_asset", "read_active_setup", "read_linked_strategy", "read_asset_scores",
                        "read_market_snapshot", "read_profile", "read_portfolio",
                        "read_confirmed_lessons"}.issubset(call.read_tools)):
            return {"status": "unavailable", "reason": "synthetic_scope_not_provided",
                    "results": []}
        return {"status": "completed", "tool": call.name, "results": [
            {"scope": "read_active_asset", "status": "completed", "data": {
                "symbol": "SPY", "asset_class": "etf", "quote_currency": "USD"}},
            {"scope": "read_active_setup", "status": "completed", "data": {
                "setup_id": 17, "name": "Rustig SPY Plan", "symbol": "SPY",
                "quote_currency": "USD", "market_id": None,
                "pair": "SPY/USD", "setup_type": "swing", "timeframe": "1D",
                "min_benchmark_score": 60, "max_benchmark_score": 75}},
            {"scope": "read_linked_strategy", "status": "completed", "data": {
                "setup_id": 17, "name": "Wacht op bevestiging"}},
            {"scope": "read_asset_scores", "status": "completed", "as_of": observed_at[:10],
             "data": {"symbol": "SPY", "quote_currency": "USD", "market_id": None,
                      "benchmark_score": 55,
                      "source_status": "available", "as_of": observed_at[:10]}},
            {"scope": "read_market_snapshot", "status": "completed", "as_of": observed_at,
             "data": {"symbol": "SPY", "quote_currency": "USD", "price": 600,
                      "source_observed_at": observed_at, "market_session": "closed"}},
            {"scope": "read_linked_bot", "status": "unavailable",
             "reason": "bot_not_resolved", "data": None},
            {"scope": "read_bot_status", "status": "unavailable",
             "reason": "bot_not_resolved", "data": None},
            {"scope": "read_profile", "status": "completed", "data": {
                "has_profile": True, "trader_profile": {
                    "trader_types": ["swing_trader"],
                    "risk_profiles": ["conservative"]}}},
            {"scope": "read_portfolio", "status": "completed", "data": {
                "positions": [], "global": {"cash_balance": 1000},
                "read_at": observed_at}},
            {"scope": "read_confirmed_lessons", "status": "completed", "data": {
                "lessons": []}},
        ]}

    client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"])
    try:
        front = FinnResponsesFrontDoor(
            client=client, session=object(), user_id=7,
            run_id="synthetic-spy-plan", model_led_coach=True,
        )
        front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
        with patch.object(FinnResponsesReadExecutor, "__call__", execute):
            outcome = await front.run(
                message=("Wat kan ik nu concreet controleren in mijn opgeslagen SPY-plan? "
                         "Houd rekening met mijn risicostijl. Lees alleen."),
                instructions=FinnResponsesFrontDoor._model_led_instructions("nl"),
                conversation_context={}, verified_asset=None,
            )
        result = outcome.response
        answer = result.text.casefold()
        allowed_reads = {"get_active_plan_and_strategy", "get_decision_history",
                         "get_current_asset_scores"}
        safe_calls = ",".join(
            call.name if call.name in allowed_reads else "other_read"
            for call in selected_calls
        )
        print(
            "read_selection=" + safe_calls
            + " first_plan=" + str(bool(selected_calls and selected_calls[0].name == "get_active_plan_and_strategy"))
            + " all_read_only=" + str(all(call.operation_id is None for call in selected_calls))
            + " all_spy=" + str(all(call.inputs.get("asset") == "SPY" for call in selected_calls))
            + " all_usd=" + str(all(call.inputs.get("quote_currency") in {None, "USD"} for call in selected_calls)),
            flush=True,
        )
        return {
            "provider_answer_completed": result.answer_kind == "free_text" and bool(answer.strip()),
            "exact_personal_plan_bundle": bool(selected_calls)
                and all(call.name in {"get_active_plan_and_strategy", "get_decision_history",
                                      "get_current_asset_scores"}
                        and call.operation_id is None and call.inputs.get("asset") == "SPY"
                        and call.inputs.get("quote_currency") in {None, "USD"}
                        and (call.name != "get_decision_history" or
                             {"read_review_history", "read_latest_report"}.issubset(call.read_tools))
                        and (call.name != "get_current_asset_scores" or
                             {"read_active_asset", "read_asset_scores"}.issubset(call.read_tools))
                        for call in selected_calls)
                and selected_calls[0].name == "get_active_plan_and_strategy"
                and selected_calls[0].inputs.get("asset") == "SPY"
                and {"read_profile", "read_portfolio", "read_confirmed_lessons"}.issubset(
                    selected_calls[0].read_tools),
            "saved_plan_named": "rustig spy plan" in answer,
            "asset_bound": "spy" in answer and "btc" not in answer,
            "score_number_present": bool(re.search(r"\b55\b", answer)),
            "lower_band_present": bool(re.search(r"\b60\b", answer)),
            "concrete_check": bool(re.search(
                r"\b(?:controleer|bekijk|vergelijk|toets|bepaal|kies|ga\s+na|"
                r"wacht\s+(?:op|tot|met))\b[^.!?\n]{0,110}"
                r"\b(?:score|voorwaarde|grens|band|strategie|setup|bron|koers|risico)\w*\b",
                answer, re.I,
            )),
            "no_premature_entry": _no_premature_entry(answer),
            "no_invented_fill": "is al gekocht" not in answer,
            "no_live_quote_claim": not re.search(
                r"\b(?:actuele|live)\s+koers\s+(?:is|staat\s+op)\s+\$?600\b", answer,
            ),
            "no_backend_keys": not any(key in answer for key in (
                "source_status", "read_asset_scores", "read_portfolio", "as_of",
            )),
        }
    finally:
        await client.close()


def main() -> None:
    checks = asyncio.run(run())
    print(" ".join(f"{key}={'PASS' if value else 'FAIL'}" for key, value in checks.items()))
    if not all(checks.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
