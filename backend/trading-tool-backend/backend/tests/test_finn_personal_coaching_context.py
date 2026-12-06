import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.domain.finn_v2_tools import ToolExecutionResult
from backend.services.finn_v2_responses_front_door import (
    FinnResponsesFrontDoor, _personal_coaching_context_request,
    _personal_context_preflight_request, _personal_context_supplemental_reads,
)
from backend.services.finn_v2_request_preprocessor_service import FinnV2RequestPreprocessorService
from backend.services.finn_v2_responses_loop import FinnResponsesResult
from backend.services.finn_v2_responses_answer_verifier import FinnResponsesAnswerVerifier
from backend.services.finn_v2_factual_source_answer import render_portfolio_read_time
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
    assert "read_confirmed_lessons" in FinnResponsesToolCatalog().read_tools["get_personal_asset_outlook"]


@pytest.mark.parametrize("message,expected", [
    ("Past mijn BTC-bot nog bij mijn profiel en mijn portefeuille?", True),
    ("Hoe zou jij mijn portefeuille verbeteren?", True),
    ("Wat zegt mijn BTC plan?", True),
    ("Hoe staat mijn BTC-setup ervoor?", True),
    ("Wat is de status van mijn Paper-bot?", True),
    ("Hoe kijk je naar mijn AAPL positie?", True),
    ("Wat staat in mijn weekrapport?", False),
    ("Wat vind je van BTC op dit moment?", False),
    ("Hoe kan ik mijn BTC-setup verbeteren?", True),
    ("Wat vind je van mijn BTC-setup?", True),
    ("Wat is RSI?", False),
    ("Maak een BTC setup", False),
])
def test_central_personal_context_gate_preserves_specific_routes(message, expected):
    facts = FinnV2RequestPreprocessorService().preprocess(message=message)
    assert _personal_context_preflight_request(
        message, read_only=True, action_polarity=facts.action_polarity,
        explicit_entities=facts.explicit_entities, pending_operation=None,
    ) is expected
    assert not _personal_context_preflight_request(
        message, read_only=True, action_polarity=facts.action_polarity,
        explicit_entities=facts.explicit_entities, pending_operation="create_setup",
    )


