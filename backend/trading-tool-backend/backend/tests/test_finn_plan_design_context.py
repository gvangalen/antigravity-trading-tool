import asyncio
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from backend.domain.finn_dca_plan_contract import (
    dca_automation_capabilities, is_confirmed_dca_amount_rule, split_confirmed_dca_plan,
)
from backend.engine.curve_engine import calculate_position_size
from backend.services.finn_v2_plan_design_context import (
    advance_plan_design_focus, remember_unsaved_design,
    requests_execution_capability_question, is_new_separate_setup_request,
    supersedes_guided_setup,
    is_explicit_saved_plan_read, asks_why_guided_signal_needs_entry,
)


def test_separate_setup_focus_survives_followups_and_expires():
    context = {"active_guided_operation": {"operation_id": "create_strategy"}}
    assert advance_plan_design_focus(context, "Maar dit moet een nieuwe setup worden, los van de oude")
    assert context["plan_design_focus"]["kind"] == "new_separate_setup"
    for message in ("Ja, hoe werkt dit op dit platform?", "En welke opties heb ik?", "Geef een naamidee"):
        assert advance_plan_design_focus(context, message)
        assert context["plan_design_focus"]["kind"] == "new_separate_setup"
    assert advance_plan_design_focus(context, "Lees mijn opgeslagen BTC-plan terug")
    assert "plan_design_focus" not in context


def test_explicit_new_parent_is_distinct_from_a_new_strategy_on_saved_parent():
    assert is_new_separate_setup_request("Nee, ik bedoel een nieuwe aparte setup voor AAPL")
    assert is_new_separate_setup_request("We bespreken een nieuwe opzet los van BTC")
    assert not is_new_separate_setup_request("Voeg een nieuwe strategie aan mijn BTC-setup toe")
    assert is_new_separate_setup_request(
        "Ik wil een NIEUW, APART BTC/EUR-DCA-plan ontwerpen; het oude plan is achtergrond."
    )
    assert is_new_separate_setup_request(
        "For this new, separate BTC/EUR DCA idea, let's explore a trendline rule."
    )


def test_same_guided_trade_concept_survives_readback_and_proposal_request():
    guided = {"operation_id": "create_setup", "collected_inputs": {
        "symbol": "BTC", "quote_currency": "EUR", "setup_type": "trade",
        "entry_signal": {"reference": {"kind": "sma", "period": 50}},
    }}
    assert not supersedes_guided_setup(
        "Voordat ik een naam kies: welke velden heb je voor dit nieuwe concept onthouden?", guided,
    )
    assert not supersedes_guided_setup(
        "Maak nu alleen de conceptvoorstelkaart voor de aparte BTC/EUR trade-setup.", guided,
    )
    assert supersedes_guided_setup("Nee, ik bedoel een nieuwe aparte setup voor AAPL", guided)
    assert supersedes_guided_setup("Maak een nieuw plan voor aapl", guided)
    assert supersedes_guided_setup("Maak een nieuwe ETH/EUR trade-setup", guided)


def test_plan_design_focus_does_not_bind_an_ordinary_saved_plan_read():
    context = {}
    assert not advance_plan_design_focus(context, "Wat staat in mijn bestaande BTC-setup?")
    assert "plan_design_focus" not in context
    assert is_explicit_saved_plan_read("Wat waren ritme en bedrag van mijn opgeslagen QA BTC EUR-plan?")
    assert not is_explicit_saved_plan_read("Het oude plan is alleen achtergrond voor een nieuw plan")


