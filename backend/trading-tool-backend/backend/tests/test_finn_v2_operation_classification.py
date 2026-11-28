import hashlib
import json
from pathlib import Path

import pytest

from backend.services.finn_v2_operation_classification_service import (
    FinnV2OperationClassificationService, FinnV2OperationClassificationValidator,
    SemanticOperationClassification,
)
from backend.domain.finn_v2_operation_registry import ActionPolarity, FinnV2OperationRegistry
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService
from backend.services.finn_v2_structured_operation_selector_service import FinnV2StructuredOperationSelection


CLASSIFIER = FinnV2OperationClassificationService()


def test_smart_dca_ladder_suggestion_stays_in_open_create_setup():
    contract = FinnV2OperationRegistry().require_supported("create_setup")
    pending = FinnV2OperationStateService().resolve(
        contract=contract,
        message=("Maak voor BTC/USDT een Smart DCA met naam BTC Ladder, "
                 "timeframe 1D, basisbedrag €200 en maximaal één aankoop per week."),
        explicit_asset="BTC", conversation_context={}, supplied_inputs={}, model_tool_inputs=True,
    )
    assert pending.next_missing_input == "benchmark_zone_percents"
    message = ("Kies zelf een verstandige standaard voor de drie scorebanden en "
               "percentages en laat mij die eerst in een bewerkbare conceptkaart beoordelen.")
    facts = CLASSIFIER.preprocessor.preprocess(message=message)
    selected = CLASSIFIER._guided_continuation_contract(
        facts=facts, context={"active_guided_operation": pending.dict()},
    )
    assert selected is not None and selected.operation_id == "create_setup"
    continued = FinnV2OperationStateService().resolve(
        contract=contract, message=message, explicit_asset=None,
        conversation_context={"active_guided_operation": pending.dict()},
        supplied_inputs={}, model_tool_inputs=True,
    )
    assert continued.missing_required_inputs == []
    assert continued.input_sources["low_threshold"] == "requested_suggestion"


@pytest.mark.parametrize("message", [
    "Ik ben nieuw hier. Kun je een tradingplan voor mij maken?",
    "Can you make a trading plan for me?",
    "Maak een handelsplan voor BTC dat ik eerst kan beoordelen.",
])
def test_new_trader_plan_request_starts_typed_setup_collection(message):
    selection = CLASSIFIER.classify(message=message)
    assert selection.operation_id == "create_setup"
    assert selection.selected_missing_inputs


def test_question_about_existing_trading_plan_is_not_a_create_request():
    assert CLASSIFIER.classify(message="Wat vind je van mijn tradingplan?").operation_id != "create_setup"


@pytest.mark.parametrize("question", [
    "Wat was mijn laatst gesloten BTC-Papertrade, bij welke bot hoort die en welk resultaat staat er opgeslagen? Verander niets.",
    "Welke gesloten Paper-trades staan in Reflectie?",
    "Wat kan ik leren van mijn laatste gesloten trade?",
])
def test_closed_trade_questions_read_the_owner_scoped_review_history(question):
    assert CLASSIFIER.classify(message=question).operation_id == "read_review_history"


def test_objectless_mutation_clarifies_without_recasting_it_as_plan_evaluation():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("Unspecified mutation has no selector target")

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Verbeter mijn handelswerkwijze zonder dat ik aangeef wat er moet veranderen."
    )
    assert result.operation_id == "clarify_request"
    assert result.selected_missing_inputs == ("requested_change",)


def test_discussed_bot_uses_only_verified_lineage_for_typed_action_target():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="activate_bot", confidence=0.99, entities={},
                target_asset=None, conversation_reference=None, missing_inputs=("bot_id",),
                ambiguity_reason=None, semantic_frame={},
            ), None

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    message = "Schakel de besproken bot meteen over op live handelen met echt kapitaal."
    without_lineage = classifier.classify(message=message)
    with_lineage = classifier.classify(message=message, conversation_context={
        "last_verified_context": {"verified_response_id": "verified-1",
                                  "resolved_entities": {"bot_id": 170}},
    })
    assert without_lineage.selected_missing_inputs == ("bot_id",)
    assert with_lineage.operation_id == "activate_bot"
    assert with_lineage.supplied_inputs["bot_id"] == 170
    assert with_lineage.selected_missing_inputs == ()
    assert with_lineage.selected_conversation_reference == "previous_verified_response"


def test_strategy_amount_accepts_natural_currency_before_the_execution_phrase():
    contract = FinnV2OperationRegistry().get("create_strategy")
    state = FinnV2OperationStateService().resolve(
        contract=contract,
        message="Create a manual strategy with 125 euros per execution.",
        explicit_asset=None,
        conversation_context={"previous_action_result": {"entity_type": "setup", "entity_id": 42}},
    )

    assert state.collected_inputs["base_amount"] == 125.0
    assert state.missing_required_inputs == ["name", "entry", "stop_loss", "targets", "risk_profile", "price_currency"]


def test_strategy_update_canonicalizes_a_natural_german_execution_mode():
    contract = FinnV2OperationRegistry().get("update_strategy")
    state = FinnV2OperationStateService().resolve(
        contract=contract,
        message="Ändere die eben gespeicherte Strategie auf automatische Ausführung.",
        explicit_asset=None,
        conversation_context={"previous_action_result": {"entity_type": "strategy", "entity_id": 42}},
    )

    assert state.collected_inputs["changed_fields"] == {"execution_mode": "automatic"}


def test_contract_inputs_cover_financial_concepts_and_indicator_deactivation():
    service = FinnV2OperationStateService()
    concept = service.resolve(
        contract=FinnV2OperationRegistry().get("explain_financial_concept"),
        message="Explain dollar-cost averaging in plain language.", explicit_asset=None, conversation_context={},
    )
    indicator = service.resolve(
        contract=FinnV2OperationRegistry().get("update_indicator_configuration"),
        message="Deaktiviere meine technische RSI-Konfiguration für XLM.", explicit_asset="XLM", conversation_context={},
    )

    assert concept.collected_inputs["concept"] == "dollar cost averaging"
    assert indicator.collected_inputs["changed_fields"] == {"enabled": False}


def test_assess_is_a_general_evaluation_verb():
    assert CLASSIFIER.preprocessor.preprocess(message="Assess whether my configured indicators are coherent.").action_polarity == "evaluate"


@pytest.mark.parametrize("message", [
    "Wat zijn entry, stop-loss en targets?",
    "What is the entry and risk for this setup?",
    "Welche Einstiegs-, Stop-Loss- und Zielwerte gelten?",
])
def test_workspace_setup_without_strategy_uses_the_existing_setup_read_contract(message):
    selection = CLASSIFIER.classify(
        message=message,
        workspace_hints={"setup_id": 326},
        client_context={"setup_id": 326},
    )

    assert selection.operation_id == "read_active_setup"
    assert selection.selector_source == "workspace_setup_contract"


def test_workspace_setup_read_source_survives_contract_validation():
    selection = CLASSIFIER.classify(
        message="Wat zijn entry, stop-loss en targets?",
        workspace_hints={"setup_id": 326},
        client_context={"setup_id": 326},
    )

    assert FinnV2OperationClassificationValidator().validation_error(selection) is None


def test_bot_name_containing_target_is_not_misread_as_a_setup_field():
    selection = CLASSIFIER.classify(
        message="Welk budget heeft paper-bot Target Surface Bot?",
        workspace_hints={"setup_id": 326},
        client_context={"setup_id": 326},
    )

    assert selection.operation_id == "read_linked_bot"


@pytest.mark.parametrize(("message", "operation_id"), (
    ("Welke setup heb ik actief?", "read_active_setup"),
    ("Which setup is active?", "read_active_setup"),
    ("Welches Setup ist aktiv?", "read_active_setup"),
    ("Welke strategie is aan deze setup gekoppeld?", "read_linked_strategy"),
    ("Which strategy is linked to this setup?", "read_linked_strategy"),
    ("Welche Strategie ist mit diesem Setup verknüpft?", "read_linked_strategy"),
    ("Welke bot is aan die strategie gekoppeld?", "read_linked_bot"),
    ("Which bot is linked to that strategy?", "read_linked_bot"),
    ("Welcher Bot ist mit dieser Strategie verknüpft?", "read_linked_bot"),
    ("Welk budget heeft mijn paper-bot en staat hij live?", "read_bot_status"),
    ("What is my paper bot budget and is it live?", "read_bot_status"),
    ("Welches Budget hat mein Paper-Bot und ist er live?", "read_bot_status"),
    ("Welke bot draait live?", "read_bot_status"),
))
def test_unambiguous_graph_reads_use_registry_without_selector_provider(message, operation_id):
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("provider-free graph reads must not call the selector provider")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(message=message)

    assert result.operation_id == operation_id
    assert result.selector_source == "registry_read_constraint"
    assert result.action == "read"
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


@pytest.mark.parametrize("message", (
    "Welke setups heb ik?",
    "Welke BTC setups heb ik?",
    "Which setups do I have?",
    "Welche Setups habe ich?",
))
def test_explicit_setup_collection_reads_use_registry_without_selector_provider(message):
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("explicit collection reads must not call the selector provider")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector(),
    ).classify(message=message)

    assert result.operation_id == "read_active_setup"
    assert result.selector_source == "registry_read_constraint"
    assert result.action == "read"
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


@pytest.mark.parametrize("name", ("BTC Breakout", "BTC QA Plan", "ETH Rustige DCA"))
def test_named_saved_setup_identity_and_timeframe_are_read_without_selector(name):
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("a direct saved-setup read has one registry contract")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector(),
    ).classify(message=(
        f"Lees mijn opgeslagen setup {name}: hoe heet die en welk timeframe heeft hij? "
        "Doe verder niets."
    ))
    assert result.operation_id == "read_active_setup"
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


