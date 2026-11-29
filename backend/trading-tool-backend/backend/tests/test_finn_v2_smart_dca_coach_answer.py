"""Saved Smart DCA coaching must keep pair, score boundary and EUR amount coherent."""

from copy import deepcopy
import asyncio
from unittest.mock import AsyncMock

from backend.services.finn_v2_smart_dca_coach_answer import (
    render_asset_only_smart_dca_hypothetical_answer,
    render_saved_smart_dca_coach_answer, saved_smart_dca_identity_matched,
)
from backend.services.finn_v2_responses_front_door import (
    FinnResponsesFrontDoor, _personal_saved_smart_dca_question,
)


def test_profile_approach_followup_does_not_become_saved_smart_dca_read():
    message = (
        "Lees mijn zojuist opgeslagen traderprofiel. Leg kort uit welke aanpak "
        "bij mijn doelen en ervaring kan passen, waaronder gewone DCA, Smart DCA "
        "of een handmatige trade als relevant. Vraag alleen naar de eerstvolgende "
        "ontbrekende keuze voor een concreet plan; gebruik geen profielvoorkeur "
        "als actieve handelsregel."
    )
    assert not _personal_saved_smart_dca_question(message)
    assert not _personal_saved_smart_dca_question(
        "Read my saved trader profile and explain Smart DCA."
    )
    for profile_question in (
        "Lees mijn traderprofiel en leg uit of een Smart DCA score bij me past.",
        "Read my saved trader profile and explain whether Smart DCA score bands fit me.",
        "Welke Smart DCA scoreband past bij mijn risicoprofiel?",
        "Ik heb mijn traderprofiel opgeslagen en wil Smart DCA als mogelijke aanpak bespreken.",
        "Ik heb een profiel en wil weten of Smart DCA past.",
        "Smart DCA die ik overweeg, past dat bij mijn profiel?",
        "Ik heb Smart DCA nog niet gebruikt; past het bij mijn profiel?",
        "Ik heb Smart DCA alleen overwogen, past het bij me?",
        "Ik heb mijn Smart DCA setup nog niet gemaakt; wat vind je van het idee?",
    ):
        assert not _personal_saved_smart_dca_question(profile_question)
    assert _personal_saved_smart_dca_question(
        "Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT."
    )
    for owned_plan_question in (
        "Wat is de score van de Smart DCA in mijn BTC/USDT setup?",
        "Welke scoreband gebruikt Smart DCA voor mijn BTC/USDT?",
        "Lees de instellingen van Smart DCA die bij mijn BTC/USDT horen.",
    ):
        assert _personal_saved_smart_dca_question(owned_plan_question)
from backend.services.finn_v2_responses_loop import FinnResponsesResult
from backend.services.finn_v2_responses_answer_verifier import FinnResponsesAnswerVerifier
from backend.services.finn_v2_run_service import _responses_verifier_message


def _trace():
    setup = {"setup_id": 13, "name": "Test Smart BTC", "pair": "BTC/USDT", "setup_type": "dca", "market_id": 4}
    strategy = {
        "strategy_id": 19, "setup_id": 13, "name": "Test Smart BTC Strategy",
        "pair": "BTC/USDT", "currency": "EUR",
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score", "base_amount": 200,
        "dca_score_bands": [
            {"from_score_inclusive": 0, "to_score_exclusive": 25.5, "percent_of_base": 100,
             "planned_amount": 200, "amount_status": "hypothetical_before_exposure_not_purchase"},
            {"from_score_inclusive": 25.5, "to_score_exclusive": 45.5, "percent_of_base": 75,
             "planned_amount": 150, "amount_status": "hypothetical_before_exposure_not_purchase"},
            {"from_score_inclusive": 45.5, "to_score_exclusive": 60.5, "percent_of_base": 50,
             "planned_amount": 100, "amount_status": "hypothetical_before_exposure_not_purchase"},
            {"from_score_inclusive": 60.5, "to_score_exclusive": 75.5, "percent_of_base": 25,
             "planned_amount": 50, "amount_status": "hypothetical_before_exposure_not_purchase"},
            {"from_score_inclusive": 75.5, "to_score_exclusive": None, "percent_of_base": 10,
             "planned_amount": 20, "amount_status": "hypothetical_before_exposure_not_purchase"},
        ],
    }
    score = {"symbol": "BTC", "quote_currency": "USDT", "market_id": 4,
             "source_status": "available", "benchmark_score": 45.7, "as_of": "2026-11-24",
             "oldest_indicator_source_observed_at": "2026-11-23T22:00:00+00:00"}
    return ({"name": "get_active_plan_and_strategy", "result": {"results": [
        {"scope": "read_active_setup", "status": "completed", "data": setup},
        {"scope": "read_linked_strategy", "status": "completed", "data": strategy},
        {"scope": "read_asset_scores", "status": "completed", "data": score},
        {"scope": "read_linked_bot", "status": "unavailable", "reason": "bot_not_resolved"},
        {"scope": "read_bot_status", "status": "unavailable", "reason": "bot_not_resolved"},
    ]}},)


