import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.domain.finn_v2_tools import ToolExecutionResult
from backend.services.finn_v2_responses_front_door import (
    FinnResponsesFrontDoor, _personal_coaching_context_request,
)
from backend.services.finn_v2_responses_read_executor import FinnResponsesReadExecutor
from backend.services.finn_v2_personal_asset_outlook_answer import _confirmed_asset_lesson
from backend.services.finn_v2_responses_tool_catalog import (
    FinnResponsesToolCatalog, FinnResponsesToolError,
)


@pytest.mark.parametrize("message", [
    "Wat weet je al van mij als trader?",
    "Wat heb je van mij geleerd?",
    "Wat heb je uit mijn trades geleerd?",
    "Wat weet je al over mijn handelsstijl?",
    "Welke patronen zie je in mijn handelsgedrag?",
    "Welke lessen onthoud je van mij?",
    "Hoe kan je mij beter coachen?",
])
def test_broad_personal_coaching_question_requires_owner_context(message):
    assert _personal_coaching_context_request(message, read_only=True)
    assert not _personal_coaching_context_request(message, read_only=False)


def test_asset_outlook_keeps_its_exact_market_route():
    assert not _personal_coaching_context_request("Wat vind je van AAPL?", read_only=True)
    assert _personal_coaching_context_request("Wat heb je uit mijn BTC-trades geleerd?", read_only=True)
    assert _personal_coaching_context_request("Welke lessen uit mijn AAPL-reflecties?", read_only=True)
    assert not _personal_coaching_context_request("Wat vind je van BTC?", read_only=True)
    assert not _personal_coaching_context_request(
        "Wat heb je uit mijn BTC- en ETH-trades geleerd?", read_only=True,
    )
    assert "read_review_history" in FinnResponsesToolCatalog().read_tools["get_personal_asset_outlook"]


def test_only_confirmed_lesson_for_exact_asset_market_is_recalled():
    row = {"data": {"closed_trades": [
        {"symbol": "BTC/EUR", "confirmed_lesson": {
            "lesson_text": "Wacht op de sluiting.", "confirmed_at": "2026-12-01T10:00:00+00:00",
            "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
        }},
        {"symbol": "BTC/USDT", "confirmed_lesson": {
            "lesson_text": "Controleer mijn risico.", "confirmed_at": "2026-12-02T10:00:00+00:00",
            "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
        }},
    ]}}
    answer = _confirmed_asset_lesson(row, asset="BTC", pair="BTC/USDT",
                                     user_time_zone="Europe/Amsterdam")
    assert "Controleer mijn risico" in answer
    assert "Wacht op de sluiting" not in answer
    assert _confirmed_asset_lesson(row, asset="BTC", pair="BTC/GBP",
                                   user_time_zone="Europe/Amsterdam") is None
    assert _confirmed_asset_lesson(row, asset="BTC", pair=None,
                                   user_time_zone="Europe/Amsterdam") is None
    row["data"]["closed_trades"][1]["confirmed_lesson"].pop("source")
    assert _confirmed_asset_lesson(row, asset="BTC", pair="BTC/USDT",
                                   user_time_zone="Europe/Amsterdam") is None


def test_stock_lesson_can_use_catalog_quote_without_saved_pair():
    row = {"data": {"closed_trades": [{"symbol": "AAPL", "confirmed_lesson": {
        "lesson_text": "Volg mijn exitplan.", "confirmed_at": "2026-12-02T10:00:00+00:00",
        "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
    }}]}}
    assert "Volg mijn exitplan" in _confirmed_asset_lesson(
        row, asset="AAPL", pair="AAPL/USD", user_time_zone="Europe/Amsterdam",
    )


def test_base_only_crypto_review_needs_exact_saved_bot_setup_lineage():
    row = {"data": {"closed_trades": [{"symbol": "BTC", "bot_id": 9,
        "confirmed_lesson": {
            "lesson_text": "Wacht op de sluiting.",
            "confirmed_at": "2026-12-02T10:00:00+00:00",
            "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
        }}]}}
    setups = [
        {"symbol": "BTC", "pair": "BTC/EUR", "linked_bots": [{"bot_id": 8}]},
        {"symbol": "BTC", "pair": "BTC/USDT", "linked_bots": [{"bot_id": 9}]},
    ]
    assert "Wacht op de sluiting" in _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/USDT", user_time_zone="Europe/Amsterdam",
        setups=setups,
    )
    assert _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/EUR", user_time_zone="Europe/Amsterdam",
        setups=setups,
    ) is None
    setups[0]["linked_bots"] = [{"bot_id": 9}]
    assert _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/USDT", user_time_zone="Europe/Amsterdam",
        setups=setups,
    ) is None