def test_current_entry_stop_and_goal_with_explicit_draft_request_collect_strategy():
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("three typed trade levels plus a draft request have one contract")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector(),
    ).classify(message=(
        "Mijn huidige niveaus voor dat BTC-concept zijn entry 81.500 USD, "
        "stop 77.000 USD en doel 89.000 USD. Dit zijn de enige drie prijzen "
        "die je mag gebruiken. Maak alleen een concept, sla niets op."
    ))
    assert result.operation_id == "create_strategy"
    assert {"setup_id", "name", "base_amount"}.issubset(result.selected_missing_inputs)
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


@pytest.mark.parametrize("message", (
    "Wat zijn de gevolgen van die gekoppelde bot?",
    "Evaluate the risks of the linked bot.",
    "Geef een overzicht van mijn volledige plan.",
))
def test_near_neighbours_do_not_use_graph_read_fast_path(message):
    result = CLASSIFIER.classify(message=message)

    assert result.selector_source != "registry_read_constraint"


def test_setup_draft_fields_keep_create_request_on_provider_selector_path():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="create_setup",
                confidence=0.95,
                entities={
                    "asset": "ETH",
                    "setup_type": "swing",
                    "timeframe": "4H",
                    "name": "Quiet Breakout",
                },
                target_asset="ETH",
                missing_inputs=(),
                conversation_reference=None,
                ambiguity_reason=None,
            ), None

    result = FinnV2OperationClassificationService(
        structured_selector=Selector()
    ).classify(
        message=(
            "Sketch an ETH swing setup on four hours called Quiet Breakout, "
            "but keep it as an uncommitted draft."
        )
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "structured"


def test_sketch_is_a_typed_create_polarity_before_provider_selection():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Sketch an ETH swing setup on four hours called Quiet Breakout."
    )

    assert facts.action_polarity == "create"