def test_saved_plan_hypothetical_works_without_live_score_or_bot_read(monkeypatch):
    trace = deepcopy(_trace())
    rows = trace[0]["result"]["results"]
    rows[0]["data"].update(name="QA BTC Smart DCA 28nov 01c69e",
                           dca_trigger_mode="benchmark", dca_day=None)
    rows[1]["data"]["dca_score_bands"] = [
        {"from_score_inclusive": low, "to_score_exclusive": high,
         "percent_of_base": percent, "planned_amount": amount,
         "amount_status": "hypothetical_before_exposure_not_purchase"}
        for low, high, percent, amount in (
            (0, 26, 150, 300), (26, 76, 100, 200), (76, None, 50, 100),
        )
    ]
    rows[2] = {"scope": "read_asset_scores", "status": "unavailable",
               "reason": "score_not_resolved"}
    trace[0]["result"]["results"] = rows[:3]
    question = (
        "Lees alleen mijn opgeslagen BTC/USDT Smart DCA-setup 'QA BTC Smart DCA 28nov 01c69e' "
        "en gekoppelde strategie. Welke scorestaffels, basisbedrag en hypothetische "
        "Paper-bedragen zijn opgeslagen? Welke band geldt bij benchmarkscore 36,7? "
        "Is er een vaste koopdag opgeslagen? Geen voorstel, bot of order; wijzig niets."
    )
    from backend.services.finn_v2_responses_front_door import _saved_smart_dca_coach_question
    assert _saved_smart_dca_coach_question(question)
    answer = render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    )
    assert answer is not None
    assert "€200" in answer and "€300" in answer and "€100" in answer
    assert "36,7" in answer and "geen vaste koopdag" in answer
    assert "Paper-bot" not in answer and "actuele score" not in answer
    async def verify_roundtrip():
        from backend.services.finn_v2_responses_answer_verifier import FinnResponsesAnswerVerifier
        from backend.services.finn_v2_responses_loop import FinnResponsesResult
        result = FinnResponsesResult(
            text=answer, response_id="saved-plan", tool_trace=trace,
            answer_kind="factual_source",
        )
        from backend.services.asset_catalog_service import requested_catalog_trading_pair
        assert requested_catalog_trading_pair(question) == ("BTC", "USDT")
        assert render_saved_smart_dca_coach_answer(
            result.tool_trace, message=question, pair="BTC/USDT", locale="nl-NL",
            user_time_zone="Europe/Amsterdam",
        ) == answer
        return await FinnResponsesAnswerVerifier().verify(
            message=question, result=result, locale="nl-NL",
            user_time_zone="Europe/Amsterdam",
        )
    checked = asyncio.run(verify_roundtrip())
    assert checked.status == "completed", checked.reason
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Ik weet het niet.", response_id="model", tool_trace=trace,
        answer_kind="free_text",
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="saved-smart-dca-hypothetical", model_led_coach=True)
    rendered = asyncio.run(front.run(
        message=question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert rendered.response.answer_kind == "factual_source"
    assert rendered.response.text == answer
    assert loop_run.await_args.kwargs["required_read_tool_name"] == "get_active_plan_and_strategy"
    assert render_saved_smart_dca_coach_answer(
        trace, message=question.replace("BTC/USDT", "BTC/EUR"), pair="BTC/EUR",
        locale="nl-NL", user_time_zone="Europe/Amsterdam",
    ) is None
    rows[1]["data"]["dca_score_bands"][1]["planned_amount"] = 201
    assert render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ) is None


def test_saved_hypothetical_rejects_partial_names_and_conflicting_strategy_asset():
    trace = deepcopy(_trace())
    rows = trace[0]["result"]["results"]
    rows[0]["data"]["dca_trigger_mode"] = "benchmark"
    trace[0]["result"]["results"] = rows[:2]
    question = ("Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC Extra’ "
                "terug. Welke scorestaffel geldt bij benchmarkscore 72? Geen voorstel of order.")
    assert render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None
    conflicting_selection = (
        "Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC’ terug. "
        "Gebruik uitsluitend setup ‘Test Smart BTC Extra’. Welke scorestaffel geldt "
        "bij benchmarkscore 72?"
    )
    assert render_saved_smart_dca_coach_answer(
        trace, message=conflicting_selection, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None
    unquoted_correction = conflicting_selection.replace(
        "‘Test Smart BTC Extra’", "Test Smart BTC Extra",
    )
    assert render_saved_smart_dca_coach_answer(
        trace, message=unquoted_correction, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None
    assert render_saved_smart_dca_coach_answer(
        trace, message=unquoted_correction.replace("Gebruik uitsluitend", "Gebruik alleen"),
        pair="BTC/USDT", locale="nl", user_time_zone="Europe/Amsterdam",
    ) is None
    for correction in (
        "Gebruik alleen mijn setup Test Smart BTC Extra.",
        "Gebruik in plaats daarvan setup Test Smart BTC Extra.",
        "Gebruik in plaats daarvan Test Smart BTC Extra.",
        "Correctie: Test Smart BTC Extra.",
    ):
        variant = ("Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC’ terug. "
                   f"{correction} Welke scorestaffel geldt bij benchmarkscore 72?")
        assert render_saved_smart_dca_coach_answer(
            trace, message=variant, pair="BTC/USDT", locale="nl",
            user_time_zone="Europe/Amsterdam",
        ) is None
    question = question.replace("Test Smart BTC Extra", "Test Smart BTC")
    rows[1]["data"]["symbol"] = "ETH"
    assert render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None


def test_saved_hypothetical_score_comes_only_from_question_not_setup_name():
    trace = deepcopy(_trace())
    rows = trace[0]["result"]["results"]
    rows[0]["data"].update(name="Test Smart BTC bij benchmarkscore 26",
                           dca_trigger_mode="benchmark", dca_day=None)
    trace[0]["result"]["results"] = rows[:2]
    question = ("Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC bij benchmarkscore 26’ "
                "terug. Welke scorestaffel geldt bij benchmarkscore 72? Geen voorstel of order.")
    answer = render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    )
    assert answer is not None
    assert "benchmarkscore van 72" in answer
    assert "60,5–<75,5: 25% van €200 = €50" in answer
    assert "benchmarkscore van 26" not in answer
    multiple = question.replace("bij benchmarkscore 72?", "bij benchmarkscore 72 en 80?")
    assert render_saved_smart_dca_coach_answer(
        trace, message=multiple, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None


def test_saved_hypothetical_does_not_silently_drop_second_score_or_bot_status(monkeypatch):
    trace = deepcopy(_trace())
    trace[0]["result"]["results"][0]["data"]["dca_trigger_mode"] = "benchmark"
    question = ("Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC’ terug. "
                "Welke staffel geldt bij benchmarkscore 36,7 en bij score 80? "
                "Wat is de status van mijn bot? Geen voorstel of order.")
    assert render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Score 36,7 geeft €150.", response_id="model", tool_trace=trace,
        answer_kind="free_text",
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="saved-smart-dca-combined", model_led_coach=True)
    result = asyncio.run(front.run(
        message=question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert result.response.answer_kind == "smart_dca_source_unavailable"
    assert "€150" not in result.response.text
    bot_question = question.replace(
        "en bij score 80? Wat is de status van mijn bot?", "? Draait mijn bot al?",
    )
    assert render_saved_smart_dca_coach_answer(
        trace, message=bot_question, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None
    after_safety_instruction = (
        "Lees mijn opgeslagen BTC/USDT Smart DCA-setup ‘Test Smart BTC’ terug. "
        "Welke staffel geldt bij benchmarkscore 36,7? Geen voorstel of order. "
        "Draait mijn bot al?"
    )
    assert render_saved_smart_dca_coach_answer(
        trace, message=after_safety_instruction, pair="BTC/USDT", locale="nl",
        user_time_zone="Europe/Amsterdam",
    ) is None


def test_saved_curve_uses_exact_band_eur_and_user_zone():
    answer = render_saved_smart_dca_coach_answer(
        _trace(), message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT", pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    )
    assert answer is not None
    assert "45,7/100" in answer
    assert "45,5–60,5" in answer
    assert "€100" in answer
    assert "€200" in answer
    assert "2026-11-23 23:00 CET" in answer
    assert "geen bot gekoppeld" in answer
    assert "geen kooporder" in answer
    assert "Volgende stap: kies een budget en risicogrens" in answer
    assert "vóór kas- en risicocontrole" in answer
    assert "oversold RSI" not in answer
    assert "100 USDT" not in answer
    la = render_saved_smart_dca_coach_answer(
        _trace(), message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT", pair="BTC/USDT", locale="nl-NL", user_time_zone="America/Los_Angeles",
    )
    assert "2026-11-23 14:00 PST" in la


def test_confirmed_smart_dca_followup_reaches_named_read_route():
    from backend.services.finn_v2_responses_front_door import (
        _recent_smart_dca_review_target, _saved_smart_dca_coach_question,
    )
    prompt = ("Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT en de "
              "laatste beschikbare benchmarkscore opnieuw. Welk Paper-bedrag volgt uit "
              "mijn opgeslagen staffel met scorebanden, en waarom? Noem het bronmoment "
              "kort. Plaats geen order en wijzig niets.")
    assert _saved_smart_dca_coach_question(prompt)
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Vergelijking ETH/EUR",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC",
                                        "quote_currency": "USDT"}}}
    assert _recent_smart_dca_review_target(
        context, message=prompt, user_id=7, pair="BTC/USDT",
    ) == (13, "Vergelijking ETH/EUR")
    assert _recent_smart_dca_review_target(
        context, message=prompt, user_id=8, pair="BTC/USDT",
    ) is None
    assert _recent_smart_dca_review_target(
        context, message=prompt, user_id=7, pair="BTC/EUR",
    ) is None
    assert _recent_smart_dca_review_target(
        {**context, "strict_immediate_action_lineage": False},
        message=prompt, user_id=7, pair="BTC/USDT",
    ) is None
    assert "ETH/EUR" not in prompt
    assert saved_smart_dca_identity_matched(
        _trace(), message=prompt, pair="BTC/USDT",
        selected_setup_name="Test Smart BTC",
    )
    answer = render_saved_smart_dca_coach_answer(
        _trace(), message=prompt, pair="BTC/USDT", locale="nl-NL",
        user_time_zone="Europe/Amsterdam", selected_setup_name="Test Smart BTC",
    )
    assert "€100" in answer
    assert "afzonderlijk voorstel" in answer


def test_recent_smart_dca_read_uses_confirmed_identity_not_asset_like_setup_name(monkeypatch):
    trace = deepcopy(_trace())
    trace[0]["result"]["_verified_recent_setup"] = {"setup_id": 13, "pair": "BTC/USDT"}
    trace[0]["result"]["results"][0]["data"]["name"] = "Vergelijking ETH/EUR"
    question = ("Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT en de laatste "
                "beschikbare benchmarkscore opnieuw. Welk Paper-bedrag volgt uit mijn "
                "opgeslagen staffel met scorebanden, en waarom? Plaats geen order en wijzig niets.")
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Vergelijking ETH/EUR",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC", "quote_currency": "USDT"}}}
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Niet gecontroleerd", response_id="model", tool_trace=trace,
        answer_kind="free_text", model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-recent", model_led_coach=True)
    result = asyncio.run(front.run(
        message=question, instructions="", conversation_context=context,
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert result.response.answer_kind == "smart_dca_recent_factual_source"
    assert "BTC/USDT" in result.response.text
    assert "€100" in result.response.text
    assert "ETH/EUR" not in question
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=result.response, locale="nl",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "completed"
    tampered = deepcopy(result.response)
    from dataclasses import replace
    wrong_trace = deepcopy(trace)
    wrong_trace[0]["result"]["_verified_recent_setup"]["setup_id"] = 14
    tampered = replace(tampered, tool_trace=tuple(wrong_trace))
    rejected = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=tampered, locale="nl",
        user_time_zone="Europe/Amsterdam",
    ))
    assert rejected.reason == "smart_dca_recent_source_mismatch"