def test_personal_context_tool_is_read_only_and_unfiltered():
    catalog = FinnResponsesToolCatalog()
    call = catalog.validate("get_personal_coaching_context", {})
    assert call.operation_id is None
    assert call.inputs == {}
    assert call.read_tools == (
        "read_profile", "read_portfolio", "read_saved_setup_inventory",
        "read_watchlist", "read_review_history",
    )
    assert call.read_tools == catalog.read_tools["get_personal_asset_outlook"]
    with pytest.raises(FinnResponsesToolError):
        catalog.validate("get_personal_coaching_context", {"user_id": 9})
    with pytest.raises(FinnResponsesToolError):
        catalog.validate("get_personal_coaching_context", {"asset": "BTC"})


def test_personal_context_reads_each_source_for_exact_owner_and_run():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")

    async def execute_tool(*, run_id, user_id, tool_name, selector, timeout_seconds, **_kwargs):
        assert (run_id, user_id, selector) == ("run-7", 7, {})
        assert timeout_seconds == 3.0
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={"closed_trades": []} if tool_name == "read_review_history" else {},
            entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    result = asyncio.run(reader(FinnResponsesToolCatalog().validate(
        "get_personal_coaching_context", {},
    )))
    assert [row["scope"] for row in result["results"]] == list(
        FinnResponsesToolCatalog().read_tools["get_personal_coaching_context"]
    )
    assert "confirmed_lesson" in result["evidence_boundary"]
    assert "independently proven behavior pattern" in result["evidence_boundary"]


def test_personal_context_exposes_only_confirmed_bounded_lessons():
    raw = {"closed_trade_status": "ready", "closed_trades": [
        {"review_id": 1, "symbol": "BTC/USDT", "confirmed_lesson": None,
         "plan_source_evidence": {"private": "unrelated"}},
        {"review_id": 2, "symbol": "AAPL", "environment": "paper",
         "exit_at": "2026-12-01T10:00:00+00:00", "confirmed_lesson": {
             "lesson_text": "Respecteer\n de stop.\x00",
             "confirmed_at": "2026-12-02T10:00:00+00:00",
             "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
         }},
    ], "latest_bot_decisions": [{"private": "not a lesson"}]}
    projected = FinnResponsesReadExecutor._personal_lesson_projection(raw)
    assert projected["confirmed_lesson_count"] == 1
    assert projected["closed_trades"][0]["review_id"] == 2
    assert projected["closed_trades"][0]["confirmed_lesson"]["lesson_text"] == "Respecteer  de stop."
    assert "latest_bot_decisions" not in projected
    assert "plan_source_evidence" not in str(projected)


def test_absent_lesson_is_only_absent_from_recent_review_sample():
    raw = {
        "closed_trade_coverage": {"trades": 6},
        "closed_trades": [
            {"review_id": index, "confirmed_lesson": None} for index in range(5)
        ],
    }
    projected = FinnResponsesReadExecutor._personal_lesson_projection(raw)
    assert projected["confirmed_lesson_count"] == 0
    assert projected["reviews_inspected"] == 5
    assert projected["review_window_days"] == 30
    assert projected["more_trades_in_window"] is True


def test_one_unavailable_memory_source_keeps_other_owner_reads():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")
    seen = []

    async def execute_tool(*, user_id, tool_name, **_kwargs):
        assert user_id == 7
        seen.append(tool_name)
        return ToolExecutionResult(
            tool_name=tool_name, status="completed" if tool_name != "read_review_history" else "failed",
            success=tool_name != "read_review_history", result={}, entity_type=tool_name,
            error_codes=[] if tool_name != "read_review_history" else ["tool_timeout"],
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    result = asyncio.run(reader(FinnResponsesToolCatalog().validate(
        "get_personal_coaching_context", {},
    )))
    assert len(seen) == 5
    assert result["status"] == "partial"
    assert result["results"][0]["status"] == "completed"
    assert result["results"][-1]["reason"] == "tool_timeout"


def test_personal_memory_question_forces_context_before_answer():
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="read", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_personal_coaching_context", arguments=json.dumps({})),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Je profiel noemt DCA.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="personal-context-run", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    calls = []

    async def read(call):
        calls.append(call)
        return {"status": "completed", "results": [
            {"scope": scope, "status": "completed", "data": {}}
            for scope in call.read_tools
        ]}

    front.reads = read
    result = asyncio.run(front.run(
        message="Wat weet je al van mij als trader?", instructions=front._model_led_instructions("nl"),
        conversation_context={}, verified_asset=None,
    ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_personal_coaching_context",
    }
    assert [call.name for call in calls] == ["get_personal_coaching_context"]
    assert result.response.tool_trace[0]["result"]["results"][0]["scope"] == "read_profile"