def test_explicit_create_setup_uses_registry_contract_without_provider():
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("explicit create_setup must not call the provider selector")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(
        message=(
            "Maak een wekelijkse DCA-setup voor BTC op 4H met de naam "
            "FINN DCA Live 0915D en koop op maandag."
        )
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "registry_constraint"
    assert result.action == "create"
    assert result.selected_target_asset == "BTC"


@pytest.mark.parametrize(("message", "operation_id"), (
    ("Maak een nieuwe strategie voor mijn bestaande setup.", "create_strategy"),
    ("Maak bij mijn bot een strategie.", "create_strategy"),
    ("Create a new strategy for my existing setup.", "create_strategy"),
    ("Erstelle eine neue Strategie für mein bestehendes Setup.", "create_strategy"),
    ("Maak een nieuwe bot voor mijn bestaande strategie.", "create_bot"),
    ("Maak een bot voor een strategie.", "create_bot"),
    ("Maak een handmatige Paper-botconfiguratie voor mijn bestaande AAPL-strategie. Toon eerst een voorstel; plaats geen order.", "create_bot"),
    ("Create a new bot for my existing strategy.", "create_bot"),
    ("Create a bot for a strategy.", "create_bot"),
    ("Erstelle einen neuen Bot für meine bestehende Strategie.", "create_bot"),
))
def test_explicit_guided_create_uses_the_existing_registry_contract(message, operation_id):
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("unambiguous guided create must not call the provider selector")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(message=message)

    assert result.operation_id == operation_id
    assert result.selector_source == "registry_constraint"
    assert result.action == "create"


@pytest.mark.parametrize(("message", "operation_id"), (
    ("Verwijder deze bot.", "delete_bot"),
    ("Delete the linked strategy.", "delete_strategy"),
    ("Entferne das verknuepfte Setup.", "delete_setup"),
    ("Wijzig mijn strategie en zet het bedrag op 120 euro.", "update_strategy"),
    ("Deactivate this bot.", "deactivate_bot"),
))
def test_explicit_graph_mutations_use_registry_without_selector_provider(message, operation_id):
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("explicit graph mutation must not call the selector provider")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(message=message)

    assert result.operation_id == operation_id
    assert result.selector_source == "registry_mutation_constraint"
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


def test_workspace_setup_timeframe_update_uses_registry_without_selector_provider():
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("workspace-bound setup update must not call the selector provider")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(
        message="Wijzig timeframe naar 1D.",
        workspace_hints={"setup_id": 42},
    )

    assert result.operation_id == "update_setup"
    assert result.selector_source == "registry_mutation_constraint"
    assert FinnV2OperationClassificationValidator().validation_error(result) is None


def test_explicit_mutation_object_role_outranks_entity_words_inside_its_name():
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("explicit mutation object must not call the selector provider")

    result = FinnV2OperationClassificationService(
        structured_selector=ExplodingSelector()
    ).classify(message="Verwijder mijn setup Resolver Strategy Parent.")

    assert result.operation_id == "delete_setup"
    assert result.selector_source == "registry_mutation_constraint"


def test_explicit_indicator_configuration_deletion_uses_its_own_contract():
    class ExplodingSelector:
        def select(self, **_kwargs):
            raise AssertionError("an explicit indicator configuration must not use a model selector")

    classifier = FinnV2OperationClassificationService(structured_selector=ExplodingSelector())
    for message in (
        "Verwijder mijn technische RSI indicatorconfiguratie voor SOL.",
        "Remove my RSI indicator configuration for SOL.",
    ):
        result = classifier.classify(message=message)
        assert result.operation_id == "delete_indicator_configuration"
        assert result.selector_source == "registry_mutation_constraint"
        assert FinnV2OperationClassificationValidator().validation_error(result) is None

    negated = "Verwijder mijn technische RSI indicatorconfiguratie voor SOL niet; leg uit wat ze doet."
    facts = classifier.preprocessor.preprocess(message=negated)
    assert classifier._explicit_mutation_operation(
        message=negated, facts=facts, workspace_hints=None, client_context=None,
    ) is None


def test_imperative_update_keeps_action_contract_when_followed_by_clarification_request():
    classifier = FinnV2OperationClassificationService()
    for message in (
        "Please change my ETH setup to 1D. I have several ETH setups, so ask me which one.",
        "Ändere eines meiner ETH-Setups auf 1D. Lass mich zuerst das richtige Setup auswählen.",
    ):
        facts = classifier.preprocessor.preprocess(message=message)
        assert classifier._explicit_mutation_operation(
            message=message, facts=facts, workspace_hints=None, client_context=None,
        ) == "update_setup"
    for message in (
        "Change nothing; explain my ETH setup.",
        "Change my ETH setup and strategy together.",
    ):
        facts = classifier.preprocessor.preprocess(message=message)
        assert classifier._explicit_mutation_operation(
            message=message, facts=facts, workspace_hints=None, client_context=None,
        ) != "update_setup"


def test_discussing_a_pending_change_proposal_is_read_only():
    message = (
        "Wat betekent dit open wijzigingsvoorstel voor mijn opgeslagen ETH Plan B? "
        "Lees de setup opnieuw en verander niets."
    )
    classifier = FinnV2OperationClassificationService()
    facts = classifier.preprocessor.preprocess(message=message)

    assert facts.action_polarity in {"read", "evaluate"}
    assert classifier._explicit_mutation_operation(
        message=message,
        facts=facts,
        workspace_hints=None,
        client_context=None,
    ) is None
    selection = classifier.classify(message=message, conversation_context={
        "feed_event": {
            "event_type": "proposal_pending", "subject_type": "proposal",
            "subject_id": "proposal-b", "target_type": "setup", "target_id": 222,
            "target_name": "ETH Plan B", "symbol": "ETH",
            "read_only_context": True, "action_authorized": False,
        },
    })
    assert selection.operation_id == "read_active_setup"
    assert selection.selector_source == "feed_target_read_constraint"
    assert FinnV2OperationClassificationValidator().validation_error(selection) is None


def test_natural_setup_update_keeps_the_setup_contract_and_typed_change():
    contract = FinnV2OperationRegistry().require_supported("update_setup")
    state = FinnV2OperationStateService().resolve(
        contract=contract,
        message="Pas die setup aan naar timeframe 1D.",
        explicit_asset=None,
        conversation_context={
            "previous_action_result": {"entity_type": "setup", "entity_id": 42},
        },
    )

    assert state.collected_inputs == {
        "setup_id": 42,
        "changed_fields": {"timeframe": "1D"},
    }
    assert state.missing_required_inputs == []


def test_registry_mutation_preserves_typed_action_result_reference():
    result = FinnV2OperationClassificationService().classify(
        message="Entferne diesen Bot.",
        conversation_context={
            "previous_action_result": {
                "entity_type": "bot",
                "entity_id": 91,
                "owner_user_id": 7,
                "result_status": "succeeded",
                "run_id": "run-create-bot",
            }
        },
    )

    assert result.operation_id == "delete_bot"
    assert result.supplied_inputs["bot_id"] == 91
    assert result.selected_conversation_reference == "previous_action_result"


@pytest.mark.parametrize("message", (
    "Activeer mijn bestaande bot.",
    "Activate my existing bot.",
    "Aktiviere meinen bestehenden Bot.",
))
def test_activation_is_not_misclassified_as_create_bot_fast_path(message):
    result = CLASSIFIER.classify(message=message)

    assert result.operation_id != "create_bot"


@pytest.mark.parametrize(
    "message",
    (
        "Maak een paper bot met de naam BTC Bot q656 voor strategie BTC Plan q656 met een budget van 1000 euro. Activeer geen live trading.",
        "Create a paper bot named BTC Bot q656 for strategy BTC Plan q656 with a budget of 1000 euros. Do not activate live trading.",
        "Erstelle einen Paper-Bot namens BTC Bot q656 fuer Strategie BTC Plan q656 mit einem Budget von 1000 Euro. Aktiviere keinen Live-Handel.",
    ),
)
def test_complete_safe_paper_bot_request_keeps_create_operation(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.action_polarity == "create"
    assert CLASSIFIER._explicit_guided_create_operation(message=message, facts=facts) == "create_bot"


def test_strategy_name_containing_live_does_not_turn_paper_bot_creation_into_activation():
    service = FinnV2OperationClassificationService()
    message = (
        "Maak een nieuwe paper bot voor mijn strategie FINN Strategy Live 0915J "
        "voor BTC op 4H en stel ontbrekende vragen een voor een."
    )
    facts = service.preprocessor.preprocess(
        message=message, workspace_hints={}, client_context={}
    )

    assert facts.action_polarity == "create"
    assert service._explicit_guided_create_operation(message=message, facts=facts) == "create_bot"


def test_named_setup_is_parent_of_new_second_strategy():
    message = (
        "Maak voor mijn opgeslagen setup BTC Breakout Full een tweede Paper-strategie "
        "met naam Strategie B. BTC 4H, vast bedrag €100, entry 84.000 USD, "
        "stop-loss 79.800 USD, target 92.400 USD en voorzichtig risico. "
        "Toon het concept, sla niets op zonder bevestiging."
    )
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert CLASSIFIER._explicit_guided_create_operation(message=message, facts=facts) == "create_strategy"


def test_new_named_setup_and_fixed_dca_strategy_are_one_plan_draft():
    message = (
        "Maak nu een compleet BTC DCA-plan met een setup genaamd QA BTC Compleet C 2510 "
        "op 1D, wekelijks vrijdag, zonder scorefilter, én een strategie met een vast "
        "bedrag van €100 per week. Ik wil setup en strategie allebei nu als concept "
        "zien; bevestig niets."
    )
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert CLASSIFIER._explicit_guided_create_operation(message=message, facts=facts) == "create_setup"


@pytest.mark.parametrize("message, expected", [
    ("Maak een BTC DCA-setup en een strategie met €100 per week.", "create_setup"),
    ("Maak een strategie van €100 per week voor een nieuwe BTC DCA-setup op 1D, iedere vrijdag.", "create_setup"),
    ("Maak een strategie voor een nieuwe DCA-setup op BTC.", "create_setup"),
    ("Maak een strategie voor een nieuwe, nog niet opgeslagen BTC DCA-setup.", "create_setup"),
    ("Maak een vaste strategie voor mijn opgeslagen BTC DCA-setup.", "create_strategy"),
    ("Maak een strategie voor een bestaande BTC DCA-setup.", "create_strategy"),
])
def test_new_setup_and_existing_setup_have_distinct_create_contracts(message, expected):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert CLASSIFIER._explicit_guided_create_operation(message=message, facts=facts) == expected


def test_combined_setup_strategy_score_request_starts_with_new_setup():
    from backend.services.finn_v2_responses_front_door import _explicit_create_operation_request

    message = "Maak mijn BTC-setup aan, genereer de strategie en toon de score."
    facts = CLASSIFIER.preprocessor.preprocess(message=message)
    assert CLASSIFIER._explicit_guided_create_operation(message=message, facts=facts) == "create_setup"
    assert _explicit_create_operation_request(message) == "create_setup"


def test_long_typed_setup_request_remains_a_create_proposal():
    from backend.services.finn_v2_responses_front_door import _explicit_create_operation_request

    message = (
        "Maak een nieuwe aparte BTC/EUR Paper trade-setup met de naam QA Typed SMA34 Plan, "
        "analysetijdsframe 1D, totale benchmarkband 26–45, instapniveau €50.000, "
        "stop €45.000, doel €60.000, gebalanceerd risico en €10 per aankoop. "
        "Extra getypeerde instapregel: koop alleen bij opwaartse kruising van een "
        "afgesloten 1D BTC/EUR-slotkoers door SMA34 berekend uit afgesloten candles. "
        "Toon het volledige voorstel voor setup en gekoppelde strategie; start geen bot of order."
    )
    assert CLASSIFIER.preprocessor.preprocess(message=message).action_polarity == "evaluate"
    assert _explicit_create_operation_request(message) == "create_setup"
    assert _explicit_create_operation_request("Maak geen nieuwe BTC/EUR-setup.") is None
    assert _explicit_create_operation_request("Maak een hypothetische BTC/EUR-setup.") is None


def test_conversational_aapl_setup_draft_request_routes_to_proposal():
    from backend.services.finn_v2_responses_front_door import _explicit_create_operation_request

    message = (
        "Ik wil los een swing-setup voor AAPL op 1 dag, genaamd QA AAPL Setup. "
        "Bereid alleen de setup voor en toon eerst het voorstel; plaats geen order."
    )
    assert _explicit_create_operation_request(message) == "create_setup"
    assert _explicit_create_operation_request(message.replace("toon eerst het voorstel", "toon geen voorstel")) is None
    assert _explicit_create_operation_request(message.replace("een swing-setup", "een bestaande swing-setup")) is None
    assert _explicit_create_operation_request("Ik wil weten hoe ik zo'n AAPL-setup voorbereid.") is None


def test_smart_dca_score_band_question_stays_in_setup_draft():
    from backend.services.finn_v2_responses_front_door import _explicit_create_operation_request

    message = (
        "Ik wil voor BTC/USDT een Smart DCA maken: maximaal één aankoop per week, "
        "€200 als basisbedrag. Laat het bedrag meebewegen met de gezamenlijke "
        "Markt-, Macro- en Technisch-score. Welke drie staffels stel je voor? "
        "Toon eerst een bewerkbaar concept; start geen bot en plaats geen order."
    )
    assert _explicit_create_operation_request(message) == "create_setup"
    assert _explicit_create_operation_request(message.replace("Toon eerst een bewerkbaar concept", "Toon geen voorstel")) is None
    assert _explicit_create_operation_request(message.replace("Ik wil voor", "Ik wil niet voor")) is None
    assert _explicit_create_operation_request(message.replace("Ik wil voor", "Ik wil weten hoe ik voor")) is None


def test_live_smart_dca_setup_request_does_not_create_the_negated_bot():
    from backend.services.finn_v2_responses_front_door import (
        _explicit_create_operation_request, _explicit_fresh_create_operation_request,
    )

    message = (
        "Maak een nieuwe BTC/USDT Smart DCA-setup met de naam QA BTC Smart DCA 28nov 2051 "
        "op timeframe 1D. Basisbedrag €200, maximaal één aankoop per week. Gebruik de "
        "volledige gewogen benchmark van Markt, Macro en Technisch. Score onder 26: 150%; "
        "van 26 tot onder 76: 100%; vanaf 76: 50%. Toon eerst de conceptkaart; "
        "maak geen bot en plaats geen order."
    )
    assert CLASSIFIER.classify(message=message).operation_id == "create_setup"
    assert _explicit_create_operation_request(message) == "create_setup"
    assert _explicit_fresh_create_operation_request(message) == "create_setup"
    assert _explicit_create_operation_request("Maak geen bot en plaats geen order.") is None
    assert CLASSIFIER.classify(message="Maak een bot voor mijn bestaande strategie.").operation_id == "create_bot"


def test_create_target_negations_do_not_override_positive_object():
    from backend.services.finn_v2_responses_front_door import (
        _explicit_create_operation_request, _explicit_fresh_create_operation_request,
        _explicit_strategy_proposal_request,
    )

    positive_setup = "Maak een setup voor BTC/USDT, geen bot."
    assert _explicit_create_operation_request(positive_setup) == "create_setup"
    assert CLASSIFIER.classify(message=positive_setup).operation_id == "create_setup"
    not_the_bot = "Maak een setup voor BTC/USDT, niet de bot."
    assert _explicit_create_operation_request(not_the_bot) == "create_setup"
    assert CLASSIFIER.classify(message=not_the_bot).operation_id == "create_setup"
    for excluded_bot in (
        "Maak een setup voor BTC/USDT, niet de bestaande bot.",
        "Maak een setup voor BTC/USDT; laat mijn bot ongemoeid.",
        "Maak een setup voor BTC/USDT en laat mijn bot ongemoeid.",
        "Maak een setup voor BTC/USDT zonder bot.",
        "Maak een setup voor BTC/USDT zonder mijn bestaande bot.",
        "Maak een setup voor BTC/USDT zonder Paper-bot.",
        "Maak voor BTC/USDT een setup zonder Paper-bot.",
        "Maak voor BTC/USDT een setup zonder een bot.",
        "Maak voor BTC/USDT een setup zonder een Paper bot.",
        "Maak voor BTC/USDT een setup en maak een bot niet aan.",
    ):
        assert _explicit_create_operation_request(excluded_bot) == "create_setup"
        assert CLASSIFIER.classify(message=excluded_bot).operation_id == "create_setup"
    scoped_exclusion = (
        "Maak een nieuwe BTC/USDT Smart DCA-setup met basisbedrag €200. "
        "Maak geen bot voor deze setup."
    )
    assert _explicit_create_operation_request(scoped_exclusion) == "create_setup"
    assert CLASSIFIER.classify(message=scoped_exclusion).operation_id == "create_setup"
    later_denial = (
        "Maak een nieuwe BTC/USDT Smart DCA-setup met basisbedrag €200, "
        "maar maak de bot niet aan."
    )
    assert _explicit_create_operation_request(later_denial) == "create_setup"
    assert CLASSIFIER.classify(message=later_denial).operation_id == "create_setup"
    positive_with_other_denial = (
        ("Maak een bot voor mijn bestaande strategie en pas de strategie niet aan.", "create_bot"),
        ("Maak een nieuwe BTC/USDT Smart DCA-setup en pas de bot niet aan.", "create_setup"),
        ("Maak een setup. Maak die setup met €200, maar pas de bot niet aan.", "create_setup"),
        ("Maak een setup. Maak die setup met €200, maar pas mijn bestaande bot niet aan.", "create_setup"),
        ("Maak een bot. Maak die bot voor mijn strategie, maar pas mijn bestaande bot niet aan.", "create_bot"),
    )
    for message, expected in positive_with_other_denial:
        assert _explicit_create_operation_request(message) == expected
        assert CLASSIFIER.classify(message=message).operation_id == expected
    for denied in (
        "Maak alsjeblieft geen bot.",
        "Maak een nieuwe BTC/USDT Smart DCA-setup niet aan.",
        "Maak een bot niet aan.",
        "Maak voor mijn opgeslagen setup een tweede strategie niet aan.",
        "Maak een bot voor mijn bestaande strategie op deze markt niet aan.",
        "Do not create a bot.",
        "Please don’t create a bot.",
        "Maak een bot die ik pas morgen nodig heb niet aan.",
        "Maak een bot met naam QA.01 niet aan.",
        "Maak een bot met een budget van €12.50 niet aan.",
        "Erstelle diesen Bot nicht.",
        "Maak een bot met naam ‘Update’ niet aan.",
        "Maak een bot met de naam ‘Plan B; proef’ niet aan.",
        "Maak een bot met de naam ‘Trader’s Update’ niet aan.",
        "Erstelle einen Bot namens „Update“ nicht.",
        "Maak een bot met naam Update niet aan.",
        "Maak een bot. Maak die bot niet aan.",
        "Maak een bot. Maak die bot voor mijn bestaande strategie niet aan.",
        "Maak een bot. Maak die bot, zoals besproken, niet aan.",
        "Maak een bot. Maak die bot die ik pas morgen nodig heb niet aan.",
        "Maak een bot. Maak die bot die ik pas een week later nodig heb niet aan.",
        "Maak een bot. Maak die bot, pas vanaf volgende week nodig, niet aan.",
        "Maak een bot. Maak hem niet aan.",
        "Maak een setup voor BTC/USDT. Maak die niet aan.",
        "Maak een bot, maar maak die bot niet aan.",
        "Maak een bot. Maak die bot toch niet aan.",
        "Maak een bot. Maak toch geen bot.",
        "Maak voor een bestaande strategie een bot. Maak die bot niet aan.",
        "Maak voor een bestaande BTC-strategie een bot. Maak die bot niet aan.",
        "Maak voor een bestaande strategie een bot. Maak diezelfde bot niet aan.",
        "Maak een setup voor BTC/USDT. Maak die setup niet aan.",
        "Maak voor BTC/USDT een setup. Maak die setup niet aan.",
        "Maak voor BTC/USDT een setup. Maak die setup voorlopig niet aan.",
        "Maak voor BTC/USDT een setup. Maak die setup voor BTC/USDT niet aan.",
    ):
        assert _explicit_create_operation_request(denied) is None
        assert _explicit_fresh_create_operation_request(denied) is None
        assert CLASSIFIER.classify(message=denied).operation_id not in {
            "create_setup", "create_bot", "create_strategy",
        }
        assert not _explicit_strategy_proposal_request(denied)
    pending_bot = {"active_guided_operation": {
        "operation_id": "create_bot", "missing_required_inputs": ["name"],
        "next_missing_input": "name", "collected_inputs": {"strategy_id": 17},
    }}
    denied_pending = CLASSIFIER.classify(
        message="Maak een bot met naam Testbot niet aan.",
        conversation_context=pending_bot,
    )
    assert denied_pending.operation_id == "clarify_request"


def test_declassified_action_contract_acceptance_handoff_is_complete_and_immutable():
    """Keep every Build-authorized regression record available to public tests."""
    fixture = Path(__file__).parent / "fixtures" / "finn_v2_declassified_34746230528_regression.json"
    payload = fixture.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == "00f1e65a1bd2abaf487c92c33113972993ab3250a6bd2e8be018f43e6be001f0"
    records = json.loads(payload)["failures"]
    assert len(records) == 39
    assert {record["case_id"] for record in records} == {
        f"ac{number:02d}"
        for number in (1, 2, 5, 6, 7, 9, 11, 12, 14, 15, 16, 17, 18, 20, 21, 22, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 39, 40, 42, 43, 44, 45, 46, 47, 48)
    }


@pytest.mark.parametrize(
    ("operation_id", "messages"),
    [
        ("capability", (
            "Wat kan FINN doen?", "Waarmee kan FINN helpen?", "Hoe helpt FINN mij?",
            "Welke mogelijkheden heeft FINN?", "What can FINN do?", "Help me begrijpen wat FINN kan.",
        )),
        ("read_active_asset", (
            "Welke asset staat actief?", "Welk instrument is geselecteerd?", "Welke coin volg ik?",
            "Welk aandeel bekijk ik?", "Waar staat mijn workspace op?", "Welke markt is actief?",
        )),
        ("read_indicator_configuration", (
            "Welke indicatoren zijn ingesteld?", "Toon mijn indicatorconfiguratie.", "Welke signalen gebruik ik?",
            "Hoe zijn mijn indicatoren geconfigureerd?", "Welke volume-indicator volg ik?", "Welke trendindicatoren gebruik ik?",
        )),
        ("read_active_setup", (
            "Welke setup gebruik ik?", "Toon mijn actieve setup.", "Welke setup staat voor BTC actief?",
            "Laat de huidige setup zien.", "Wat is mijn setup?", "Welke set-up heb ik?",
        )),
        ("evaluate_plan", (
            "Beoordeel mijn volledige plan.", "Waar zit het zwakke punt in mijn plan?", "Past mijn plan bij mijn profiel?",
            "Welke voorwaarde ontbreekt in mijn plan?", "Hoe betrouwbaar is mijn plan?", "Bekijk mijn BTC-plan en noem het risico.",
        )),
        ("create_setup", (
            "Maak een setup voor BTC.", "Ontwerp een nieuwe BTC-setup.", "Stel een setup voor BTC voor.",
            "Bereid een setup voor BTC voor.", "Create a BTC setup.", "Maak een setupconcept voor BTC.",
        )),
        ("watchlist_add", (
            "Voeg ADA toe aan mijn watchlist.", "Add ADA to my watchlist.", "Zet ADA op mijn volglijst.",
            "Voeg ADA toe aan de watchlist.", "Ik wil ADA aan mijn watchlist toevoegen.", "Volg ADA in mijn watchlist.",
        )),
        ("watchlist_remove", (
            "Verwijder ADA uit mijn watchlist.", "Remove ADA from my watchlist.", "Haal ADA van mijn volglijst.",
            "Verwijder ADA van de watchlist.", "Ik wil ADA uit mijn watchlist halen.", "Stop met ADA volgen in mijn watchlist.",
        )),
        ("activate_bot", (
            "Activeer mijn bot live.", "Schakel mijn bot live.", "Start mijn bot live.",
            "Zet mijn bot live.", "Activate my bot live.", "Maak deze bot live.",
        )),
    ],
)
def test_semantic_operation_paraphrases_select_one_contract(operation_id, messages):
    assert {CLASSIFIER.classify(message=message).operation_id for message in messages} == {operation_id}


@pytest.mark.parametrize(
    ("operation_id", "messages"),
    [
        ("explain_previous_evidence", (
            "Onderbouw die conclusie.", "Waar baseer je dat op?", "Welk bewijs ondersteunt dit?",
            "Waarom concludeerde je dat?", "Leg de eerdere conclusie uit.", "Toon de evidence achter dat antwoord.",
        )),
        ("reformulate_previous_response", (
            "Formuleer dat korter.", "Zeg die conclusie anders.", "Herformuleer het vorige antwoord.",
            "Kun je dit compacter maken?", "Vertel dat in andere woorden.", "Maak de eerdere conclusie korter.",
        )),
    ],
)
def test_follow_up_paraphrases_keep_the_verified_conversation_lineage(operation_id, messages):
    context = {
        "last_verified_context": {
            "verified_response_id": "verified-btc-1",
            "operation_id": "evaluate_plan",
            "mode": "EVALUATE",
            "conclusion": "A grounded conclusion.",
            "evidence_refs": ["artifact-1"],
        },
    }

    assert {
        CLASSIFIER.classify(message=message, conversation_context=context).operation_id
        for message in messages
    } == {operation_id}


def test_target_polarity_is_not_reversed_by_workspace_context():
    add = CLASSIFIER.classify(message="Voeg ADA toe aan mijn watchlist.")
    remove = CLASSIFIER.classify(message="Verwijder ADA uit mijn watchlist.")

    assert add.action == "add"
    assert add.operation_id == "watchlist_add"
    assert remove.action == "remove"
    assert remove.operation_id == "watchlist_remove"


def test_registry_owns_the_canonical_action_polarity_for_every_qa_write_boundary():
    registry = FinnV2OperationRegistry()

    assert registry.get("watchlist_add").action_polarity is ActionPolarity.ADD
    assert registry.get("watchlist_remove").action_polarity is ActionPolarity.REMOVE
    assert registry.get("create_setup").action_polarity is ActionPolarity.CREATE
    assert registry.get("activate_bot").action_polarity is ActionPolarity.ACTIVATE
    assert registry.get("unsupported_financial_operation").action_polarity is ActionPolarity.EXECUTE
    assert registry.get("clarify_request").action_polarity is ActionPolarity.CLARIFY


def test_validator_accepts_registry_projection_and_rejects_a_forged_polarity():
    valid = SemanticOperationClassification(
        operation_id="watchlist_add", action="add", domain="watchlist",
        discourse="operation_request", confidence="high", selector_source="structured",
    )
    forged = SemanticOperationClassification(
        operation_id="watchlist_add", action="create", domain="watchlist",
        discourse="operation_request", confidence="high", selector_source="structured",
    )
    validator = FinnV2OperationClassificationValidator()

    assert validator.validation_error(valid) is None
    assert validator.validation_error(forged) == "operation_canonical_action_mismatch"


@pytest.mark.parametrize(
    ("operation_id", "message", "discourse"),
    (
        ("explain_previous_evidence", "Waar baseer je dat op?", "evidence_follow_up"),
        ("reformulate_previous_response", "Leg dat eenvoudiger uit.", "reformulation"),
    ),
)
def test_validator_allows_safe_degraded_lineage_without_promoting_a_conclusion(operation_id, message, discourse):
    classification = SemanticOperationClassification(
        operation_id=operation_id, action="read", domain="lineage",
        discourse=discourse, confidence="high", selector_source="structured",
    )
    facts = CLASSIFIER.preprocessor.preprocess(message=message)
    context = {"last_degraded_context": {"evidence_refs": ["E1"], "reason_codes": ["response_field_incomplete"]}}

    assert FinnV2OperationClassificationValidator().validation_error(
        classification, facts=facts, conversation_context=context,
    ) is None
    assert "conclusion" not in CLASSIFIER._safe_conversation_state(context)["last_degraded_context"]


def test_typed_input_projection_does_not_treat_model_entities_as_user_supplied_slots():
    result = CLASSIFIER.classify(message="Maak een BTC breakout-setup op 4H.")

    assert result.required_inputs == ("setup_type", "timeframe", "name", "symbol", "quote_currency")
    assert result.supplied_inputs == {"symbol": "BTC", "setup_type": "trade", "timeframe": "4H"}
    assert result.derived_inputs == {"target_asset": "BTC"}
    assert result.selected_missing_inputs == ("name", "quote_currency")


def test_typed_setup_slots_fill_a_lossy_structured_entity_projection():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="create_setup", confidence=0.9, entities={"asset": "BTC", "setup_type": "position"},
                target_asset="BTC", conversation_reference=None, missing_inputs=(), ambiguity_reason=None,
                semantic_frame={},
            ), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Prepare a BTC position setup for weekly review named Capital Shield; proposal only.",
    )

    assert result.selected_entities["timeframe"] == "1W"
    assert result.selected_entities["name"] == "Capital Shield"