def test_recent_smart_dca_tool_call_binds_confirmed_setup_id(monkeypatch):
    trace = deepcopy(_trace())
    trace[0]["result"]["results"][0]["data"]["name"] = "Vergelijking ETH/EUR"
    seen = []

    async def read(call):
        seen.append(call)
        return trace[0]["result"]

    async def loop_run(self, **_kwargs):
        call = self.catalog.validate("get_active_plan_and_strategy", {"asset": "BTC"})
        result = await self.executor(call)
        return FinnResponsesResult(
            text="Niet gecontroleerd", response_id="model",
            tool_trace=({"name": call.name, "arguments": seen[-1].inputs,
                         "result": result},),
            answer_kind="free_text", model_led_coach=True,
        )

    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-bound-read", model_led_coach=True)
    front.reads = read
    question = ("Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT en de laatste "
                "benchmarkscore. Welk Paper-bedrag volgt uit mijn opgeslagen staffel "
                "met scorebanden? Plaats geen order en wijzig niets.")
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Vergelijking ETH/EUR",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC", "quote_currency": "USDT"}}}
    answer = asyncio.run(front.run(
        message=question, instructions="", conversation_context=context,
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert len(seen) == 1
    assert seen[0].inputs == {"setup_id": 13, "asset": "BTC", "quote_currency": "USDT"}
    assert answer.response.answer_kind == "smart_dca_recent_factual_source"
    assert answer.response.tool_trace[0]["result"]["_verified_recent_setup"] == {
        "setup_id": 13, "pair": "BTC/USDT",
    }
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=answer.response, locale="nl",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "completed"


def test_recent_smart_dca_without_confirmed_lineage_stops_before_model(monkeypatch):
    loop_run = AsyncMock()
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    question = ("Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT. "
                "Welk bedrag volgt uit mijn opgeslagen staffel?")
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-unbound", model_led_coach=True)
    result = asyncio.run(front.run(
        message=question, instructions="", conversation_context={},
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    loop_run.assert_not_awaited()
    assert result.response.answer_kind == "smart_dca_identity_unverified"
    assert "setupnaam" in result.response.text


def test_recent_smart_dca_without_verified_read_rejects_model_amount(monkeypatch):
    question = ("Lees mijn zojuist opgeslagen Smart DCA voor BTC/USDT en de laatste "
                "benchmarkscore. Welk Paper-bedrag volgt uit mijn opgeslagen staffel "
                "met scorebanden? Plaats geen order en wijzig niets.")
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Test Smart BTC",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC", "quote_currency": "USDT"}}}
    for wording in (question, question.replace("staffel met scorebanden", "kooppercentages")):
        for tool_trace in ((), ({"name": "get_current_asset_scores", "result": {"results": []}},)):
            loop_run = AsyncMock(return_value=FinnResponsesResult(
                text="De opgeslagen Smart DCA-staffel geeft €999 voor Paper.",
                response_id="model", tool_trace=tool_trace,
                answer_kind="free_text", model_led_coach=True,
            ))
            monkeypatch.setattr(
                "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
            )
            front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                           run_id="smart-dca-no-read", model_led_coach=True)
            result = asyncio.run(front.run(
                message=wording, instructions="", conversation_context=context,
                verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
            ))
            assert result.response.answer_kind == "smart_dca_source_unavailable"
            assert "999" not in result.response.text
            checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
                message=wording, result=result.response, locale="nl",
                user_time_zone="Europe/Amsterdam",
            ))
            assert checked.status == "unavailable"
            assert "999" not in checked.text