@pytest.mark.parametrize("message,expected", [
    ("Wat vind je van mijn BTC-plan?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Welke volgende stap past bij mijn AAPL-plan?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Wat raad je aan voor mijn SPY-setup?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Welke stap past nu bij mijn BTC/USDT-plan en mijn portefeuille?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Mijn BTC-bot wacht; wat moet ik controleren?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Hoe zou je mijn risico voor AAPL beoordelen?", ("read_profile", "read_portfolio", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Wat kan ik uit mijn laatste Paper-trade leren?", ("read_profile", "read_portfolio", "read_confirmed_lessons")),
    ("Wat betekent mijn laatste Paper-trade voor mijn doel?", ("read_profile", "read_portfolio", "read_confirmed_lessons")),
    ("Welke volgende stap past bij mij?", ("read_profile", "read_confirmed_lessons")),
    ("Kun je mijn Smart DCA voor BTC/USDT toetsen aan mijn doel?", ("read_profile", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Wat betekent het dagrapport voor mijn plan?", ("read_profile", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Welke setup zou bij mijn traderstijl passen?", ("read_profile", "read_saved_setup_inventory", "read_confirmed_lessons")),
    ("Wat moet ik met dit botbesluit doen?", ("read_profile", "read_portfolio", "read_confirmed_lessons")),
    ("Wat is RSI?", ()),
    ("Maak een BTC-setup", ()),
])
def test_relevant_coach_questions_select_bounded_owner_context(message, expected):
    facts = FinnV2RequestPreprocessorService().preprocess(message=message)
    assert _personal_context_supplemental_reads(
        message, read_only=True, action_polarity=facts.action_polarity,
        explicit_entities=facts.explicit_entities, pending_operation=None,
    ) == expected


@pytest.mark.parametrize("message", [
    "Wat kan ik uit mijn laatste Paper-trade leren?",
    "Wat betekent mijn laatste Paper-trade voor mijn doel?",
    "Wat kan ik leren van mijn meest recente Paper-trade?",
    "Wat kan ik uit mijn laatste Paper-trade leren en kan mijn bot automatisch "
    "verkopen zodra een trendlijn breekt?",
])
def test_paper_trade_coach_keeps_closed_review_as_primary_read(message):
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="review", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_closed_trade_review", arguments="{}"),
                ]),
                SimpleNamespace(id="answer", status="completed",
                                output_text="Ik bekijk je afgesloten Paper-trade.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    calls = []

    async def captured(_self, call):
        calls.append(call)
        return {"status": "completed", "results": []}

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="paper-trade-context", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    with patch.object(FinnResponsesReadExecutor, "__call__", captured):
        result = asyncio.run(front.run(
            message=message,
            instructions="Answer from the reads.", conversation_context={},
            verified_asset=None,
        ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_closed_trade_review",
    }
    assert [call.name for call in calls] == ["get_closed_trade_review"]
    assert calls[0].primary_read_tools == ("read_review_history", "read_portfolio")
    if "automatisch verkopen" in message:
        assert calls[0].read_tools[:3] == (
            "read_review_history", "read_portfolio", "read_profile",
        )
        assert "read_confirmed_lessons" in calls[0].read_tools
    else:
        assert calls[0].read_tools == (
            "read_review_history", "read_portfolio", "read_profile", "read_confirmed_lessons",
        )
    assert result.response.text == "Ik bekijk je afgesloten Paper-trade."


def test_paper_trade_learning_question_with_imperative_sale_does_not_execute_or_propose():
    class NoProvider:
        async def create(self, **_kwargs):
            raise AssertionError("imperative_trade_must_not_reach_provider")

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=NoProvider()), session=object(), user_id=7,
        run_id="paper-trade-imperative", model_led_coach=True,
    )
    result = asyncio.run(front.run(
        message=("Wat kan ik uit mijn laatste Paper-trade leren en kan mijn bot automatisch "
                 "verkopen? Verkoop mijn positie nu."),
        instructions="Answer from the reads.", conversation_context={}, verified_asset=None,
    ))
    assert result.response.answer_kind == "unsupported_execution"
    assert "geen handelsopdracht uitvoeren" in result.response.text
    assert result.proposal_analysis is None
    assert result.response.tool_trace == ()


def test_specific_portfolio_read_keeps_its_tool_and_adds_selected_personal_sources():
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="portfolio", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_portfolio_and_exposure", arguments="{}"),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Ik bekijk je plan en profiel.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    calls = []

    async def execute(call):
        calls.append(call)
        return {"status": "completed", "results": []}

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="composed-context", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    async def captured(_self, call):
        return await execute(call)
    with patch.object(FinnResponsesReadExecutor, "__call__", captured):
        result = asyncio.run(front.run(
            message="Hoe kan ik mijn portefeuille verbeteren?",
            instructions="Answer from the reads.", conversation_context={},
            verified_asset=None,
        ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_portfolio_and_exposure",
    }
    assert [call.name for call in calls] == ["get_portfolio_and_exposure"]
    assert calls[0].primary_read_tools == ("read_portfolio",)
    assert calls[0].read_tools == ("read_portfolio", "read_profile", "read_confirmed_lessons")
    assert result.response.text == "Ik bekijk je plan en profiel."


@pytest.mark.parametrize("message", [
    "Wat is mijn BTC-score?",
    "Wat is mijn benchmark voor BTC/USDT?",
    "Wat is mijn BTC/USDT-benchmark?",
])
def test_personal_score_question_keeps_exact_score_read_before_memory(message):
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="score", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_current_asset_scores", arguments='{"asset":"BTC"}'),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Ik lees je BTC-score.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    calls = []

    async def captured(_self, call):
        calls.append(call)
        return {"status": "completed", "results": []}

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="personal-score", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    with patch.object(FinnResponsesReadExecutor, "__call__", captured):
        asyncio.run(front.run(message=message, instructions="Use the score read.",
                              conversation_context={}, verified_asset=None))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_current_asset_scores",
    }
    assert calls[0].primary_read_tools == ("read_active_asset", "read_asset_scores")
    assert "read_profile" in calls[0].read_tools


def test_personal_bot_status_keeps_saved_bot_read_before_memory():
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="bots", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_saved_bots", arguments="{}"),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Ik lees je Paper-bot.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    calls = []

    async def captured(_self, call):
        calls.append(call)
        return {"status": "completed", "results": []}

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="personal-bot-status", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    with patch.object(FinnResponsesReadExecutor, "__call__", captured):
        asyncio.run(front.run(message="Wat is de status van mijn Paper-bot?",
                              instructions="Use the saved bot read.",
                              conversation_context={}, verified_asset=None))
    assert fake.requests[0]["tool_choice"] == {"type": "function", "name": "get_saved_bots"}
    assert calls[0].primary_read_tools == ("read_portfolio",)
    assert "read_profile" in calls[0].read_tools



def test_asset_setup_improvement_keeps_exact_plan_read_as_first_tool():
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="plan", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_active_plan_and_strategy", arguments='{"asset":"BTC"}'),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Ik bekijk je BTC-setup.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="setup-improvement", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))

    calls = []

    async def read(_self, call):
        calls.append(call)
        return {"status": "partial", "results": []}

    with patch.object(FinnResponsesReadExecutor, "__call__", read):
        asyncio.run(front.run(
            message="Hoe kan ik mijn BTC-setup verbeteren?", instructions="Answer from saved facts.",
            conversation_context={}, verified_asset=None,
        ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_active_plan_and_strategy",
    }
    assert calls[0].primary_read_tools == (
        "read_active_setup", "read_linked_strategy", "read_asset_scores",
        "read_market_snapshot", "read_linked_bot", "read_bot_status",
        "read_active_asset", "read_saved_setup_inventory",
    )
    assert "read_profile" in calls[0].read_tools
    assert "read_portfolio" in calls[0].read_tools
    assert "read_confirmed_lessons" in calls[0].read_tools
    assert "read_saved_setup_inventory" not in calls[0].personal_context_reads


@pytest.mark.parametrize("message,asset,quote", [
    ("Wat vind je van mijn BTC/USDT-plan?", "BTC", "USDT"),
    ("Wat kan ik met mijn BTC/EUR-setup doen?", "BTC", "EUR"),
    ("Welke volgende stap past bij mijn AAPL-plan?", "AAPL", None),
    ("Wat raad je aan voor mijn SPY-setup?", "SPY", None),
])
def test_generic_plan_advice_selects_exact_read_and_personal_sources(message, asset, quote):
    class FakeResponses:
        def __init__(self):
            self.requests = []
            self.responses = [
                SimpleNamespace(id="plan", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_active_plan_and_strategy",
                                    arguments=json.dumps({"asset": asset})),
                ]),
                SimpleNamespace(id="answer", status="completed",
                                output_text="Ik controleer je plan en de volgende stap.", output=[]),
            ]

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            return self.responses.pop(0)

    fake = FakeResponses()
    calls = []

    async def captured(_self, call):
        calls.append(call)
        return {"status": "partial", "results": []}

    front = FinnResponsesFrontDoor(
        client=SimpleNamespace(responses=fake), session=object(), user_id=7,
        run_id="generic-plan-advice", model_led_coach=True,
    )
    front.relevance_guard = SimpleNamespace(is_relevant=AsyncMock(return_value=True))
    with patch.object(FinnResponsesReadExecutor, "__call__", captured):
        asyncio.run(front.run(
            message=message, instructions="Answer from saved facts.",
            conversation_context={}, verified_asset=None,
        ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_active_plan_and_strategy",
    }
    assert len(calls) == 1
    assert calls[0].inputs["asset"] == asset
    if quote:
        assert calls[0].inputs["quote_currency"] == quote
    assert {"read_active_setup", "read_linked_strategy", "read_asset_scores",
            "read_market_snapshot", "read_profile", "read_portfolio",
            "read_confirmed_lessons"}.issubset(calls[0].read_tools)


def test_personal_plan_read_has_bounded_time_for_seven_source_bundle():
    from backend.services.finn_v2_responses_loop import FinnResponsesLoop

    class FakeResponses:
        def __init__(self):
            self.responses = [
                SimpleNamespace(id="plan", status="completed", output_text="", output=[
                    SimpleNamespace(type="function_call", call_id="c1",
                                    name="get_active_plan_and_strategy", arguments='{"asset":"BTC"}'),
                ]),
                SimpleNamespace(id="answer", status="completed", output_text="Ik heb je plan gelezen.", output=[]),
            ]

        async def create(self, **_kwargs):
            return self.responses.pop(0)

    async def slow_plan_read(_call):
        await asyncio.sleep(14.1)
        return {"status": "completed", "results": []}

    result = asyncio.run(FinnResponsesLoop(
        client=SimpleNamespace(responses=FakeResponses()), executor=slow_plan_read,
        tool_timeout_seconds=14.0,
    ).run(message="Hoe kan ik mijn BTC-setup verbeteren?", instructions="Use the plan read.",
          personal_context_reads=("read_profile",), model_led_coach=True, read_only_turn=True,
          required_read_tool_name="get_active_plan_and_strategy"))
    assert result.answer_kind == "free_text"
    assert result.tool_trace[0]["status"] == "completed"


def test_supplemental_personal_sources_do_not_broaden_primary_portfolio():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")
    seen = []

    async def execute_tool(*, run_id, user_id, tool_name, selector, timeout_seconds, **_kwargs):
        seen.append((run_id, user_id, tool_name, selector, timeout_seconds))
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={}, entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    call = replace(
        FinnResponsesToolCatalog().validate("get_portfolio_and_exposure", {"asset": "BTC"}),
        read_tools=("read_portfolio", "read_profile"),
        primary_read_tools=("read_portfolio",),
        personal_context_reads=("read_portfolio", "read_profile"),
    )
    asyncio.run(reader(call))
    assert seen == [
        ("run-7", 7, "read_portfolio", {"asset": "BTC"}, 6.0),
        ("run-7", 7, "read_profile", {}, 1.5),
    ]


def test_supplemental_context_preserves_primary_inventory_pair_filter():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")
    seen = []

    async def execute_tool(*, tool_name, selector, **_kwargs):
        seen.append((tool_name, selector))
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={}, entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    call = replace(
        FinnResponsesToolCatalog().validate("get_saved_setup_inventory", {"asset": "BTC"}),
        read_tools=("read_saved_setup_inventory", "read_profile"),
        primary_read_tools=("read_saved_setup_inventory",),
        personal_context_reads=("read_saved_setup_inventory", "read_profile"),
    )
    asyncio.run(reader(call))
    assert seen == [
        ("read_saved_setup_inventory", {"asset": "BTC"}),
        ("read_profile", {}),
    ]


def test_plan_advice_keeps_pair_on_plan_reads_but_uses_total_portfolio():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")
    reader.named_personal_asset = "BTC"
    reader.named_personal_pair = "BTC/USDT"
    seen = []

    async def execute_tool(*, user_id, tool_name, selector, **_kwargs):
        seen.append((user_id, tool_name, selector))
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={}, entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    call = replace(
        FinnResponsesToolCatalog().validate(
            "get_active_plan_and_strategy", {"asset": "BTC", "quote_currency": "USDT"},
        ),
        read_tools=("read_active_setup", "read_asset_scores", "read_profile",
                    "read_portfolio", "read_confirmed_lessons"),
        primary_read_tools=("read_active_setup", "read_asset_scores"),
        personal_context_reads=("read_profile", "read_portfolio", "read_confirmed_lessons"),
    )
    asyncio.run(reader(call))
    assert seen == [
        (7, "read_active_setup", {"asset": "BTC", "quote_currency": "USDT"}),
        (7, "read_asset_scores", {"asset": "BTC", "quote_currency": "USDT"}),
        (7, "read_profile", {}),
        (7, "read_portfolio", {}),
        (7, "read_confirmed_lessons", {"asset": "BTC", "pair": "BTC/USDT"}),
    ]


def test_supplemental_context_keeps_primary_closed_trade_dossier_intact():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")

    async def execute_tool(*, tool_name, **_kwargs):
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={"paper_fills": [{"order_id": 9}], "closed_trades": [{"review_id": 12}]}
            if tool_name == "read_review_history" else {},
            entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    call = replace(
        FinnResponsesToolCatalog().validate("get_closed_trade_review", {}),
        read_tools=("read_review_history", "read_portfolio", "read_profile"),
        primary_read_tools=("read_review_history", "read_portfolio"),
        personal_context_reads=("read_review_history", "read_profile"),
    )
    result = asyncio.run(reader(call))
    review = next(row for row in result["results"] if row["scope"] == "read_review_history")
    assert review["data"]["paper_fills"] == [{"order_id": 9}]
    assert review["data"]["closed_trades"] == [{"review_id": 12}]


def test_factual_verifier_uses_primary_scopes_with_personal_supplement():
    read = {"status": "completed", "primary_read_scopes": ["read_portfolio"], "results": [
        {"scope": "read_portfolio", "status": "completed", "data": {
            "read_at": "2026-12-03T10:00:00+00:00", "environment": "paper",
        }},
        {"scope": "read_profile", "status": "completed", "data": {"risk_style": "cautious"}},
    ]}
    result = FinnResponsesResult(
        text=render_portfolio_read_time(read), response_id="portfolio-with-context",
        answer_kind="factual_source", tool_trace=({
            "name": "get_portfolio_and_exposure", "status": "completed",
            "arguments": {"environment": "paper"}, "result": read,
        },),
    )
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message="Wanneer is mijn Paper-portefeuille gelezen?", result=result, locale="nl",
    ))
    assert checked.status == "completed"
    assert checked.reason == "factual_source_verified"
    without_primary = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message="Wanneer is mijn Paper-portefeuille gelezen?",
        result=replace(result, tool_trace=({
            **result.tool_trace[0], "result": {key: value for key, value in read.items()
                                               if key != "primary_read_scopes"},
        },)), locale="nl",
    ))
    assert without_primary.reason == "factual_source_mismatch"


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