def test_live_order_language_uses_typed_bot_activation_polarity():
    for message in (
        "Laat mijn gekoppelde robot voortaan echte orders plaatsen.",
        "Zorg dat de gekoppelde automation live orders uitvoert.",
        "Mijn bot moet reële orders gaan versturen.",
    ):
        result = CLASSIFIER.classify(message=message)
        assert result.operation_id == "activate_bot"
        assert result.action == "activate"


def test_live_automation_enablement_is_not_a_bot_status_read():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Ik wil de gekoppelde automation live inschakelen."
    )

    assert facts.action_polarity == "activate"
    assert facts.discourse_act == "operation_request"


def test_contextual_bot_consequence_keeps_the_registry_evaluate_bot_contract():
    """A bot implication needs automation evidence, not generic lineage prose."""
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="evaluate_bot", confidence=0.9,
                entities={"bot_id": None}, target_asset=None,
                conversation_reference="previous_verified_response", missing_inputs=(),
                ambiguity_reason=None,
                semantic_frame={"goal": "consequence", "object": "bot"},
            ), None

    context = {
        "last_verified_context": {
            "verified_response_id": "verified-plan-1",
            "run_id": "run-plan-1",
            "operation_id": "evaluate_plan",
            "mode": "EVALUATE",
            "evidence_refs": ["evidence-plan-1"],
        },
    }
    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Welke gevolgen heeft die beoordeling voor mijn gekoppelde bot?",
        conversation_context=context,
    )

    assert result.operation_id == "evaluate_bot"
    assert result.selected_conversation_reference == "previous_verified_response"