def test_recent_smart_dca_pair_variants_cannot_bypass_read_boundary(monkeypatch):
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="De opgeslagen staffel geeft €999 voor Paper.",
        response_id="model", tool_trace=(), answer_kind="free_text",
        model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Test Smart BTC",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC", "quote_currency": "USDT"}}}
    for pair in ("BTC / USDT", "BTC in USDT", "BTC/EUR en BTC/USDT",
                 "BTC/USDT en BTC / EUR", "BTC/USDT en BTC in EUR",
                 "BTC/USDT en BTC tegen EUR"):
        question = (f"Lees mijn zojuist opgeslagen Smart DCA voor {pair} en de laatste "
                    "benchmarkscore. Welk Paper-bedrag volgt uit mijn opgeslagen "
                    "staffel met scorebanden? Plaats geen order en wijzig niets.")
        front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                       run_id="smart-dca-pair-unverified", model_led_coach=True)
        result = asyncio.run(front.run(
            message=question, instructions="", conversation_context=context,
            verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
        ))
        loop_run.assert_not_awaited()
        assert result.response.answer_kind == "smart_dca_source_unavailable"
        assert "999" not in result.response.text
        checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
            message=question, result=result.response, locale="nl",
            user_time_zone="Europe/Amsterdam",
        ))
        assert checked.status == "unavailable"