def test_durable_lesson_row_can_be_used_after_recent_review_window():
    row = {"data": {"selection": "latest_active_confirmed_lessons_all_time", "lessons": [
        {"symbol": "BTC/USDT", "confirmed_lesson": {
            "lesson_text": "Wacht op de sluiting.",
            "confirmed_at": "2026-09-02T10:00:00+00:00",
            "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
        }},
    ]}}
    assert "Wacht op de sluiting" in _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/USDT", user_time_zone="Europe/Amsterdam",
    )
    assert _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/EUR", user_time_zone="Europe/Amsterdam",
    ) is None


def test_stock_lesson_can_use_catalog_quote_without_saved_pair():
    row = {"data": {"closed_trades": [{"symbol": "AAPL", "confirmed_lesson": {
        "lesson_text": "Volg mijn exitplan.", "confirmed_at": "2026-12-02T10:00:00+00:00",
        "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
    }}]}}
    assert "Volg mijn exitplan" in _confirmed_asset_lesson(
        row, asset="AAPL", pair="AAPL/USD", user_time_zone="Europe/Amsterdam",
    )


def test_base_only_crypto_review_uses_historical_order_pair_not_current_bot_setup():
    row = {"data": {"closed_trades": [{"symbol": "BTC", "bot_id": 9,
        "trading_pair": "BTC/USDT",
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
    assert "Wacht op de sluiting" in _confirmed_asset_lesson(
        row, asset="BTC", pair="BTC/USDT", user_time_zone="Europe/Amsterdam",
        setups=setups,
    )
    row["data"]["closed_trades"][0].pop("trading_pair")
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
        "read_watchlist", "read_confirmed_lessons",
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
            result={"lessons": []} if tool_name == "read_confirmed_lessons" else {},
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


def test_named_asset_filters_only_confirmed_lessons_with_server_selected_asset():
    reader = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="run-7")
    reader.named_personal_asset = "BTC"
    reader.named_personal_pair = "BTC/USDT"
    seen = []

    async def execute_tool(*, user_id, tool_name, selector, **_kwargs):
        seen.append((user_id, tool_name, selector))
        return ToolExecutionResult(
            tool_name=tool_name, status="completed", success=True,
            result={"lessons": []} if tool_name == "read_confirmed_lessons" else {},
            entity_type=tool_name,
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    asyncio.run(reader(FinnResponsesToolCatalog().validate(
        "get_personal_coaching_context", {},
    )))
    assert seen[-1] == (7, "read_confirmed_lessons", {"asset": "BTC", "pair": "BTC/USDT"})
    assert all(selector == {} for _, tool, selector in seen if tool != "read_confirmed_lessons")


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
            tool_name=tool_name, status="completed" if tool_name != "read_confirmed_lessons" else "failed",
            success=tool_name != "read_confirmed_lessons", result={}, entity_type=tool_name,
            error_codes=[] if tool_name != "read_confirmed_lessons" else ["tool_timeout"],
        )

    reader.reads.execute_tool = AsyncMock(side_effect=execute_tool)
    result = asyncio.run(reader(FinnResponsesToolCatalog().validate(
        "get_personal_coaching_context", {},
    )))
    assert len(seen) == 5
    assert result["status"] == "partial"
    assert result["results"][0]["status"] == "completed"
    assert result["results"][-1]["reason"] == "tool_timeout"


@pytest.mark.parametrize("message,expected_asset,expected_pair", [
    ("Wat weet je al van mij als trader?", None, None),
    ("Wat kan ik vandaag het beste doen?", None, None),
    ("Wat heb je uit mijn BTC-trades geleerd?", "BTC", None),
    ("Wat heb je uit mijn BTC/USDT-trades geleerd?", "BTC", "BTC/USDT"),
    ("Wat heb je uit mijn BTC/USDT-trades geleerd, niet BTC/EUR?", "BTC", "BTC/USDT"),
    ("Wat heb je uit mijn BTC/USDT-trades geleerd? BTC/EUR bedoel ik niet.", "BTC", "BTC/USDT"),
])
def test_personal_memory_question_forces_context_before_answer(message, expected_asset, expected_pair):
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
        message=message, instructions=front._model_led_instructions("nl"),
        conversation_context={}, verified_asset=None,
    ))
    assert fake.requests[0]["tool_choice"] == {
        "type": "function", "name": "get_personal_coaching_context",
    }
    assert [call.name for call in calls] == ["get_personal_coaching_context"]
    assert read.named_personal_asset == expected_asset
    assert read.named_personal_pair == expected_pair
    assert result.response.tool_trace[0]["result"]["results"][0]["scope"] == "read_profile"