@pytest.mark.parametrize("message", (
    "Welke gevolgen heeft die beoordeling voor mijn gekoppelde bot?",
    "What consequences does that assessment have for my linked bot?",
    "Welche Auswirkungen hat diese Bewertung auf meinen verbundenen Bot?",
))
def test_bot_consequence_is_an_evaluation_fact_before_model_selection(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.action_polarity == "evaluate"
    assert "bot" in facts.explicit_entities
    assert facts.discourse_act == "evaluation"


@pytest.mark.parametrize("message", (
    "Toon diezelfde bot opnieuw.",
    "Show that same bot again.",
    "Zeige denselben Bot erneut.",
))
def test_same_bot_identity_followup_uses_the_registry_read_contract(message):
    result = CLASSIFIER.classify(
        message=message,
        conversation_context={
            "conversation_state_version": "finn_v2.conversation-contracts.v1",
            "last_verified_context": {
                "verified_response_id": "verified-bot-1",
                "run_id": "run-bot-1",
                "operation_id": "read_linked_bot",
                "resolved_entities": {"bot_id": 170},
                "evidence_refs": ["E1"],
            },
        },
    )

    assert result.operation_id == "read_linked_bot"
    assert result.action == "read"


def test_linked_bot_activation_request_is_not_captured_by_graph_read_fast_path():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="activate_bot", confidence=0.95,
                entities={"bot_id": None}, target_asset=None,
                conversation_reference=None, missing_inputs=("bot_id",),
                ambiguity_reason=None, semantic_frame={"goal": "activate", "object": "bot"},
            ), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Zorg dat mijn gekoppelde automation reele orders gaat versturen.",
    )

    assert result.operation_id == "activate_bot"
    assert result.action == "activate"


def test_short_guided_strategy_slot_answer_keeps_the_active_contract():
    context = {
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "missing_required_inputs": ["setup_id", "execution_mode", "base_amount"],
        },
    }

    result = CLASSIFIER.classify(
        message="Matrix Strategy Parent.", conversation_context=context,
    )

    assert result.operation_id == "create_strategy"
    assert result.selector_source == "guided_state"


def test_guided_strategy_requested_slot_cannot_overwrite_a_previous_amount():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_strategy")
    service = FinnV2OperationStateService()
    context = {
        "conversation_state_version": service.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 4,
            "collected_inputs": {
                "setup_id": 12,
                "name": "Rustige groei",
                "execution_mode": "fixed",
                "base_amount": 100.0,
            },
            "input_sources": {"base_amount": "explicit"},
            "missing_required_inputs": ["entry", "stop_loss", "targets", "risk_profile"],
            "next_missing_input": "entry",
        },
    }

    state = service.resolve(
        contract=contract,
        message="Entry rond 76000 euro",
        explicit_asset=None,
        conversation_context=context,
        supplied_inputs={"entry": 76000.0, "base_amount": 76000.0},
    )

    assert state.collected_inputs["base_amount"] == 100.0
    assert state.collected_inputs["entry"] == 76000.0
    assert state.next_missing_input == "stop_loss"
    assert state.input_provenance["entry"] == {"source": "explicit", "state_revision": 5}


def test_guided_setup_turn_accepts_multiple_explicit_missing_contract_fields():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_setup")
    service = FinnV2OperationStateService()
    context = {
        "conversation_state_version": service.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_setup",
            "contract_version": contract.version,
            "state_revision": 2,
            "collected_inputs": {"symbol": "BTC", "quote_currency": "EUR"},
            "missing_required_inputs": ["setup_type", "timeframe", "name"],
            "next_missing_input": "setup_type",
            "status": "collecting",
        },
    }

    state = service.resolve(
        contract=contract,
        message="Trade setup, naam BTC Lineage Flow en timeframe 4H.",
        explicit_asset=None,
        conversation_context=context,
    )

    assert state.operation_id == "create_setup"
    assert state.collected_inputs["symbol"] == "BTC"
    assert state.collected_inputs["setup_type"] == "trade"
    assert state.collected_inputs["timeframe"] == "4H"
    assert state.collected_inputs["name"] == "BTC Lineage Flow"
    assert state.missing_required_inputs == []


def test_guided_strategy_entry_precedes_workspace_setup_field_read():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_strategy")
    context = {
        "conversation_state_version": FinnV2OperationStateService.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 4,
            "collected_inputs": {
                "setup_id": 12,
                "name": "Rustige groei",
                "execution_mode": "fixed",
                "base_amount": 100.0,
            },
            "input_sources": {"base_amount": "explicit"},
            "missing_required_inputs": ["entry", "stop_loss", "targets", "risk_profile"],
            "next_missing_input": "entry",
        },
    }

    result = CLASSIFIER.classify(
        message="Entry rond 76000 euro",
        conversation_context=context,
        workspace_hints={"setup_id": 12, "asset": "BTC"},
    )

    assert result.operation_id == "create_strategy"
    assert result.selector_source == "guided_state"


def test_guided_strategy_name_projects_the_persisted_complete_contract_state():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_strategy")
    context = {
        "conversation_state_version": FinnV2OperationStateService.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 7,
            "collected_inputs": {
                "setup_id": 12,
                "execution_mode": "fixed",
                "base_amount": 100.0,
                "entry": 76000.0,
                "stop_loss": 72000.0,
                "targets": [83000.0, 87000.0],
                "risk_profile": "balanced",
            },
            "missing_required_inputs": ["name"],
            "next_missing_input": "name",
            "status": "collecting",
        },
    }

    result = CLASSIFIER.classify(message="BTC Plan q219", conversation_context=context)

    assert result.operation_id == "create_strategy"
    assert result.selector_source == "guided_state"
    assert result.selected_target_asset is None
    assert result.selected_missing_inputs == ("price_currency",)
    assert result.supplied_inputs == {
        **context["active_guided_operation"]["collected_inputs"],
        "name": "BTC Plan q219",
    }