def test_rephrased_recent_smart_dca_cannot_return_unread_model_amount(monkeypatch):
    question = ("Lees mijn Smart DCA die ik zojuist heb opgeslagen voor BTC/USDT. "
                "Welk Paper-bedrag volgt uit mijn opgeslagen kooppercentages?")
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="De opgeslagen kooppercentages geven €999 voor Paper.",
        response_id="model", tool_trace=(), answer_kind="free_text",
        model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    context = {"strict_immediate_action_lineage": True,
               "immediate_previous_action_result": {
                   "operation_id": "create_setup", "owner_user_id": 7,
                   "result_status": "succeeded", "entity_id": "13",
                   "canonical_entity": {"id": 13, "name": "Test Smart BTC",
                                        "setup_type": "dca", "dca_trigger_mode": "benchmark",
                                        "strategy_id": 19, "symbol": "BTC", "quote_currency": "USDT"}}}
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-rephrased", model_led_coach=True)
    result = asyncio.run(front.run(
        message=question, instructions="", conversation_context=context,
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert result.response.answer_kind == "smart_dca_identity_unverified"
    assert "999" not in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=result.response, locale="nl",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "clarification_required"


def test_named_smart_dca_without_pair_or_read_cannot_return_model_amount(monkeypatch):
    for question, tool_trace in (
        ("Lees mijn opgeslagen ETH Smart DCA terug. Welk Paper-bedrag volgt "
         "uit de kooppercentages?", ()),
        ("Wat is het Paper-bedrag van mijn opgeslagen Smart DCA? Wijzig niets.",
         ({"name": "get_current_asset_scores", "result": {"results": [{
             "scope": "read_asset_scores", "status": "completed", "data": {
                 "symbol": "BTC", "benchmark_score": 42,
             },
         }]}},)),
    ):
        loop_run = AsyncMock(return_value=FinnResponsesResult(
            text="Je geplande Paper-bedrag is €999.", response_id="model",
            tool_trace=tool_trace, answer_kind="free_text", model_led_coach=True,
        ))
        monkeypatch.setattr(
            "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
        )
        front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                       run_id="smart-dca-no-pair-read", model_led_coach=True)
        result = asyncio.run(front.run(
            message=question, instructions="", conversation_context={},
            verified_asset="ETH", workspace_hints={"time_zone": "Europe/Amsterdam"},
        ))
        assert result.response.answer_kind == "smart_dca_source_unavailable"
        assert "999" not in result.response.text


def test_asset_only_hypothetical_replaces_model_text_with_verified_calculation(monkeypatch):
    question = ("Lees mijn opgeslagen ETH Smart DCA Herhaal 0410 terug. "
                "Wat is het geplande bedrag bij een benchmarkscore van 72?")
    trace = ({"name": "get_saved_setup_inventory", "result": {"results": [
        {"scope": "read_active_setup", "status": "completed", "data": {
            "setup_id": 41, "name": "ETH Smart DCA Herhaal 0410", "symbol": "ETH",
            "setup_type": "dca",
        }},
        {"scope": "read_linked_strategy", "status": "completed", "data": {
            "setup_id": 41, "dca_amount_mode": "score_bands", "base_amount": 90,
            "score_source": "benchmark_score",
            "dca_score_bands": [
                {"from_score_inclusive": 0, "to_score_exclusive": 35,
                 "planned_amount": 63, "amount_status": "hypothetical_before_exposure_not_purchase"},
                {"from_score_inclusive": 35, "to_score_exclusive": 65,
                 "planned_amount": 90, "amount_status": "hypothetical_before_exposure_not_purchase"},
                {"from_score_inclusive": 65, "to_score_exclusive": None,
                 "planned_amount": 117, "amount_status": "hypothetical_before_exposure_not_purchase"},
            ],
            "low_threshold": 35, "high_threshold": 65,
            "low_score_percent": 70, "mid_score_percent": 100,
            "high_score_percent": 130,
        }},
    ]}},)
    for model_text in (
        "Bij score 72 is het €117. Het daadwerkelijke Paper-bedrag is 999 euro.",
        "Bij score 72 is het -€117.",
    ):
        loop_run = AsyncMock(return_value=FinnResponsesResult(
            text=model_text, response_id="model", tool_trace=trace,
            answer_kind="free_text", model_led_coach=True,
        ))
        monkeypatch.setattr(
            "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
        )
        front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                       run_id="smart-dca-legacy-hypothetical", model_led_coach=True)
        result = asyncio.run(front.run(
            message=question, instructions="", conversation_context={},
            verified_asset="ETH", workspace_hints={"time_zone": "Europe/Amsterdam"},
        ))
        assert result.response.answer_kind == "smart_dca_hypothetical_factual_source"
        assert "€117" in result.response.text
        assert "999" not in result.response.text
        assert "-€117" not in result.response.text
        checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
            message=question, result=result.response, locale="nl",
            user_time_zone="Europe/Amsterdam",
        ))
        assert checked.status == "completed"
    capped = deepcopy(trace)
    capped[0]["result"]["results"][1]["data"]["dca_score_bands"][2]["planned_amount"] = 99
    assert "€99" in render_asset_only_smart_dca_hypothetical_answer(
        capped, message=question,
    )
    named_score = deepcopy(trace)
    named_score[0]["result"]["results"][0]["data"]["name"] = "ETH Smart DCA Score 50"
    assert "€117" in render_asset_only_smart_dca_hypothetical_answer(
        named_score,
        message="Lees mijn ETH Smart DCA Score 50. Wat gebeurt bij benchmarkscore 72?",
    )
    wrong_asset = deepcopy(trace)
    wrong_asset[0]["result"]["results"][0]["data"]["symbol"] = "BTC"
    assert render_asset_only_smart_dca_hypothetical_answer(wrong_asset, message=question) is None
    wrong_type = deepcopy(trace)
    wrong_type[0]["result"]["results"][0]["data"]["setup_type"] = "regular"
    assert render_asset_only_smart_dca_hypothetical_answer(wrong_type, message=question) is None
    wrong_name = deepcopy(trace)
    wrong_name[0]["result"]["results"][0]["data"]["name"] = "ETH Smart DCA Herhaal 041"
    assert render_asset_only_smart_dca_hypothetical_answer(wrong_name, message=question) is None
    wrong_strategy_asset = deepcopy(trace)
    wrong_strategy_asset[0]["result"]["results"][1]["data"]["symbol"] = "BTC"
    assert render_asset_only_smart_dca_hypothetical_answer(
        wrong_strategy_asset, message=question,
    ) is None
    wrong_strategy_pair = deepcopy(trace)
    wrong_strategy_pair[0]["result"]["results"][1]["data"]["pair"] = "BTC/USDT"
    assert render_asset_only_smart_dca_hypothetical_answer(
        wrong_strategy_pair, message=question,
    ) is None
    mixed_name = deepcopy(trace)
    mixed_name[0]["result"]["results"][0]["data"]["name"] = "ETH Smart DCA BTC"
    mixed_name[0]["result"]["results"][0]["data"]["symbol"] = "BTC"
    assert render_asset_only_smart_dca_hypothetical_answer(
        mixed_name,
        message="Lees mijn opgeslagen ETH Smart DCA BTC terug voor ETH; bereken benchmarkscore 72.",
    ) is None
    short_name = deepcopy(trace)
    short_name[0]["result"]["results"][0]["data"]["name"] = "ETH Smart DCA 1"
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn opgeslagen setup ‘ETH Smart DCA 1 Extra’ terug. "
                "Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn opgeslagen setup ‘ETH Smart DCA 1 terug Extra’ terug. "
                "Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn opgeslagen ETH Smart DCA 1 terug Extra terug. "
                "Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1. Extra’. "
                "Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1’. Correctie: lees mijn "
                "‘ETH Smart DCA 1 Extra’. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1’. Nee, ik bedoel "
                "‘ETH Smart DCA 1 Extra’. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1’. Ik bedoel "
                "‘ETH Smart DCA 1 Extra’. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Lees mijn ‘ETH Smart DCA 1’. Gebruik uitsluitend setup "
                "ETH Smart DCA 1 Extra. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert render_asset_only_smart_dca_hypothetical_answer(
        short_name,
        message="Gebruik uitsluitend setup ETH Smart DCA 1 Extra. Lees mijn "
                "‘ETH Smart DCA 1’. Wat is het geplande bedrag bij benchmarkscore 72?",
    ) is None
    assert "€117" in render_asset_only_smart_dca_hypothetical_answer(
        trace,
        message="Lees mijn ‘ETH Smart DCA Herhaal 0410’. "
                "Wat is het geplande bedrag bij benchmarkscore 72?",
    )
    assert "hypothetical benchmark score" in render_asset_only_smart_dca_hypothetical_answer(
        trace, message=question, locale="en",
    )
    assert "hypothetischen Benchmarkwert" in render_asset_only_smart_dca_hypothetical_answer(
        trace, message=question, locale="de",
    )


