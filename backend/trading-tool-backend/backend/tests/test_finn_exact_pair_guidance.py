from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService
from backend.services.finn_v2_responses_proposal_selection import FinnResponsesProposalSelection
from backend.services.finn_v2_responses_tool_catalog import FinnResponsesToolCatalog


def _setup(message, *, previous=None, explicit_asset="ETH"):
    service = FinnV2OperationStateService()
    contract = FinnV2OperationRegistry().require_supported("create_setup")
    return service.resolve(
        contract=contract, message=message, explicit_asset=explicit_asset,
        conversation_context={"active_guided_operation": previous.dict()} if previous else {},
        supplied_inputs={"setup_type": "dca"} if previous is None else {},
        model_tool_inputs=True,
    )


def test_crypto_setup_asks_for_pair_even_with_euro_amount_and_preserves_all_other_slots():
    first = _setup(
        "Maak een ETH DCA-setup met naam ETH maandag, 1D, wekelijks op maandag, "
        "vast €100 per aankoop."
    )
    assert first.status == "collecting"
    assert first.missing_required_inputs == ["quote_currency"]
    assert first.collected_inputs["base_amount"] == 100
    assert first.collected_inputs["dca_day"] == "monday"
    assert "EUR" in FinnV2OperationStateService.clarification_question(
        first.next_missing_input, locale="nl"
    )

    completed = _setup("EUR", previous=first, explicit_asset=None)
    assert completed.status == "complete"
    assert completed.collected_inputs["quote_currency"] == "EUR"
    assert completed.collected_inputs["name"] == "ETH maandag"
    assert completed.collected_inputs["base_amount"] == 100


def test_explicit_crypto_pair_is_preserved_in_first_turn():
    state = _setup(
        "Maak een ETH/USDT DCA-setup met naam ETH maandag, 1D, wekelijks op maandag, "
        "vast €100 per aankoop."
    )
    assert state.status == "complete"
    assert state.collected_inputs["symbol"] == "ETH"
    assert state.collected_inputs["quote_currency"] == "USDT"


def test_named_euro_variant_is_explicit_even_with_euro_investment_amount():
    state = _setup(
        "Maak een ETH-setup voor de eurovariant met naam ETH maandag, "
        "1D, wekelijks op maandag, vast €100 per aankoop."
    )
    assert state.collected_inputs["quote_currency"] == "EUR"
    assert state.input_sources["quote_currency"] == "explicit"


def test_natural_euro_pair_answer_survives_later_setup_turns():
    first = _setup(
        "Maak een ETH DCA-setup met 1D, wekelijks op maandag, vast €100 per aankoop."
    )
    assert first.next_missing_input == "name"

    named = _setup("Noem het ETH maandag", previous=first, explicit_asset=None)
    assert named.next_missing_input == "quote_currency"

    chosen = _setup("De eurovariant graag", previous=named, explicit_asset=None)
    assert chosen.collected_inputs["quote_currency"] == "EUR"
    assert chosen.input_sources["quote_currency"] == "explicit"
    assert chosen.status == "complete"


def test_asset_correction_never_reuses_previous_quote():
    first = _setup(
        "Maak een ETH/EUR DCA-setup met naam ETH maandag, 1D, wekelijks op maandag, "
        "vast €100 per aankoop."
    )
    corrected = _setup("Maak dit voor BTC in plaats van ETH.", previous=first,
                       explicit_asset="BTC")
    assert corrected.collected_inputs["symbol"] == "BTC"
    assert "quote_currency" not in corrected.collected_inputs
    assert "quote_currency" in corrected.missing_required_inputs


def _proposal_with_watchlist(message, pairs, *, conversation_context=None):
    call = FinnResponsesToolCatalog().validate(
        "create_dca_plan_proposal",
        {"operation_id": "create_setup", "draft_intent": "new", "inputs": {
            "setup_type": "dca", "timeframe": "1D", "name": "BTC plan",
            "dca_frequency": "weekly", "dca_day": "monday",
            "dca_amount_mode": "fixed", "base_amount": 100,
        }},
    )
    return FinnResponsesProposalSelection().from_call(
        call=call, message=message, conversation_context=conversation_context or {}, verified_asset="BTC",
        read_context=[{"status": "completed", "results": [{
            "scope": "read_watchlist", "status": "completed",
            "data": {"symbols": [{"symbol": "BTC", "quote_currency": quote} for quote in pairs]},
        }]}],
    ).request_plan.operation_state


def test_unique_verified_watchlist_pair_resolves_setup_quote():
    state = _proposal_with_watchlist("Maak een BTC DCA-setup", ["EUR"])
    assert state["collected_inputs"]["quote_currency"] == "EUR"
    assert state["input_sources"]["quote_currency"] == "verified_watchlist"


def test_euro_investment_amount_does_not_override_unique_usdt_market():
    state = _proposal_with_watchlist(
        "Maak een BTC DCA-setup, ik leg €200 per week in euro in.", ["USDT"]
    )
    assert state["collected_inputs"]["quote_currency"] == "USDT"
    assert state["input_sources"]["quote_currency"] == "verified_watchlist"


def test_ambiguous_watchlist_does_not_choose_pair_and_explicit_choice_wins():
    ambiguous = _proposal_with_watchlist("Maak een BTC DCA-setup", ["EUR", "USDT"])
    assert "quote_currency" not in ambiguous["collected_inputs"]
    explicit = _proposal_with_watchlist("Maak een BTC/USDT DCA-setup", ["EUR"])
    assert explicit["collected_inputs"]["quote_currency"] == "USDT"


def test_prior_explicit_pair_wins_over_ambiguous_watchlist_in_later_chat_turn():
    state = _proposal_with_watchlist(
        "Maak nog een BTC DCA-setup", ["EUR", "USDT"],
        conversation_context={"last_setup_pair_choice": {
            "symbol": "BTC", "quote_currency": "EUR",
        }},
    )
    assert state["collected_inputs"]["quote_currency"] == "EUR"
    assert state["input_sources"]["quote_currency"] == "conversation_explicit"

    other_asset_choice = _proposal_with_watchlist(
        "Maak een BTC DCA-setup", ["EUR", "USDT"],
        conversation_context={"last_setup_pair_choice": {
            "symbol": "ETH", "quote_currency": "EUR",
        }},
    )
    assert "quote_currency" not in other_asset_choice["collected_inputs"]