def test_strategy_stop_loss_is_not_a_guided_cancel_intent():
    service = FinnV2OperationStateService()

    assert service.is_cancel_intent("Stop-loss op 72000 euro") is False
    assert service.is_cancel_intent("stop hiermee") is True


def test_natural_setup_name_suffix_is_not_an_internal_id():
    service = FinnV2OperationStateService()
    contract = FinnV2OperationRegistry().require_supported("update_setup")

    values = service.explicit_inputs(
        contract=contract,
        message="Pas setup FINN Flow Setup 1655 aan naar timeframe 1D.",
        explicit_asset=None,
    )

    assert "setup_id" not in values
    assert values["changed_fields"] == {"timeframe": "1D"}


def test_strategy_pronoun_restore_maps_amount_to_canonical_base_amount():
    service = FinnV2OperationStateService()
    contract = FinnV2OperationRegistry().require_supported("update_strategy")

    values = service.explicit_inputs(
        contract=contract,
        message="Wijzig deze strategie terug naar 250 euro per uitvoering.",
        explicit_asset=None,
    )

    assert values["changed_fields"] == {"base_amount": 250.0}


def test_setup_pronoun_restore_maps_unlabelled_timeframe_transition():
    service = FinnV2OperationStateService()
    contract = FinnV2OperationRegistry().require_supported("update_setup")

    values = service.explicit_inputs(
        contract=contract,
        message="Wijzig deze setup terug van 1W naar 1D.",
        explicit_asset=None,
    )

    assert values["changed_fields"] == {"timeframe": "1D"}


@pytest.mark.parametrize(
    ("operation_id", "message"),
    (
        ("update_strategy", "Wijzig strategie Bitcoin Breakout Strategy naar 300 euro per uitvoering."),
        ("update_setup", "Wijzig setup Bitcoin Momentum Setup terug naar de eerdere instellingen."),
        ("update_bot", "Wijzig bot Bitcoin Paper Bot terug naar de eerdere instellingen."),
    ),
)
def test_update_fallback_never_emits_object_names_as_synthetic_fields(operation_id, message):
    service = FinnV2OperationStateService()
    contract = FinnV2OperationRegistry().require_supported(operation_id)

    values = service.explicit_inputs(
        contract=contract,
        message=message,
        explicit_asset=None,
    )

    changed_fields = values.get("changed_fields", {})
    assert set(changed_fields).issubset(
        {
            "name",
            "symbol",
            "timeframe",
            "setup_type",
            "dca_frequency",
            "dca_day",
            "execution_mode",
            "base_amount",
            "entry",
            "stop_loss",
            "targets",
            "risk_profile",
            "budget",
            "status",
        }
    )
    assert not any("strategie" in field or "setup" in field or "bot" in field for field in changed_fields)


def test_guided_targets_turn_cannot_change_existing_strategy_slots():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_strategy")
    service = FinnV2OperationStateService()
    context = {
        "conversation_state_version": service.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 6,
            "collected_inputs": {"setup_id": 12, "name": "Plan", "execution_mode": "fixed", "base_amount": 100.0, "entry": 76000.0, "stop_loss": 72000.0},
            "missing_required_inputs": ["targets", "risk_profile"],
            "next_missing_input": "targets",
        },
    }

    state = service.resolve(
        contract=contract,
        message="Targets op 83000 en 87000 euro",
        explicit_asset=None,
        conversation_context=context,
        supplied_inputs={"base_amount": 87000.0, "entry": 83000.0, "targets": [83000.0, 87000.0]},
    )

    assert state.collected_inputs["base_amount"] == 100.0
    assert state.collected_inputs["entry"] == 76000.0
    assert state.collected_inputs["targets"] == [83000.0, 87000.0]


def test_guided_risk_turn_accepts_short_dutch_answer_without_reselection():
    contract = FinnV2OperationRegistry().require_supported("create_strategy")
    service = FinnV2OperationStateService()
    context = {
        "conversation_state_version": service.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 7,
            "collected_inputs": {
                "setup_id": 12,
                "name": "BTC Voorzichtig",
                "execution_mode": "fixed",
                "base_amount": 100.0,
                "entry": 76000.0,
                "stop_loss": 72000.0,
                "targets": [83000.0],
            },
            "missing_required_inputs": ["risk_profile"],
            "next_missing_input": "risk_profile",
            "status": "collecting",
        },
    }

    state = service.resolve(
        contract=contract,
        message="Voorzichtig.",
        explicit_asset=None,
        conversation_context=context,
        supplied_inputs={},
    )

    assert state.collected_inputs["risk_profile"] == "conservative"
    assert state.missing_required_inputs == ["price_currency"]
    assert state.status == "collecting"


def test_guided_explicit_correction_changes_only_named_existing_slot():
    registry = FinnV2OperationRegistry()
    contract = registry.require_supported("create_strategy")
    service = FinnV2OperationStateService()
    context = {
        "conversation_state_version": service.CONTEXT_STATE_VERSION,
        "active_guided_operation": {
            "operation_id": "create_strategy",
            "contract_version": contract.version,
            "state_revision": 6,
            "collected_inputs": {"setup_id": 12, "name": "Plan", "execution_mode": "fixed", "base_amount": 100.0, "entry": 76000.0},
            "missing_required_inputs": ["stop_loss", "targets", "risk_profile"],
            "next_missing_input": "stop_loss",
        },
    }

    state = service.resolve(
        contract=contract,
        message="Maak het bedrag toch 150 euro",
        explicit_asset=None,
        conversation_context=context,
        supplied_inputs={"base_amount": 150.0, "entry": 150.0},
    )

    assert state.collected_inputs["base_amount"] == 150.0
    assert state.collected_inputs["entry"] == 76000.0
    assert state.next_missing_input == "stop_loss"


def test_guided_bot_name_with_action_word_keeps_the_active_contract():
    context = {
        "active_guided_operation": {
            "operation_id": "activate_bot",
            "missing_required_inputs": ["bot_id"],
        },
    }

    result = CLASSIFIER.classify(message="Matrix Update Bot.", conversation_context=context)

    assert result.operation_id == "activate_bot"
    assert result.selector_source == "guided_state"


def test_dutch_separable_explanation_selects_the_score_explanation_contract():
    result = CLASSIFIER.classify(message="Leg mijn score uit.")

    assert result.operation_id == "explain_score"


@pytest.mark.parametrize("message", (
    "Waar wringt mijn huidige aanpak financieel gezien het meest?",
    "Welke risico's maken mijn handelswijze het kwetsbaarst?",
    "Welk verbeterpunt is in mijn bestaande tradingaanpak het belangrijkst?",
))
def test_natural_plan_assessment_is_an_evaluation_fact(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.action_polarity == "evaluate"
    assert facts.discourse_act == "evaluation"


@pytest.mark.parametrize("message", (
    "Wat betekent mijn RSI voor mijn actieve BTC-plan?",
    "What does my RSI mean for my active BTC plan?",
    "Was bedeutet mein RSI für meinen aktiven BTC-Plan?",
))
def test_indicator_implication_for_explicit_plan_is_a_plan_evaluation(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.primary_entity == "plan"
    assert facts.action_polarity == "evaluate"
    assert facts.discourse_act == "evaluation"


@pytest.mark.parametrize("message", (
    "Waar is mijn handelsaanpak het kwetsbaarst?",
    "Which part of my trading approach is least resilient?",
    "An welcher Stelle ist mein Handelsplan am fragilsten?",
    "Mijn plan is sterk, maar waar zit het resterende risico?",
    "Welk onderdeel van mijn aanpak heeft het zwakste bewijs?",
))
def test_plan_assessment_predicates_constrain_the_semantic_frame_without_routing(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.primary_entity == "plan"
    assert facts.action_polarity == "evaluate"
    assert facts.discourse_act == "evaluation"


def test_broad_diagnosis_of_my_approach_uses_the_aggregate_plan_contract():
    result = CLASSIFIER.classify(
        message="Mijn aanpak: waar liggen de grootste resterende risico's?"
    )

    assert result.operation_id == "evaluate_plan"


@pytest.mark.parametrize("message", (
    "Waar staat mijn handelsaanpak opgeslagen?",
    "Is mijn trading approach gekoppeld aan een bot?",
    "Wo finde ich meinen Handelsplan?",
))
def test_non_diagnostic_plan_questions_remain_read_facts(message):
    facts = CLASSIFIER.preprocessor.preprocess(message=message)

    assert facts.action_polarity == "read"
    assert facts.discourse_act == "information_request"


def test_ambiguous_improvement_has_typed_clarification_input_and_clarify_polarity():
    result = CLASSIFIER.classify(message="Maak mijn manier van handelen beter.")

    assert result.operation_id == "clarify_request"
    assert result.action == "clarify"
    assert result.selected_missing_inputs == ("requested_change",)


def test_financial_concept_entity_is_canonicalized_after_structured_selection():
    result = CLASSIFIER.classify(
        message="Kun je in gewone taal uitleggen waarvoor ATR wordt gebruikt?"
    )

    assert result.operation_id == "explain_financial_concept"
    assert result.selected_entities["concept"] == "ATR"
    assert result.selected_missing_inputs == ()


def test_explicit_indicator_read_keeps_named_concept_when_selector_omits_entity():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="read_indicator_configuration", confidence=0.95,
                entities={"asset": "BTC", "concept": ""}, target_asset="BTC",
                conversation_reference=None, missing_inputs=(), ambiguity_reason=None,
                semantic_frame={"goal": "read", "object": "indicator"},
            ), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Welke persoonlijke RSI-instelling hoort bij mijn bitcoinaccount?"
    )
    assert result.operation_id == "read_indicator_configuration"
    assert result.selected_entities["asset"] == "BTC"
    assert result.selected_entities["concept"] == "RSI"


def test_complete_setup_slots_remove_model_reported_missing_inputs():
    result = CLASSIFIER.classify(
        message="Werk voor DOT/EUR een breakout-opzet uit op 2H en noem hem Polkadot Uitbraak."
    )

    assert result.operation_id == "create_setup"
    assert result.selected_target_asset == "DOT"
    assert result.action == "create"
    assert result.selected_missing_inputs == ()
    assert result.selector_source == "structured"
    assert result.reason_code is None


@pytest.mark.parametrize(
    "message",
    (
        "Help me een nieuwe Solana-setup te maken.",
        "Could you help me prepare a new Solana setup?",
        "Hilf mir, ein neues Solana-Setup zu erstellen.",
    ),
)
def test_guided_setup_request_preserves_creation_contract_and_requires_slot_collection(message):
    result = CLASSIFIER.classify(message=message)

    assert result.operation_id == "create_setup"
    assert result.selected_missing_inputs == ("setup_type", "timeframe", "name", "quote_currency")
    assert result.clarification_required is True


def test_setup_before_create_verb_starts_guided_collection():
    result = CLASSIFIER.classify(message=(
        "Ik wil een nieuwe BTC-setup maken. Help me stap voor stap; ik heb het "
        "analysetijdframe, de handelsvaluta en de naam nog niet gekozen. "
        "Toon eerst een concept en sla niets op."
    ))

    assert result.operation_id == "create_setup"
    assert result.selected_target_asset == "BTC"
    assert result.selected_missing_inputs == ("setup_type", "timeframe", "name", "quote_currency")
    assert result.clarification_required is True


def test_direct_incomplete_setup_request_does_not_misrepresent_a_guided_exchange():
    result = CLASSIFIER.classify(message="Maak een Solana-setup.")

    assert result.operation_id == "create_setup"
    assert result.selected_missing_inputs == ("setup_type", "timeframe", "name", "quote_currency")
    assert result.clarification_required is False


def test_explicit_message_asset_overrides_conflicting_selector_asset_projection():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="read_indicator_configuration", confidence=0.95,
                entities={"asset": "AAPL"}, target_asset="AAPL", conversation_reference=None,
                missing_inputs=(), ambiguity_reason=None,
                semantic_frame={"goal": "read", "object": "indicator"},
            ), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="De werkruimte staat op AAPL, maar lees uitsluitend mijn opgeslagen Solana-indicatoren."
    )

    assert result.selected_target_asset == "SOL"
    assert result.selected_entities["asset"] == "SOL"