def test_read_only_fomo_plan_questions_bypass_capability_explainer():
    first = ("Ik wil vandaag uit FOMO extra AAPL bijkopen. Wat zegt mijn opgeslagen "
             "plan samen met de huidige Markt-, Macro- en Technisch-bewijzen, mijn "
             "Paper-positie en botlimiet? Mag ik dit als instapsignaal zien? "
             "Alleen coachen, niets voorstellen of uitvoeren.")
    followup = ("Met deze bevestigde feiten: als ik nu uit FOMO €400 AAPL wil "
                "bijkopen, welke stap past bij mijn plan? Leg uit zonder "
                "koopvoorstel of uitvoering.")
    assert not requests_execution_capability_question(first, {})
    assert not requests_execution_capability_question(
        followup, {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )
    assert requests_execution_capability_question(
        "Kan mijn plan een automatische FOMO-bijkoop uitvoeren?", {},
    )


@pytest.mark.parametrize("question", [
    "kan je mij vertellen wat mijn trader profiel zegt?",
    "Kan je mijn traderprofiel uitlezen?",
    "Can you tell me what my trader profile says?",
    "Kannst du mir zeigen, was mein Traderprofil sagt?",
])
def test_saved_trader_profile_read_bypasses_capability_explainer(question):
    assert not requests_execution_capability_question(question, {})
    assert not requests_execution_capability_question(
        question, {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )


def test_two_saved_plan_checks_bypass_capability_explainer():
    question = (
        "Dus moet ik alleen wachten, of kan ik mijn voorbereiding vandaag zinvol verbeteren? "
        "Geef voor AAPL en BTC/EUR elk één concrete controle die past bij mijn opgeslagen "
        "trade-opzet. Ik wil geen wijziging of order."
    )
    assert not requests_execution_capability_question(question, {})
    assert not requests_execution_capability_question(
        question, {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )
    assert requests_execution_capability_question(
        "Kan mijn opgeslagen BTC-plan automatisch een order plaatsen?", {},
    )


@pytest.mark.parametrize("question", [
    "Wat kan ik nu concreet controleren in mijn opgeslagen BTC/EUR-plan? Lees alleen; wijzig niets.",
    "Wat kan ik nu concreet controleren in mijn opgeslagen BTC/USDT-plan Test Smart BTC? Betrek mijn risicostijl; lees alleen en wijzig niets.",
    "Wat kan ik nu concreet controleren in mijn opgeslagen SPY-plan? Betrek mijn risicostijl en benchmark; lees alleen en wijzig niets.",
    "Wat kan ik nu concreet controleren in mijn opgeslagen AAPL-plan? Lees alleen; wijzig niets.",
])
def test_saved_asset_plan_coaching_never_becomes_capability_copy(question):
    assert is_explicit_saved_plan_read(question)
    assert not requests_execution_capability_question(question, {})
    assert not requests_execution_capability_question(
        question, {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )


def test_unsaved_design_remains_separate_from_saved_plan_until_scope_is_chosen():
    context = {}
    assert remember_unsaved_design(context)
    assert context["plan_design_focus"]["kind"] == "unsaved_capability_design"
    assert advance_plan_design_focus(context, "Smart BTC test 200ma")
    assert context["plan_design_focus"]["kind"] == "unsaved_capability_design"
    assert advance_plan_design_focus(context, "Ik bedoel een nieuwe, aparte setup")
    assert context["plan_design_focus"]["kind"] == "new_separate_setup"
    assert not remember_unsaved_design(context)


def test_model_capabilities_match_confirmed_dca_amount_contract():
    facts = dca_automation_capabilities()
    assert facts["supported_amount_modes"] == ("fixed", "score_bands")
    assert facts["minimum_score_band_percent"] > 0
    assert facts["score_band_percent_orders"] == ("nondecreasing", "nonincreasing")
    assert "benchmark" in facts["supported_trigger_modes"]
    assert facts["score_band_amount_count"] == 5
    assert facts["legacy_score_band_amount_count"] == 3
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC test", "dca_amount_mode": "score_bands",
        "base_amount": 100, "score_source": "benchmark_score",
        "low_threshold": 40, "high_threshold": 70,
        "low_score_percent": 50, "mid_score_percent": 100,
        "high_score_percent": 150,
    })
    assert strategy["decision_curve"]["input"] in facts["score_band_input"]
    assert strategy["decision_curve"]["interpolation"] == facts["score_band_interpolation"]
    assert facts["score_band_input"] == ("benchmark_score",)
    assert facts["score_band_interpolation"] == "step"


def test_five_benchmark_zones_size_at_the_same_rounded_boundaries_as_analysis():
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC zones", "dca_amount_mode": "score_bands",
        "base_amount": 100, "score_source": "benchmark_score",
        "benchmark_zone_percents": [150, 125, 100, 75, 50],
    })
    curve = strategy["decision_curve"]
    assert [point["x"] for point in curve["points"]] == [0, 25.5, 45.5, 60.5, 75.5]
    for score, expected in ((25.49, 150), (25.5, 125), (45.49, 125),
                            (45.5, 100), (60.5, 75), (75.5, 50), (100, 50)):
        assert calculate_position_size(100, curve, score) == expected
    assert is_confirmed_dca_amount_rule({"setup_type": "dca", **strategy})