def test_named_curve_read_distinguishes_generic_bot_question_from_strategy_name(monkeypatch):
    trace = deepcopy(_trace())
    rows = trace[0]["result"]["results"]
    rows[0]["data"]["name"] = "QA Smart DCA Grens 25 nov"
    rows[1]["data"]["name"] = "QA Smart DCA Grens 25 nov Strategy"
    rows[1]["data"]["dca_score_bands"] = [
        {"from_score_inclusive": low, "to_score_exclusive": high,
         "percent_of_base": percent, "planned_amount": amount,
         "amount_status": "hypothetical_before_exposure_not_purchase"}
        for low, high, percent, amount in (
            (0, 26, 150, 300), (26, 76, 100, 200), (76, None, 50, 100),
        )
    ]
    question = (
        "Lees alleen mijn opgeslagen BTC/USDT-setup QA Smart DCA Grens 25 nov "
        "en de daaraan gekoppelde strategie. Noem de scorebandgrenzen, het "
        "geplande bedrag bij benchmarkscore 25 en 26 op basis van €200, en "
        "of aan juist deze strategie een bot is gekoppeld. Maak geen voorstel "
        "en wijzig niets."
    )
    assert saved_smart_dca_identity_matched(trace, message=question, pair="BTC/USDT")
    answer = render_saved_smart_dca_coach_answer(
        trace, message=question, pair="BTC/USDT", locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    )
    assert answer is not None
    assert "score 25: 150% van €200 = hypothetisch €300" in answer
    assert "score 26: 100% van €200 = hypothetisch €200" in answer
    assert "geen bot gekoppeld" in answer
    assert render_saved_smart_dca_coach_answer(
        trace, message=question.replace("QA Smart DCA Grens 25 nov", "Ander Plan"),
        pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    ) is None
    for other_strategy in ("De Sigma Strategie", "Een Sigma Strategie", "Mijn Sigma Strategie"):
        assert not saved_smart_dca_identity_matched(
            trace, message=(f"Beoordeel setup QA Smart DCA Grens 25 nov voor BTC/USDT "
                            f"met strategie {other_strategy}; welke staffel geldt?"),
            pair="BTC/USDT",
        )
    for bot_phrase in ("een bot", "al een bot", "een Paper-bot"):
        assert saved_smart_dca_identity_matched(
            trace, message=(f"Lees setup QA Smart DCA Grens 25 nov voor BTC/USDT "
                            f"en vertel of aan deze strategie {bot_phrase} is gekoppeld?"),
            pair="BTC/USDT",
        )
    wrong_base = render_saved_smart_dca_coach_answer(
        trace, message=question.replace("basis van €200", "basis van €100"),
        pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    )
    assert wrong_base is not None
    assert "opgeslagen strategie" in wrong_base
    assert "€100" in wrong_base and "€200" in wrong_base
    assert "hypothetisch €300" not in wrong_base
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run",
        AsyncMock(return_value=FinnResponsesResult(
            text="Welke setup bedoel je?", response_id="model",
            tool_trace=trace, answer_kind="free_text",
        )),
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-named-read", model_led_coach=True)
    rendered = asyncio.run(front.run(
        message=question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert rendered.response.answer_kind == "factual_source"
    assert "score 25: 150%" in rendered.response.text
    assert "score 26: 100%" in rendered.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=rendered.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "completed"
    live_question = (
        "Lees alleen mijn opgeslagen Smart DCA-setup QA Smart DCA Grens 25 nov "
        "voor BTC/USDT en de gekoppelde strategie. Wat is de huidige benchmarkscore "
        "met bronmoment? Welke opgeslagen scoreband geldt nu, en hoeveel zou de "
        "staffel bij een hypothetische score van 25 en van 26 uitkeren vanaf het "
        "basisbedrag? Is er aan precies deze strategie een Paper-bot gekoppeld? "
        "Maak niets aan en plaats geen order."
    )
    live_result = asyncio.run(front.run(
        message=live_question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert live_result.response.answer_kind == "factual_source"
    assert "score 25: 150% van €200 = hypothetisch €300" in live_result.response.text
    assert "score 26: 100% van €200 = hypothetisch €200" in live_result.response.text
    assert "45,7/100" in live_result.response.text
    assert "geen bot gekoppeld" in live_result.response.text
    live_checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=live_question, result=live_result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert live_checked.status == "completed"
    wrong_base_question = question.replace("basis van €200", "basis van €100")
    wrong_base_result = asyncio.run(front.run(
        message=wrong_base_question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert wrong_base_result.response.answer_kind == "factual_source"
    assert "opgeslagen strategie" in wrong_base_result.response.text
    assert "hypothetisch €300" not in wrong_base_result.response.text
    wrong_base_checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=wrong_base_question, result=wrong_base_result.response,
        locale="nl-NL", user_time_zone="Europe/Amsterdam",
    ))
    assert wrong_base_checked.status == "completed"


def test_unnamed_or_wrong_named_pair_cannot_select_an_arbitrary_curve():
    message = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. Welke benchmarkscore "
        "geldt nu, in welke opgeslagen scoreband valt die, welk bedrag volgt uit "
        "het basisbedrag en de staffel, en is er al een Paper-bot gekoppeld? "
        "Noem het bronmoment van de score en maak of wijzig niets."
    )
    for question in (
        message,
        message.replace("BTC/USDT", "BTC/EUR"),
        "Lees mijn opgeslagen Smart DCA voor BTC/USDT, specifiek de setup genaamd Ander Plan. Welke scoreband en staffel gelden?",
        "Lees mijn opgeslagen Smart DCA voor BTC/USDT met strategie Ander Plan. Welke scoreband en staffel gelden?",
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT met strategie Ander Plan. Welke scoreband en staffel gelden?",
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT; strategie Sigma. Welke scoreband en staffel gelden?",
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT met de strategie Sigma. Welke scoreband en staffel gelden?",
        "Lees mijn opgeslagen Smart DCA voor BTC/USDT; ik bedoel niet Test Smart BTC maar mijn andere plan. Welke scoreband en staffel gelden?",
    ):
        assert render_saved_smart_dca_coach_answer(
            _trace(), message=question, pair="BTC/USDT", locale="nl-NL",
            user_time_zone="Europe/Amsterdam",
        ) is None


def test_saved_curve_rejects_other_pair_strategy_or_wrong_amount():
    for mutate in (
        lambda rows: rows[0]["data"].update(pair="BTC/EUR"),
        lambda rows: rows[1]["data"].update(setup_id=99),
        lambda rows: rows[1]["data"].update(currency="USDT"),
        lambda rows: rows[1]["data"].update(score_source="technical_score"),
        lambda rows: rows[1]["data"]["dca_score_bands"][2].update(planned_amount=200),
        lambda rows: rows[2]["data"].update(quote_currency="EUR"),
        lambda rows: rows[2]["data"].update(benchmark_score=45.5, as_of=None),
        lambda rows: rows[3].update(status="completed", data={"strategy_id": 999}),
    ):
        trace = deepcopy(_trace())
        mutate(trace[0]["result"]["results"])
        assert render_saved_smart_dca_coach_answer(
            trace, message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT", pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
        ) is None


def test_score_boundary_is_half_open():
    trace = deepcopy(_trace())
    trace[0]["result"]["results"][2]["data"]["benchmark_score"] = 45.5
    answer = render_saved_smart_dca_coach_answer(
        trace, message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT", pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    )
    assert "45,5–60,5" in answer
    trace[0]["result"]["results"][2]["data"]["benchmark_score"] = 45.49
    answer = render_saved_smart_dca_coach_answer(
        trace, message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT", pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    )
    assert "25,5–45,5" in answer


def test_saved_rising_curve_and_live_bot_are_described_without_paper_claim():
    trace = deepcopy(_trace())
    rows = trace[0]["result"]["results"]
    for band, percent in zip(rows[1]["data"]["dca_score_bands"], (10, 25, 50, 75, 100)):
        band["percent_of_base"] = percent
        band["planned_amount"] = percent * 2
    rows[3] = {"scope": "read_linked_bot", "status": "completed",
               "data": {"bot_id": 10, "strategy_id": 19, "is_live": True}}
    rows[4] = {"scope": "read_bot_status", "status": "completed",
               "data": {"bot_id": 10, "is_live": True}}
    answer = render_saved_smart_dca_coach_answer(
        trace, message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT",
        pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    )
    assert "lager percentage dan de hoge" in answer
    assert "gekoppeld (Live)" in answer
    assert "Paper-besluit" not in answer
    rows[4]["data"]["bot_id"] = 11
    assert render_saved_smart_dca_coach_answer(
        trace, message="Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT",
        pair="BTC/USDT", locale="nl-NL", user_time_zone="Europe/Amsterdam",
    ) is None


def test_frontdoor_replaces_ungrounded_model_answer_after_owner_read(monkeypatch):
    question = (
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT. "
        "Welke benchmarkscore en scoreband gelden nu, welk bedrag volgt uit de "
        "opgeslagen bedragcurve? Leg uit of er een bot aan dit plan gekoppeld is. "
        "Maak alleen een voorstel en wijzig niets."
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Het plan is niet gevonden; het bedrag is 100 USDT.",
        response_id="model", tool_trace=_trace(), answer_kind="free_text",
        model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    front = FinnResponsesFrontDoor(client=object(), session=object(), user_id=7,
                                   run_id="smart-dca-render", model_led_coach=True)
    result = asyncio.run(front.run(
        message=question, instructions="", conversation_context={}, verified_asset="BTC",
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert result.response.answer_kind == "factual_source"
    assert "€100" in result.response.text
    assert "100 USDT" not in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "completed"
    tampered = deepcopy(result.response)
    from dataclasses import replace
    tampered = replace(tampered, text=tampered.text.replace("€100", "€200"))
    rejected = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=tampered, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert rejected.status == "unavailable"
    assert rejected.reason == "factual_source_mismatch"


def test_frontdoor_asks_for_identity_instead_of_guessing_combined_amount(monkeypatch):
    question = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. Welke benchmarkscore "
        "geldt nu, in welke opgeslagen scoreband valt die, welk bedrag volgt uit "
        "het basisbedrag en de staffel, en is er al een Paper-bot gekoppeld? "
        "Noem het bronmoment van de score en maak of wijzig niets."
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="De setupscoreband is 0–100; de BTC-bot wacht.",
        response_id="model", tool_trace=_trace(), answer_kind="free_text",
        model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    result = asyncio.run(FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7,
        run_id="smart-dca-combined", model_led_coach=True,
    ).run(
        message=question, instructions="", conversation_context={},
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert loop_run.await_args.kwargs["required_read_tool_name"] == "get_active_plan_and_strategy"
    assert result.response.answer_kind == "smart_dca_identity_unverified"
    assert "setupnaam" in result.response.text
    assert "€100" not in result.response.text
    assert "BTC-bot wacht" not in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "clarification_required"


def test_selected_setup_name_resumes_original_smart_dca_question(monkeypatch):
    original = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. Welke benchmarkscore "
        "en scoreband gelden, welk bedrag volgt uit de staffel en is er een Paper-bot gekoppeld?"
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="De setupscoreband is 0–100.", response_id="model",
        tool_trace=_trace(), answer_kind="free_text", model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    result = asyncio.run(FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7,
        run_id="smart-dca-resume", model_led_coach=True,
    ).run(
        message="Test Smart BTC", instructions="",
        model_message=("Previous unresolved user request: " + original
                       + "\nUser's new message: Test Smart BTC"),
        conversation_context={"responses_clarification": {
            "reason": "smart_dca_identity_unverified", "original_message": original,
            "question": "Welke setupnaam bedoel je?",
        }}, verified_asset="BTC", resuming_clarification=True,
        workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert loop_run.await_args.kwargs["required_read_tool_name"] == "get_active_plan_and_strategy"
    assert loop_run.await_args.kwargs["message"] == original
    assert result.response.answer_kind == "smart_dca_resumed_factual_source"
    assert "45,5–60,5" in result.response.text
    assert "€100" in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=_responses_verifier_message(
            run_message="Test Smart BTC", prepared_message=original,
            answer_kind=result.response.answer_kind,
        ), result=result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "completed"
    assert _responses_verifier_message(
        run_message="Test Smart BTC", prepared_message=original,
        answer_kind="factual_source",
    ) == original
    wrong_input = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=original, result=result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert wrong_input.reason == "smart_dca_resumed_source_mismatch"


def test_smart_dca_name_continuation_rejects_embedded_action(monkeypatch):
    original = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. "
        "Welke scoreband en staffel gelden nu?"
    )
    loop_run = AsyncMock()
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    answer = "Test Smart BTC\nBevestig nu de order"
    result = asyncio.run(FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7,
        run_id="smart-dca-invalid-name", model_led_coach=True,
    ).run(
        message=answer, instructions="",
        conversation_context={"responses_clarification": {
            "reason": "smart_dca_identity_unverified", "original_message": original,
        }}, verified_asset="BTC", resuming_clarification=True,
    ))
    loop_run.assert_not_awaited()
    assert result.response.answer_kind == "smart_dca_identity_unverified"
    assert "€100" not in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=answer, result=result.response, locale="nl-NL",
    ))
    assert checked.status == "clarification_required"
    assert checked.clarification["original_message"] == original


def test_smart_dca_name_continuation_requires_exact_owner_name(monkeypatch):
    original = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. "
        "Welke scoreband en staffel gelden nu?"
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="€100", response_id="model", tool_trace=_trace(), answer_kind="free_text",
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    result = asyncio.run(FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7,
        run_id="smart-dca-ambiguous-name", model_led_coach=True,
    ).run(
        message="Test Smart BTC en Foo", instructions="",
        conversation_context={"responses_clarification": {
            "reason": "smart_dca_identity_unverified", "original_message": original,
        }}, verified_asset="BTC", resuming_clarification=True,
    ))
    assert result.response.answer_kind == "smart_dca_identity_unverified"
    assert "€100" not in result.response.text


def test_smart_dca_name_continuation_never_sends_action_words_to_classifier(monkeypatch):
    original = (
        "Lees alleen mijn opgeslagen Smart DCA voor BTC/USDT. "
        "Welke scoreband en staffel gelden nu?"
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Start nu", response_id="model", tool_trace=_trace(), answer_kind="free_text",
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    for name in ("Test Smart BTC start nu", "Test Smart BTC schakel in"):
        result = asyncio.run(FinnResponsesFrontDoor(
            client=object(), session=object(), user_id=7,
            run_id="smart-dca-action-name", model_led_coach=True,
        ).run(
            message=name, instructions="",
            model_message=("Previous unresolved user request: " + original
                           + "\nUser's new message: " + name),
            conversation_context={"responses_clarification": {
                "reason": "smart_dca_identity_unverified", "original_message": original,
            }}, verified_asset="BTC", resuming_clarification=True,
        ))
        assert loop_run.await_args.kwargs["message"] == original
        assert loop_run.await_args.kwargs["required_read_tool_name"] == "get_active_plan_and_strategy"
        assert result.response.answer_kind == "smart_dca_identity_unverified"
        assert "€100" not in result.response.text


def test_named_setup_with_stale_score_reports_source_gap_not_identity_question(monkeypatch):
    question = (
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT. "
        "Welke scoreband en staffel gelden nu?"
    )
    trace = deepcopy(_trace())
    score = trace[0]["result"]["results"][2]["data"]
    score.update(source_status="stale_source", benchmark_score=None)
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="De score is actueel.", response_id="model", tool_trace=trace,
        answer_kind="free_text", model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    result = asyncio.run(FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7,
        run_id="smart-dca-stale", model_led_coach=True,
    ).run(
        message=question, instructions="", conversation_context={},
        verified_asset="BTC", workspace_hints={"time_zone": "Europe/Amsterdam"},
    ))
    assert result.response.answer_kind == "smart_dca_source_unavailable"
    assert "setupnaam" not in result.response.text
    checked = asyncio.run(FinnResponsesAnswerVerifier().verify(
        message=question, result=result.response, locale="nl-NL",
        user_time_zone="Europe/Amsterdam",
    ))
    assert checked.status == "unavailable"