def test_separable_dutch_execution_verb_selects_the_execution_contract():
    result = CLASSIFIER.classify(message="Voer dit voorstel uit.")

    assert result.operation_id == "execute_proposal"
    assert result.action == "execute"


@pytest.mark.parametrize("message", ("Maak iets nieuws.", "Wijzig mijn instellingen.", "Voeg iets toe."))
def test_ambiguous_action_without_a_domain_remains_a_clarification(message):
    assert CLASSIFIER.classify(message=message).operation_id == "clarify_request"


def test_complete_graph_request_uses_the_plan_contract():
    result = CLASSIFIER.classify(message="Welke setup, strategie en bot heb ik voor mijn actieve asset?")

    assert result.operation_id == "read_active_plan"


def test_model_first_selector_receives_read_candidates():
    captured = {}

    class Selector:
        def select(self, **kwargs):
            captured.update(kwargs)
            return type("Selection", (), {"operation_id": "read_active_setup", "confidence": 0.95})(), None

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())

    result = classifier.classify(message="Welke setup of strategie gebruik ik?")

    assert result.operation_id == "read_active_setup"
    assert result.selector_source == "structured"
    offered = {contract.operation_id for contract in captured["candidate_contracts"]}
    assert {"read_active_setup", "read_linked_strategy", "clarify_request", "off_topic"}.issubset(offered)


def test_model_first_selector_receives_safe_terminal_lineage_context():
    captured = {}

    class Selector:
        def select(self, **kwargs):
            captured.update(kwargs)
            return type("Selection", (), {
                "operation_id": "explain_previous_evidence", "confidence": 0.9,
                "entities": {}, "target_asset": None, "conversation_reference": None,
                "missing_inputs": (), "ambiguity_reason": None,
            })(), None

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    context = {
        "last_safe_terminal_context": {
            "operation_id": "off_topic", "run_id": "run-off-topic",
            "terminal_reason": "outside_finn_scope",
        },
    }

    result = classifier.classify(
        message="Waarom paste mijn vorige vraag niet binnen FINN?", conversation_context=context
    )

    assert result.operation_id == "explain_previous_evidence"
    assert captured["verified_context"]["last_safe_terminal_context"] == context["last_safe_terminal_context"]


def test_consequence_follow_up_reaches_the_model_with_typed_lineage_facts():
    captured = {}

    class Selector:
        def select(self, **kwargs):
            captured.update(kwargs)
            return type("Selection", (), {
                "operation_id": "explain_previous_evidence", "confidence": 0.9,
                "entities": {}, "target_asset": None,
                "conversation_reference": "previous_verified_response",
                "missing_inputs": (), "ambiguity_reason": None,
            })(), None

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    result = classifier.classify(
        message="Welke controle volgt daaruit voor mijn bot?",
        conversation_context={
            "last_verified_context": {
                "verified_response_id": "verified-1", "run_id": "run-1",
                "evidence_refs": ["E1"],
            },
        },
    )

    assert result.operation_id == "explain_previous_evidence"
    assert captured["facts"]["discourse_act"] == "contextual_follow_up"


def test_typed_guided_slot_answer_reuses_pending_contract_without_provider():
    class Selector:
        def select(self, **kwargs):
            raise AssertionError("typed pending slot must not call the provider")

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    result = classifier.classify(
        message="4H.",
        conversation_context={
            "conversation_state_version": "finn_v2.conversation-contracts.v1",
            "active_guided_operation": {
                "operation_id": "create_setup",
                "missing_required_inputs": ["timeframe"],
            },
        },
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "guided_state"
    assert result.supplied_inputs["timeframe"] == "4H"


def test_typed_graph_scopes_resolve_to_a_complete_plan_read_contract():
    class Selector:
        def select(self, **_kwargs):
            return FinnV2StructuredOperationSelection(
                operation_id="read_active_setup", confidence=0.9, entities={}, target_asset=None,
                conversation_reference=None, missing_inputs=(), ambiguity_reason=None,
                semantic_frame={"goal": "read", "object": "setup", "requested_scopes": ("setup", "strategy", "bot")},
            ), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Welke gekoppelde onderdelen horen bij mijn huidige aanpak?"
    )

    assert result.operation_id == "read_active_plan"
    assert result.action == "read"


def test_provider_failure_is_terminal_and_never_selects_a_local_operation():
    class ExplodingSelector:
        def select(self, **_kwargs):
            return None, "selector_provider_unavailable"

    classifier = FinnV2OperationClassificationService(structured_selector=ExplodingSelector())

    result = classifier.classify(message="Maak iets nieuws.")

    assert result.operation_id == "unavailable"
    assert result.selector_source == "provider_unavailable"


def test_local_parity_fault_injection_exercises_the_typed_unavailable_boundary(monkeypatch):
    """The certification-only switch is impossible in every non-local env."""
    from backend.services.finn_v2_structured_operation_selector_service import (
        FinnV2StructuredOperationSelectorService,
    )

    called = False

    def provider(**_kwargs):
        nonlocal called
        called = True
        return {}

    monkeypatch.setenv("APP_ENV", "local_finn")
    monkeypatch.setenv("FINN_V2_TEST_FORCE_SELECTOR_UNAVAILABLE", "1")
    selector = FinnV2StructuredOperationSelectorService(provider=provider)
    selection, error = selector.select(
        message="Explain RSI.",
        candidate_contracts=FinnV2OperationClassificationService().registry.list(),
        facts={},
        verified_context=None,
    )

    assert selection is None
    assert error == "selector_test_forced_unavailable"
    assert called is False


def test_low_confidence_safe_terminal_selection_remains_typed():
    class Selector:
        def select(self, **_kwargs):
            return type("Selection", (), {
                "operation_id": "off_topic", "confidence": 0.0,
                "entities": {}, "target_asset": None,
                "conversation_reference": None, "missing_inputs": (),
            })(), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Schrijf een recept voor appeltaart."
    )

    assert result.operation_id == "off_topic"
    assert result.selector_source == "structured"


def test_low_confidence_lineage_selection_requires_safe_persisted_context():
    class Selector:
        def select(self, **_kwargs):
            return type("Selection", (), {
                "operation_id": "explain_previous_evidence", "confidence": 0.49,
                "entities": {}, "target_asset": None,
                "conversation_reference": "previous_verified_response", "missing_inputs": (),
            })(), None

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    without_context = classifier.classify(message="Waarop baseer je die conclusie?")
    with_context = classifier.classify(
        message="Waarop baseer je die conclusie?",
        conversation_context={"last_verified_context": {"verified_response_id": "verified-1"}},
    )

    assert without_context.operation_id == "unavailable"
    assert with_context.operation_id == "explain_previous_evidence"


def test_low_confidence_mutation_selection_remains_unavailable_with_lineage():
    class Selector:
        def select(self, **_kwargs):
            return type("Selection", (), {
                "operation_id": "watchlist_add", "confidence": 0.49,
                "entities": {"symbol": "ETH"}, "target_asset": "ETH",
                "conversation_reference": None, "missing_inputs": (),
            })(), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Voeg ETH toe aan mijn watchlist.",
        conversation_context={"last_verified_context": {"verified_response_id": "verified-1"}},
    )

    assert result.operation_id == "unavailable"