@pytest.mark.parametrize("zones", [[150, 125, 100, 75], [150, 125, 100, 75, 4],
                                    [150, 125, 130, 75, 50], [150, 125, 100, 125, 50]])
def test_five_zone_contract_rejects_incomplete_unsafe_or_nonmonotonic_amounts(zones):
    with pytest.raises(ValueError):
        split_confirmed_dca_plan({
            "setup_type": "dca", "name": "BTC zones", "dca_amount_mode": "score_bands",
            "base_amount": 100, "score_source": "benchmark_score",
            "benchmark_zone_percents": zones,
        })


def test_generic_capability_questions_include_ma_and_trendline_designs():
    assert not requests_execution_capability_question(
        "Wat kan ik uit mijn laatste Paper-trade leren?",
    )
    assert not requests_execution_capability_question(
        "What can I learn from my latest Paper trade?",
        {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )
    assert not requests_execution_capability_question(
        "Wat kan ik leren van mijn meest recente Paper-trade?",
    )
    assert not requests_execution_capability_question(
        "Wat kan ik uit mijn laatste Paper-trade leren en kan mijn bot automatisch "
        "verkopen zodra een trendlijn breekt?",
    )
    assert requests_execution_capability_question(
        "Kan mijn Paper-trade automatisch verkopen boven een trendlijn?",
    )
    paper_account_question = (
        "Hoeveel AAPL-positie heb ik nu werkelijk open, wat is mijn Paper-kassaldo, "
        "en betekent mijn botbudget van €400 dat ik €400 extra kan kopen? "
        "Geef alleen bevestigde bedragen en benoem ontbrekende risico-informatie."
    )
    assert not requests_execution_capability_question(paper_account_question)
    assert not requests_execution_capability_question(
        paper_account_question, {"plan_design_focus": {"kind": "new_separate_setup"}},
    )
    assert not requests_execution_capability_question(
        "Antwoord in het Nederlands. " + paper_account_question,
    )
    assert not requests_execution_capability_question(
        "Ik bedoel voor de handmatige €10-koop mijn opgeslagen BTC/EUR-plan. "
        "Kun je de actuele score, relevante bronmomenten en laatste BTC-botbeslissing "
        "controleren en zeggen of de koop binnen het plan valt? Geen actie uitvoeren."
    )
    assert not requests_execution_capability_question(
        "Kun je mijn huidige ETH/EUR-score en laatste botbeslissing controleren?"
    )
    assert not requests_execution_capability_question(
        "Can you check the current AAPL price and latest bot decision against my saved plan?"
    )
    assert not requests_execution_capability_question(
        "In het AAPL-dagrapport staat een 50-daags gemiddelde. Leg dat naast wat "
        "Analyse nu voor dezelfde indicator kan lezen. Gaat het om een nieuwe koersdag "
        "of om een latere revisie/uitlezing van dezelfde broncandle? "
        "Noem beide waarden en de drie relevante momenten. Doe geen voorstel of wijziging."
    )
    assert not requests_execution_capability_question(
        "Kan Analyse nu de RSI voor ETH/EUR lezen en die met mijn dagrapport vergelijken?"
    )
    assert requests_execution_capability_question(
        "Kan mijn dagrapport de huidige MA50 als uitvoerbare regel gebruiken?"
    )
    assert not requests_execution_capability_question(
        "Noem het SMA50 Doorloop QA. Vaste uitvoering, gebalanceerd risico, "
        "entry €68000, stop-loss €60000 en target €80000.",
        {"plan_design_focus": {"kind": "new_separate_setup"}},
    )
    assert requests_execution_capability_question(
        "Kan Smart DCA met een percentage aan de hand van de 200ma?"
    )
    assert requests_execution_capability_question(
        "BTC/EUR. Voor dit nieuwe plan: koop juist méér naarmate de koers verder onder de MA200 ligt, vloeiend oplopend. Kan dat?",
        {"plan_design_focus": {"kind": "new_separate_setup"}},
    )
    assert requests_execution_capability_question(
        "Kan een trendline-breakout automatisch een koop en een stop activeren?",
    )
    assert not requests_execution_capability_question("Wat is de MA200-waarde vandaag?")
    assert not requests_execution_capability_question("Kan je mijn opgeslagen plan toelichten?")
    assert not requests_execution_capability_question(
        "Wat kan ik van deze bevestigde les leren? Herhaal de les en zeg "
        "of mijn oorspronkelijke plan is vastgelegd. Alleen sparren."
    )
    assert requests_execution_capability_question(
        "Kan mijn DCA-strategie deze aankoop iedere week herhalen?"
    )
    assert requests_execution_capability_question(
        "Kan mijn opgeslagen BTC-plan automatisch verkopen boven een trendlijn?"
    )
    assert not requests_execution_capability_question("Maak een vaste DCA voor ETH op maandag")
    assert not requests_execution_capability_question(
        "Maak voor Matrix Strategy Parent een strategie met vaste uitvoering van 100 euro"
    )
    assert not requests_execution_capability_question("Kan je mijn BTC-plan aanpassen?")
    assert not requests_execution_capability_question("Can you update my DCA strategy?")
    assert requests_execution_capability_question("Can this execute automatically?", {
        "plan_design_focus": {"kind": "new_separate_setup"},
    })
    assert requests_execution_capability_question(
        "Koop juist méér naarmate BTC/EUR verder onder de MA200 ligt, met een vloeiend "
        "oplopend bedrag. Kan FINN die regel echt als uitvoerbare DCA instellen?",
        {"plan_design_focus": {"kind": "new_separate_setup"}},
    )
    assert requests_execution_capability_question(
        "For this new, separate BTC/EUR DCA idea, can the purchase amount vary "
        "continuously with distance below MA200, with zero at the line and an "
        "automatic sale above it? Answer only what can actually be executed."
    )
    assert requests_execution_capability_question(
        "Kann der Kaufbetrag stufenlos mit dem Abstand unter einer Trendlinie steigen?"
    )
    assert requests_execution_capability_question(
        "Kan deze SMA-kruising zonder vaste instapprijs draaien?"
    )


def test_guided_signal_entry_objection_asks_for_contract_explanation():
    context = {"active_guided_operation": {
        "operation_id": "create_setup", "next_missing_input": "entry",
        "collected_inputs": {"entry_signal": {
            "version": 1, "event": "close_crosses_reference", "direction": "above",
            "timeframe": "1D", "reference": {"kind": "sma", "period": 50},
        }},
    }}
    question = ("Geen vaste instapkoers. De instapvoorwaarde is uitsluitend de "
                "SMA50-kruising. Als een vaste instapkoers verplicht is, leg uit waarom.")
    assert asks_why_guided_signal_needs_entry(question, context)
    assert not asks_why_guided_signal_needs_entry("Entry €68000", context)
    assert not asks_why_guided_signal_needs_entry(question, {})
    context["active_guided_operation"]["next_missing_input"] = "stop_loss"
    assert asks_why_guided_signal_needs_entry(question, context)


def test_capability_answer_uses_responses_with_typed_contract(monkeypatch):
    from backend.services import finn_v2_run_service as service

    create = AsyncMock(return_value=SimpleNamespace(
        output_text="De afstand tot MA200 kan hier nog geen DCA-bedrag sturen.", id="resp-test",
    ))
    monkeypatch.setattr(service.openai_client, "async_client", SimpleNamespace(
        responses=SimpleNamespace(create=create),
    ))
    answer, response_id = asyncio.run(service._explain_execution_capability(
        message="Ik wil meer kopen onder MA200", locale="nl", separate_setup=False,
    ))
    assert response_id == "resp-test"
    assert "MA200" in answer
    kwargs = create.await_args.kwargs
    assert kwargs["tool_choice"] == "none"
    assert '"score_band_input": ["benchmark_score"]' in kwargs["input"]
    assert "do not ask again whether the plan is separate" in kwargs["instructions"]


def test_capability_turn_uses_current_language_after_account_switch():
    from backend.services.finn_v2_run_service import _capability_turn_locale

    context = {"locale": "nl", "responses_cursor": {"locale": "nl"}}
    english = SimpleNamespace(
        message="For this new, separate BTC/EUR DCA idea, can it run?",
        workspace_hints_json={"locale": "en"}, client_context_json={},
    )
    german = SimpleNamespace(
        message="Kann diese neue DCA-Idee ausgeführt werden?",
        workspace_hints_json={}, client_context_json={"locale": "de"},
    )
    assert _capability_turn_locale(english, context, "nl") == "en"
    assert _capability_turn_locale(german, context, "nl") == "de"
    # The saved language also wins when a client omits its optional hint.
    assert _capability_turn_locale(
        SimpleNamespace(message=english.message, workspace_hints_json={}, client_context_json={}),
        context, "en",
    ) == "en"
    assert _capability_turn_locale(
        SimpleNamespace(message="Bitte auf Deutsch antworten", workspace_hints_json={}, client_context_json={}),
        context, "nl",
    ) == "de"


def test_capability_read_does_not_claim_an_answer_verifier_passed():
    from backend.services.finn_v2_responses_answer_verifier import FinnResponsesVerifiedAnswer
    from backend.services.finn_v2_run_service import FinnV2RunService

    run = SimpleNamespace(
        id="capability-run", conversation_id="capability-conversation",
        trace_id="capability-trace", user_id=7, status="planned",
        message="Kan mijn DCA-bedrag lineair van MA200-afstand afhangen?",
        client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.runs = SimpleNamespace(
        get_by_id_for_user=AsyncMock(return_value=run), update_status=AsyncMock(),
    )
    service.runtime_contracts = SimpleNamespace(
        get_for_run=AsyncMock(return_value=SimpleNamespace(state_json={
            "responses_exchange": {"answer_kind": "free_text", "tool_trace": [], "turn_contract": {}},
        })),
        record_verified_setup_subject=AsyncMock(),
        materialize_terminal=AsyncMock(return_value=SimpleNamespace(terminal_projection_json={})),
    )
    service.traces = SimpleNamespace(append_event=AsyncMock())
    service.conversations = SimpleNamespace(set_responses_cursor=AsyncMock())
    service._trace_payload = lambda *_args, **_kwargs: {}
    service._commit_session_if_possible = AsyncMock()
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="resp-capability",
        answer=FinnResponsesVerifiedAnswer(
            "completed", "De formule is niet uitvoerbaar in het huidige DCA-contract.", None, (),
        ),
        verifier_ran=False, reasoning_source="responses_typed_capability_facts",
    ))
    response = service.runtime_contracts.materialize_terminal.call_args.kwargs["response"]
    assert response["verifier_status"] == "not_run"
    assert response["reasoning_provenance"]["reasoning_source"] == "responses_typed_capability_facts"


