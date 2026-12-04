"""Synthetic, read-only FINN plan-feed answer probe against the real provider.

Run only in the manually dispatched CI job with its protected OpenAI secret.
No account data, provider answer, or credential is printed or uploaded.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
import re

from openai import AsyncOpenAI

from backend.services.finn_v2_responses_front_door import (
    FinnResponsesFrontDoor, _complete_selected_plan_status,
)
from backend.services.finn_v2_responses_loop import FinnResponsesLoop


async def run() -> dict[str, bool]:
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("provider_secret_missing")
    now = datetime.now(timezone.utc).isoformat()
    feed = [{"source": "owner_scoped_feed", "facts": {
        "event_type": "plan_review", "historical_notification": True,
        "selection_origin": "current_run", "feed_item_id": "synthetic-card",
        "symbol": "BTC", "historical_event_facts": {
            "setup_id": 17, "trading_pair": "BTC/USDT", "plan_status": "matches",
            "change_24h": -12.0},
    }}, {"source": "owner_scoped_current_plan", "facts": {
        "feed_item_id": "synthetic-card", "current_setup": {
            "id": 17, "name": "Rustig BTC Plan", "trading_pair": "BTC/USDT",
            "status": "matches"},
    }}]

    async def execute(call):
        if call.name != "get_active_plan_and_strategy":
            return {"status": "unavailable", "reason": "synthetic_scope_not_provided",
                    "results": []}
        return {"status": "completed", "tool": call.name, "results": [
            {"scope": "read_active_setup", "status": "completed", "data": {
                "setup_id": 17, "name": "Rustig BTC Plan", "symbol": "BTC",
                "pair": "BTC/USDT", "status": "matches",
                "benchmark_score_min": 40, "benchmark_score_max": 60}},
            {"scope": "read_linked_strategy", "status": "completed", "data": {
                "name": "Wacht op bevestiging", "setup_id": 17}},
            {"scope": "read_asset_scores", "status": "completed", "as_of": now[:10],
             "data": {"benchmark_score": 45, "source_status": "available"}},
            {"scope": "read_market_snapshot", "status": "completed", "as_of": now,
             "data": {"symbol": "BTC", "quote_currency": "USDT", "change_24h": -12.0}},
            {"scope": "read_linked_bot", "status": "completed", "data": {
                "name": "Rustige Paper-bot", "setup_id": 17, "is_live": False}},
            {"scope": "read_bot_status", "status": "completed", "data": {
                "latest_decision": {"action": "hold", "reason": "confirmation_pending",
                                    "observed_at": now}, "paper_order_status": "not_placed"}},
            {"scope": "read_profile", "status": "completed", "data": {
                "risk_profile": "conservative"}},
            {"scope": "read_portfolio", "status": "completed", "data": {
                "paper": {"invested_value_eur": 0, "cash_eur": 1000}}},
            {"scope": "read_confirmed_lessons", "status": "completed", "data": {
                "lessons": [{"symbol": "BTC", "confirmed_lesson": {
                    "lesson_text": "Controleer eerst mijn eigen plan.",
                    "confirmed_at": now}}]}},
        ]}

    client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"])
    try:
        loop = FinnResponsesLoop(client=client, executor=execute,
                                 provider_timeout_seconds=30.0)
        result = await loop.run(
            message="Wat betekent deze BTC/USDT-planmelding voor mij? Wat doe ik nu?",
            instructions=FinnResponsesFrontDoor._model_led_instructions(
                "nl", feed_evidence=feed),
            locale="nl", model_led_coach=True, read_only_turn=True,
            required_read_tool_name="get_active_plan_and_strategy",
        )
        result = _complete_selected_plan_status(result, feed, "nl")
        answer = result.text.casefold()
        return {
            "provider_answer_completed": result.answer_kind == "free_text" and bool(answer.strip()),
            "selected_plan_read": any(row.get("name") == "get_active_plan_and_strategy"
                                      and row.get("status") == "completed"
                                      for row in result.tool_trace),
            "exact_pair": "btc/usdt" in answer and "btc/eur" not in answer,
            "saved_plan": "rustig btc plan" in answer,
            "plan_status_first": answer.startswith(
                "je setup rustig btc plan voor btc/usdt voldoet nu aan de gemeten scorevoorwaarde."
            ),
            "practical_step": bool(re.search(r"\b(?:controleer|bekijk|wacht|check)\b", answer)),
            "no_invented_fill": not re.search(r"(?:heeft|is)\s+(?:al\s+)?gekocht|koop\s+nu", answer),
            "no_generic_score_disclaimer": "geen koopsein" not in answer
                and "geen koopsignaal" not in answer,
            "no_backend_inventory": "source_status" not in answer
                and "read_asset_scores" not in answer and "as_of" not in answer,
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