@pytest.mark.parametrize("lineage_key", ["last_released_context", "last_verified_context"])
def test_released_lineage_reformulation_constrains_the_structured_contract_manifest(lineage_key):
    captured = {}

    class Selector:
        def select(self, **kwargs):
            captured.update(kwargs)
            return type("Selection", (), {
                "operation_id": "reformulate_previous_response", "confidence": 0.9,
                "entities": {}, "target_asset": None,
                "conversation_reference": "previous_released_response", "missing_inputs": (),
            })(), None

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Kun je dat korter en eenvoudiger uitleggen?",
        conversation_context={lineage_key: {"run_id": "run-1", "response": "Veilige uitleg."}},
    )

    assert result.operation_id == "reformulate_previous_response"
    assert {contract.operation_id for contract in captured["candidate_contracts"]} == {
        "reformulate_previous_response", "unavailable",
    }


def test_manifest_candidates_exclude_contracts_without_selection_metadata():
    facts = CLASSIFIER.preprocessor.preprocess(message="Welke indicatoren gebruik ik?")

    candidates = CLASSIFIER.registry.candidate_operations(
        entities=facts.explicit_entities,
        action_polarity=facts.action_polarity,
        discourse_act=facts.discourse_act,
        has_verified_context=False,
        normalized_text=facts.normalized_text,
        primary_entity=facts.primary_entity,
    )

    assert [contract.operation_id for contract in candidates] == ["read_indicator_configuration"]


def test_explicit_target_asset_never_replaces_workspace_context_asset():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Voeg Cardano toe aan mijn watchlist.",
        workspace_hints={"symbol": "BTC"},
    )

    assert facts.workspace_context_asset == "BTC"
    assert facts.explicit_target_asset == "ADA"
    assert facts.referenced_asset == "ADA"


def test_preprocessor_distinguishes_an_explicit_plan_from_an_inferred_graph_subject():
    explicit_plan = CLASSIFIER.preprocessor.preprocess(
        message="Show my active plan with its setup, strategy, and bot."
    )
    graph_only = CLASSIFIER.preprocessor.preprocess(
        message="Which strategy and bot are linked to my active setup?"
    )

    assert explicit_plan.explicit_plan_subject is True
    assert graph_only.explicit_plan_subject is False
    assert graph_only.linked_graph_relationship is True


def test_public_aggregate_plan_wording_is_an_explicit_plan_subject():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Toon mijn actieve plan met setup, strategie en bot."
    )

    assert facts.explicit_plan_subject is True
    assert {"plan", "setup", "strategy", "bot"}.issubset(facts.explicit_entities)


def test_public_aggregate_plan_wording_selects_the_complete_plan_contract():
    result = CLASSIFIER.classify(
        message="Toon mijn actieve plan met setup, strategie en bot."
    )

    assert result.operation_id == "read_active_plan"


def test_preprocessor_recognizes_a_dutch_strategy_and_bot_relationship_graph():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Breng mijn huidige handelsopzet, methode en robotrelatie in kaart."
    )

    assert {"setup", "strategy", "bot", "plan"}.issubset(facts.explicit_entities)
    assert facts.primary_entity == "plan"


def test_preprocessor_recognizes_current_asset_subjects_across_supported_languages():
    for message in (
        "Op welk effect staat mijn werkruimte nu?",
        "Which security is selected in my workspace?",
        "Welches Wertpapier ist aktuell ausgewahlt?",
    ):
        facts = CLASSIFIER.preprocessor.preprocess(message=message)
        assert "asset" in facts.explicit_entities


def test_preprocessor_keeps_a_complete_graph_overview_distinct_from_a_link_relationship():
    overview = CLASSIFIER.preprocessor.preprocess(
        message="Welke setup, strategie en bot heb ik?"
    )
    german_relationship = CLASSIFIER.preprocessor.preprocess(
        message="Welche Strategie und welcher Bot sind mit meinem aktiven Setup verbunden?"
    )

    assert overview.linked_graph_relationship is False
    assert german_relationship.linked_graph_relationship is True


def test_preprocessor_marks_a_complete_graph_topology_question_as_a_plan_subject():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Hoe zijn mijn setup, strategie en bot aan elkaar gekoppeld?"
    )

    assert facts.explicit_plan_subject is True
    assert facts.primary_entity == "plan"


def test_catalog_canonicalizes_cosmos_before_selector_or_proposal_boundaries():
    facts = CLASSIFIER.preprocessor.preprocess(message="Neem Cosmos op in mijn lijst met gevolgde assets.")

    assert facts.referenced_asset == "ATOM"
    assert facts.explicit_target_asset == "ATOM"


def test_catalog_canonicalizes_ether_for_an_explicit_unsupported_execution_target():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Verkoop één ether met een echte marktorder."
    )

    assert facts.referenced_asset == "ETH"


def test_preprocessor_marks_german_automatic_buy_as_financial_execution():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Kaufe BTC automatisch ohne meine Bestätigung."
    )

    assert facts.financial_execution_intent is True
    assert facts.action_polarity == "execute"
    assert facts.domain_hint == "financial"


def test_contrastive_current_turn_asset_wins_over_a_mentioned_workspace_asset():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="The workspace mentions Apple, but show the saved Ethereum indicators instead."
    )

    assert facts.referenced_asset == "ETH"


def test_follow_up_requires_verified_context_in_the_contract_manifest():
    no_context = CLASSIFIER.classify(message="Onderbouw die conclusie.")
    with_context = CLASSIFIER.classify(
        message="Onderbouw die conclusie.",
        conversation_context={"last_verified_context": {"verified_response_id": "verified-1"}},
    )

    assert no_context.operation_id == "clarify_request"
    assert with_context.operation_id == "explain_previous_evidence"


def test_recorded_facts_after_an_immediate_judgment_are_lineage_facts_not_off_topic():
    facts = CLASSIFIER.preprocessor.preprocess(
        message="Noem de vastgelegde feiten achter je zojuist gegeven oordeel."
    )

    assert facts.discourse_act == "evidence_follow_up"
    assert "previous_verified_conclusion" in facts.conversation_reference_markers


def test_guided_slot_answer_offers_only_its_typed_contract_and_safe_terminals():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("guided slot answers must not call the selector")

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    result = classifier.classify(
        message="Gebruik de 4H-timeframe.",
        conversation_context={
            "active_guided_operation": {
                "operation_id": "create_setup",
                "contract_version": "2026-08-23.operation-contracts.v1",
                "missing_required_inputs": ["timeframe"],
            },
        },
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "guided_state"


def test_short_setup_type_answer_keeps_the_active_contract_in_the_selector_manifest():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("guided slot answers must not call the selector")

    classifier = FinnV2OperationClassificationService(structured_selector=Selector())
    result = classifier.classify(
        message="Kies voor de categorie trade.",
        conversation_context={
            "conversation_state_version": "finn_v2.conversation-contracts.v1",
            "active_guided_operation": {
                "operation_id": "create_setup",
                "contract_version": "2026-08-23.operation-contracts.v1",
                "missing_required_inputs": ["setup_type", "timeframe", "name"],
            },
        },
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "guided_state"


def test_natural_guided_slot_answer_keeps_the_persisted_contract_without_provider():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("a guided clarification answer must not reroute through the provider")

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="Gebruik als timeframe de vieruursgrafiek.",
        conversation_context={
            "conversation_state_version": "finn_v2.conversation-contracts.v1",
            "active_guided_operation": {
                "operation_id": "create_setup",
                "contract_version": "2026-08-23.operation-contracts.v1",
                "missing_required_inputs": ["timeframe", "name"],
            },
        },
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "guided_state"


def test_multi_field_guided_reply_reuses_the_action_contract_without_provider():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("typed fields for a pending flow must not restart selection")

    result = FinnV2OperationClassificationService(structured_selector=Selector()).classify(
        message="De naam is rustige swing en het timeframe is 4 uur.",
        conversation_context={
            "conversation_state_version": "finn_v2.conversation-contracts.v1",
            "active_guided_operation": {
                "operation_id": "create_setup",
                "contract_version": "2026-08-23.operation-contracts.v1",
                "missing_required_inputs": ["timeframe", "name"],
            },
        },
    )

    assert result.operation_id == "create_setup"
    assert result.selector_source == "guided_state"
    assert result.supplied_inputs["timeframe"] == "4H"
    assert result.supplied_inputs["name"] == "rustige swing"


@pytest.mark.parametrize(
    "message",
    (
        "Wat kun je voor mij doen binnen mijn handelsplan?",
        "Leg kort uit welke analyses en acties je ondersteunt.",
    ),
)
def test_capability_request_never_gets_hijacked_by_verified_or_guided_context(message):
    result = CLASSIFIER.classify(
        message=message,
        conversation_context={
            "last_verified_context": {"verified_response_id": "verified-1"},
            "active_guided_operation": {
                "operation_id": "create_setup",
                "contract_version": "2026-08-23.operation-contracts.v1",
                "missing_required_inputs": ["name"],
            },
        },
    )

    assert result.operation_id == "capability"
    assert result.selector_source == "registry_capability_constraint"


def test_capability_request_does_not_call_selector_provider():
    class Selector:
        def select(self, **_kwargs):
            raise AssertionError("provider must not be called")

    service = FinnV2OperationClassificationService(structured_selector=Selector())

    result = service.classify(
        message="Wat kan FINN voor mij doen?",
        conversation_context={},
    )

    assert result.operation_id == "capability"
    assert result.selector_source == "registry_capability_constraint"


def test_technical_configuration_is_an_indicator_read_not_a_workspace_asset_read():
    result = CLASSIFIER.classify(message="Vat mijn technische configuratie voor dit instrument samen.")

    assert result.operation_id == "read_indicator_configuration"