def test_saved_smart_dca_coach_question_reaches_owner_reads_before_capability_copy():
    question = (
        "Beoordeel mijn opgeslagen Smart DCA-plan Test Smart BTC voor BTC/USDT. "
        "Welke benchmarkscore en scoreband gelden nu, welk bedrag volgt uit de "
        "opgeslagen bedragcurve, en hoe zou ik meer kopen bij oversold en minder "
        "bij overbought kunnen overwegen? Leg uit wat dit wel of niet betekent "
        "voor Paper-uitvoering en of er een bot aan dit plan gekoppeld is. "
        "Noem bronmomenten, maak alleen een onderbouwd voorstel en wijzig niets."
    )
    assert is_explicit_saved_plan_read(question)
    assert not requests_execution_capability_question(question, {})
    assert not requests_execution_capability_question(
        question, {"plan_design_focus": {"kind": "unsaved_capability_design"}},
    )
    assert requests_execution_capability_question(
        "Kan mijn opgeslagen Smart DCA-plan Test Smart BTC de scoreband automatisch "
        "instellen en uitvoeren?",
        {},
    )
    assert requests_execution_capability_question(
        "Beoordeel mijn opgeslagen Smart DCA-plan: welke scoreband geldt? "
        "Is het mogelijk deze automatisch uit te voeren?",
        {},
    )
    assert requests_execution_capability_question(
        "Beoordeel mijn opgeslagen Smart DCA-plan: welke scoreband geldt? "
        "Kan ik de bot activeren?",
        {},
    )
    assert requests_execution_capability_question(
        "Beoordeel mijn opgeslagen Smart DCA-plan: welke bedragcurve geldt? "
        "Kan ik de bedragcurve wijzigen?",
        {},
    )
