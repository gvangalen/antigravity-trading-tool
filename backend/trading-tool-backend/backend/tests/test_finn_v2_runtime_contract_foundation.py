from __future__ import annotations

import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.domain.finn_v2_runtime_contract import (
    RUNTIME_CONTRACT_VERSION,
    RuntimeContractConflictError,
    RuntimeContractImmutableFieldError,
    new_runtime_contract_state,
    record_final_operation,
    record_initial_intent,
    record_contextual_inputs,
    record_action_result,
    record_proposal_lifecycle,
    record_selection,
    record_guided_draft,
    seal_resolved_action_envelope,
    terminal_projection,
)
from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry
from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import FinnV2RuntimeContractRepository
from backend.services.finn_v2_run_service import FinnV2RunService, _verified_closed_review_evidence
from backend.services.finn_memory_nomination_service import MemoryNomination


@pytest.mark.parametrize("scope,operation", [
    ("read_watchlist", "read_watchlist"),
    ("read_active_asset", "read_active_asset"),
])
def test_verified_direct_owner_read_gets_registry_operation(scope, operation):
    exchange = {"tool_trace": [{"name": "get_active_asset_context", "result": {
        "results": [{"scope": scope, "status": "completed"}],
    }}]}
    assert FinnV2RunService._verified_direct_read_operation(exchange) == operation
    assert FinnV2RunService._verified_direct_read_operation({"tool_trace": [
        *exchange["tool_trace"],
        {"name": "get_other_context", "result": {"results": [
            {"scope": "read_portfolio", "status": "completed"},
        ]}},
    ]}) is None
    assert FinnV2RunService._verified_direct_read_operation({"tool_trace": [
        *exchange["tool_trace"], {"name": "remove_watchlist_proposal"},
    ]}) is None


def test_released_tool_free_reformulation_gets_its_operation_without_guessing():
    previous = {
        "run_id": "prior-run", "terminal_status": "completed",
        "answer": "Op je watchlist staan BTC/USDT en ETH/EUR.",
    }
    assert FinnV2RunService._verified_reformulation_operation(
        "Leg dat eenvoudiger uit.", previous, {"tool_trace": []},
    ) == "reformulate_previous_response"
    assert FinnV2RunService._verified_reformulation_operation(
        "Vat mijn laatste antwoord beknopt samen.", previous, {"tool_trace": []},
    ) == "reformulate_previous_response"
    assert FinnV2RunService._verified_reformulation_operation(
        "Wat staat er nu op mijn watchlist?", previous, {"tool_trace": []},
    ) is None
    assert FinnV2RunService._verified_reformulation_operation(
        "Leg dat eenvoudiger uit.", previous, {"tool_trace": [{"name": "get_active_asset_context"}]},
    ) is None
    assert FinnV2RunService._verified_reformulation_operation(
        "Leg dat eenvoudiger uit.", {**previous, "terminal_status": "unavailable"}, {"tool_trace": []},
    ) is None

from backend.services.finn_v2_responses_answer_verifier import FinnResponsesVerifiedAnswer
from backend.services.finn_v2_flag_service import FinnV2FlagService
from backend.services.finn_v2_operation_state_service import FinnV2OperationStateService
from backend.schemas.finn_v2_schema import VerifiedResponse


ROOT = Path(__file__).resolve().parents[1]


def _run():
    return SimpleNamespace(
        id="run-contract-1",
        conversation_id="conversation-contract-1",
        trace_id="trace-contract-1",
        user_id=7,
        message="Beoordeel mijn BTC-plan.",
    )


def test_verified_read_losing_to_cancel_is_a_benign_terminal_race():
    service = FinnV2RunService(session=object())
    service.runs.get_by_id_for_user = AsyncMock(return_value=SimpleNamespace(status="canceled"))

    with pytest.raises(RuntimeContractConflictError, match="runtime_contract_already_terminal"):
        asyncio.run(service.complete_responses_read(
            run_id="run-contract-1", user_id=7, response_id="response-race",
            answer=SimpleNamespace(status="completed"),
        ))

    service.runs.get_by_id_for_user.assert_awaited_once_with(run_id="run-contract-1", user_id=7)


@pytest.mark.parametrize("message,preference", [
    ("Ik wil rustig vermogen opbouwen. Hoe staat mijn portefeuille ervoor?",
     "Ik wil rustig vermogen opbouwen."),
    ("Ik ben voorzichtig met risico. Wat vind je van mijn BTC-plan?",
     "Ik ben voorzichtig met risico."),
])
def test_verified_mixed_chat_answer_keeps_a_separate_memory_invitation(message, preference):
    run = SimpleNamespace(
        id="mixed-turn", conversation_id="conversation-1", trace_id="trace-1",
        user_id=7, status="planned",
        message=message,
        client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.session = SimpleNamespace()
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
    with patch("backend.services.finn_memory_candidate_service.FinnMemoryCandidateService.offer",
               new=AsyncMock(return_value={"id": "offer-1", "version": 1,
                                          "text": preference})) as offer:
        asyncio.run(service.complete_responses_read(
            run_id=run.id, user_id=7, response_id="verified-mixed",
            answer=FinnResponsesVerifiedAnswer(
                "completed", "Je totale Paper-kas is €100.", None, (),
            ),
            locale="nl",
        ))
    assert offer.await_args.kwargs["candidate_text"] == preference
    response = service.runs.update_status.await_args.kwargs["response_json"]
    assert response["content"] == "Je totale Paper-kas is €100."
    assert response["proposal_id"] is None
    assert response["confirmation_required"] is False
    assert response["memory_offer"] == preference
    assert response["memory_offer_id"] == "offer-1"
    assert response["memory_offer_version"] == 1
    assert VerifiedResponse.parse_obj(response).memory_offer == response["memory_offer"]
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="unverified-mixed",
        answer=FinnResponsesVerifiedAnswer(
            "completed", "Een serverantwoord.", None, (),
        ),
        verifier_ran=False, locale="nl",
    ))
    assert "memory_offer" not in service.runs.update_status.await_args.kwargs["response_json"]


@pytest.mark.parametrize("source_matches,verified,expected_offer", [
    (True, True, True), (False, True, False), (True, False, False),
])
def test_model_nominated_memory_requires_same_owner_run_message_and_verified_read(
    source_matches, verified, expected_offer,
):
    message = "Ik voel me prettiger met een ruime kasbuffer. Wat vind je van mijn BTC-plan?"
    preference = "Ik voel me prettiger met een ruime kasbuffer."
    run = SimpleNamespace(
        id="nomination-turn", conversation_id="conversation-1", trace_id="trace-1",
        user_id=7, status="planned", message=message, client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.session = SimpleNamespace()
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
    source_hash = hashlib.sha256(message.encode("utf-8")).hexdigest()
    nomination = MemoryNomination(
        preference, source_hash if source_matches else "0" * 64,
        0, len(preference), "portfolio_style",
    )
    with patch("backend.services.finn_memory_candidate_service.FinnMemoryCandidateService.offer",
               new=AsyncMock(return_value={"id": "offer-1", "version": 1,
                                         "text": preference})) as offer:
        asyncio.run(service.complete_responses_read(
            run_id=run.id, user_id=7, response_id="verified-nomination",
            answer=FinnResponsesVerifiedAnswer("completed", "Je plan is opgeslagen.", None, ()),
            locale="nl", nominated_memory=nomination, verifier_ran=verified,
        ))
    response = service.runs.update_status.await_args.kwargs["response_json"]
    assert response["content"] == "Je plan is opgeslagen."
    assert bool(response.get("memory_offer")) is expected_offer
    assert offer.await_count == int(expected_offer)


def test_read_only_bot_turn_keeps_the_owner_verified_setup_for_next_score_question():
    run = SimpleNamespace(
        id="bot-turn", conversation_id="conversation-1", trace_id="trace-1",
        user_id=7, status="planned", message="Koopt de Paper-bot automatisch op vrijdag?",
        client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.runs = SimpleNamespace(
        get_by_id_for_user=AsyncMock(return_value=run), update_status=AsyncMock(),
    )
    service.runtime_contracts = SimpleNamespace(
        record_previous_response_reference=AsyncMock(),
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
    subject = {"owner_id": 7, "setup_id": 11, "name": "QA Vrijdag", "symbol": "BTC"}
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="response-bot",
        answer=FinnResponsesVerifiedAnswer(
            "completed", "De bot blijft handmatig in Paper.", None, (),
        ),
        previous_response={"run_id": "plan-turn", "verified_setup_subject": subject},
        locale="nl",
    ))
    service.runtime_contracts.record_verified_setup_subject.assert_awaited_once_with(
        run_id=run.id, user_id=7, subject=subject,
    )


def test_owner_account_projection_has_server_provenance_without_provider_answer_id():
    run = SimpleNamespace(
        id="account-turn", conversation_id="conversation-1", trace_id="trace-1",
        user_id=7, status="planned", message="Wat zijn mijn opgeslagen accountfeiten?",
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
        run_id=run.id, user_id=7, response_id="model-original",
        answer=FinnResponsesVerifiedAnswer("completed", "Exacte opgeslagen feiten.", None, ()),
        reasoning_source="owner_scoped_account_projection", locale="nl",
    ))
    response = service.runtime_contracts.materialize_terminal.call_args.kwargs["response"]
    assert response["reasoning_provenance"] == {
        "reasoning_source": "owner_scoped_account_projection",
        "answer_boundary": "owner_scoped_account_bundle",
    }


def test_rejected_source_moment_exposes_only_safe_rule_code():
    run = SimpleNamespace(
        id="moment-turn", conversation_id=None, trace_id="trace-1",
        user_id=7, status="planned", message="Vergelijk mijn plannen.",
        client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.runs = SimpleNamespace(
        get_by_id_for_user=AsyncMock(return_value=run), update_status=AsyncMock(),
    )
    service.runtime_contracts = SimpleNamespace(
        get_for_run=AsyncMock(return_value=SimpleNamespace(state_json={})),
        record_verified_setup_subject=AsyncMock(),
        materialize_terminal=AsyncMock(return_value=SimpleNamespace(terminal_projection_json={})),
    )
    service.traces = SimpleNamespace(append_event=AsyncMock())
    service._trace_payload = lambda *_args, **_kwargs: {}
    service._commit_session_if_possible = AsyncMock()
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="response-moment",
        answer=FinnResponsesVerifiedAnswer(
            "unavailable", "Ik kan de bronmomenten niet verifiëren.",
            "source_moment_conflicts_with_source", (),
            rejection_details={"source_moment_rule": "current_quote_source_prose_mismatch",
                               "source_moment_facts": [{"source": "private"}]},
        ),
    ))
    response = service.runtime_contracts.materialize_terminal.call_args.kwargs["response"]
    assert response["reasoning_provenance"]["source_moment_rule"] == "current_quote_source_prose_mismatch"
    assert "private" not in json.dumps(response)


def test_completed_plan_read_persists_verified_strategy_amount_source():
    run = SimpleNamespace(
        id="amount-turn", conversation_id=None, trace_id="trace-1",
        user_id=7, status="planned",
        message="Is een koop van €10 volgens mijn ETH/EUR-conceptsetup geldig?",
        client_context_json={},
    )
    service = FinnV2RunService.__new__(FinnV2RunService)
    service.runs = SimpleNamespace(
        get_by_id_for_user=AsyncMock(return_value=run), update_status=AsyncMock(),
    )
    service.runtime_contracts = SimpleNamespace(
        get_for_run=AsyncMock(return_value=SimpleNamespace(state_json={})),
        record_verified_setup_subject=AsyncMock(),
        materialize_terminal=AsyncMock(return_value=SimpleNamespace(terminal_projection_json={})),
    )
    service.traces = SimpleNamespace(append_event=AsyncMock())
    service._trace_payload = lambda *_args, **_kwargs: {}
    service._commit_session_if_possible = AsyncMock()
    evidence = (
        {"scope": "read_active_setup", "status": "completed", "data": {
            "setup_id": 41, "symbol": "ETH", "quote_currency": "EUR",
        }},
        {"scope": "read_linked_strategy", "status": "completed", "data": {
            "setup_id": 41, "strategy_id": 51, "base_amount": 10, "currency": "EUR",
        }},
    )
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="response-amount", locale="nl",
        answer=FinnResponsesVerifiedAnswer(
            "completed", "De score is te laag voor een koop van €10.", None, evidence,
        ),
    ))
    response = service.runtime_contracts.materialize_terminal.call_args.kwargs["response"]
    assert response["content"].endswith(
        "De gekoppelde opgeslagen strategie heeft €10 als basisbedrag."
    )


def test_completed_owner_review_read_persists_only_verified_dossier_references():
    run = SimpleNamespace(
        id="review-turn", conversation_id="conversation-1", trace_id="trace-1",
        user_id=7, status="planned", message="Wat weet je over mijn laatst afgesloten Paper-trade?",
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
    verified_review = {
        "scope": "read_review_history", "status": "completed",
        "source": "bot_decisions_and_finn_trade_reviews",
        "data": {"closed_trade_review_ids": [123], "closed_trades": [
            {"review_id": 123, "confirmed_lesson": {"lesson_text": "private lesson"}},
        ]},
    }
    asyncio.run(service.complete_responses_read(
        run_id=run.id, user_id=7, response_id="response-review",
        answer=FinnResponsesVerifiedAnswer(
            "completed", "Je bevestigde een les bij je laatste Paper-trade.", None,
            (verified_review,),
        ),
    ))
    response = service.runtime_contracts.materialize_terminal.call_args.kwargs["response"]
    assert response["evidence"] == [{
        "entity_type": "review_history", "entity_id": "123",
        "source": "bot_decisions_and_finn_trade_reviews", "owned_by_user": True,
    }]
    assert "private lesson" not in json.dumps(response)
    assert service.runs.update_status.call_args.kwargs["response_json"]["evidence"] == response["evidence"]
    assert _verified_closed_review_evidence(({**verified_review, "status": "unavailable"},)) == []
    assert _verified_closed_review_evidence(({
        **verified_review,
        "data": {"closed_trade_review_ids": [123], "closed_trades": [{"review_id": 999}]},
    },)) == []


def _selected_strategy_state():
    state = new_runtime_contract_state(run=_run(), contract_id="finn-v2-contract-run-contract-1")
    state = record_initial_intent(state, operation_id="update_strategy", requested_mode="CREATE_PROPOSAL")
    state = record_final_operation(state, operation_id="update_strategy", mode="CREATE_PROPOSAL", reason=None)
    return record_selection(
        state,
        canonical_target="AAPL",
        target_source="explicit_message",
        original_target_text="Apple Swing",
        target_type="strategy",
        conversation_reference=None,
        conversation_reference_kind=None,
        supplied_inputs={"strategy_id": 52, "changed_fields": {"base_amount": 250}},
        canonical_entity_target={
            "entity_type": "strategy",
            "entity_id": 52,
            "display_name": "Apple Swing",
            "owner_id": 7,
            "relation": {"setup_id": 41, "symbol": "AAPL", "timeframe": "1D"},
            "source": "explicit_name",
            "resolution_status": "resolved",
        },
    )


def test_resolved_action_envelope_is_the_typed_multi_asset_action_identity():
    state = _selected_strategy_state()
    envelope = state["resolved_action_envelope"]

    assert envelope["operation_id"] == "update_strategy"
    assert envelope["action_polarity"] == "update"
    assert envelope["asset"] == "AAPL"
    assert envelope["canonical_target"]["display_name"] == "Apple Swing"
    assert envelope["lineage"] == {
        "setup": {
            "entity_id": 41,
            "display_name": None,
            "owner_id": 7,
            "asset_symbol": "AAPL",
            "timeframe": "1D",
        },
        "strategy": {
            "entity_id": 52,
            "display_name": "Apple Swing",
            "owner_id": 7,
            "asset_symbol": "AAPL",
            "timeframe": "1D",
        },
    }
    assert envelope["changed_fields"] == {"base_amount": 250}
    assert len(envelope["envelope_hash"]) == 64


def test_complete_guided_revision_updates_envelope_without_losing_known_inputs():
    state = _selected_strategy_state()
    updated = record_guided_draft(
        state,
        guided_state={
            "collected_inputs": {
                "strategy_id": 52,
                "changed_fields": {"base_amount": 250},
            },
            "missing_required_inputs": [],
            "next_missing_input": None,
            "status": "complete",
            "state_revision": 4,
        },
    )

    assert updated["action_draft"]["draft_status"] == "complete"
    assert updated["resolved_action_envelope"]["known_inputs"]["strategy_id"] == 52
    assert updated["resolved_action_envelope"]["canonical_target"]["display_name"] == "Apple Swing"


def test_sealed_envelope_contains_the_exact_hydrated_proposal_revision():
    state = _selected_strategy_state()
    sealed = seal_resolved_action_envelope(
        state,
        proposal_target={"target_type": "strategy", "target_id": "52", "asset": "AAPL"},
        proposal_change={
            "strategy_id": 52,
            "changed_fields": {"base_amount": 250},
            "before": {"base_amount": 100},
        },
    )["resolved_action_envelope"]

    assert sealed["proposal_status"] == "sealed"
    assert sealed["proposal_target"]["asset"] == "AAPL"
    assert sealed["proposal_change"]["before"] == {"base_amount": 100}
    assert sealed["changed_fields"] == {"base_amount": 250}


def test_sealed_envelope_hydrates_human_parent_lineage_from_proposal():
    state = _selected_strategy_state()
    sealed = seal_resolved_action_envelope(
        state,
        proposal_target={"target_type": "setup", "target_id": "41", "asset": "AAPL"},
        proposal_change={
            "strategy_fields": {
                "name": "Apple Fixed",
                "setup_id": 41,
                "setup_name": "Apple Daily",
                "symbol": "AAPL",
                "timeframe": "1D",
            }
        },
    )["resolved_action_envelope"]

    assert sealed["lineage"]["setup"] == {
        "entity_id": 41,
        "display_name": "Apple Daily",
        "owner_id": 7,
        "asset_symbol": "AAPL",
        "timeframe": "1D",
    }
    assert sealed["lineage"]["strategy"] == {
        "entity_id": 52,
        "display_name": "Apple Fixed",
        "owner_id": 7,
        "asset_symbol": "AAPL",
        "timeframe": "1D",
    }


def test_action_result_finalizes_created_entity_lineage_identity():
    state = seal_resolved_action_envelope(
        _selected_strategy_state(),
        proposal_target={"target_type": "setup", "target_id": "41", "asset": "AAPL"},
        proposal_change={
            "strategy_fields": {
                "name": "Apple Fixed",
                "setup_id": 41,
                "setup_name": "Apple Daily",
                "symbol": "AAPL",
                "timeframe": "1D",
            }
        },
    )

    completed = record_action_result(
        state,
        action_result={
            "entity_type": "strategy",
            "entity_id": 88,
            "canonical_name": "Apple Fixed",
            "owner_user_id": 7,
            "parent_entity_type": "setup",
            "parent_entity_id": 41,
            "canonical_entity": {"id": 88, "name": "Apple Fixed", "symbol": "AAPL", "timeframe": "1D"},
        },
    )["resolved_action_envelope"]

    assert completed["lineage"]["strategy"] == {
        "entity_id": 88,
        "display_name": "Apple Fixed",
        "owner_id": 7,
        "asset_symbol": "AAPL",
        "timeframe": "1D",
    }
    assert completed["lineage"]["setup"]["entity_id"] == 41


def test_successful_action_result_becomes_revisioned_active_conversation_target():
    state = seal_resolved_action_envelope(
        _selected_strategy_state(),
        proposal_target={"target_type": "strategy", "target_id": "52", "asset": "AAPL"},
        proposal_change={"strategy_id": 52, "changed_fields": {"base_amount": 150}},
    )
    state["contract_revision"] = 7

    completed = record_action_result(
        state,
        action_result={
            "operation_id": "update_strategy",
            "entity_type": "strategy",
            "entity_id": 52,
            "canonical_name": "Apple Fixed",
            "owner_user_id": 7,
            "result_status": "succeeded",
            "canonical_entity": {
                "id": 52, "name": "Apple Fixed", "symbol": "AAPL",
                "timeframe": "1D", "setup_id": 41,
            },
        },
    )

    assert completed["action_result"]["revision"] == 8
    assert completed["canonical_entity_target"] == {
        "entity_type": "strategy",
        "entity_id": 52,
        "display_name": "Apple Fixed",
        "owner_id": 7,
        "asset_symbol": "AAPL",
        "relation": {"setup_id": 41, "timeframe": "1D"},
        "source": "verified_action_result",
        "resolution_status": "resolved",
        "revision": 8,
    }
    assert completed["lineage_state"]["active_conversation_target"] == completed["canonical_entity_target"]


def test_successful_delete_terminalizes_matching_active_conversation_target():
    state = _selected_strategy_state()
    state["canonical_entity_target"] = {
        "entity_type": "strategy", "entity_id": 52, "display_name": "Apple Fixed",
    }

    completed = record_action_result(
        state,
        action_result={
            "operation_id": "delete_strategy", "entity_type": "strategy",
            "entity_id": 52, "owner_user_id": 7, "result_status": "succeeded",
        },
    )

    assert completed["canonical_entity_target"] == {}
    assert completed["lineage_state"]["active_conversation_target"] == {}


def test_action_result_normalizes_database_types_before_jsonb_persistence():
    state = _selected_strategy_state()

    completed = record_action_result(
        state,
        action_result={
            "operation_id": "update_strategy",
            "entity_type": "strategy",
            "entity_id": 52,
            "canonical_name": "Apple Fixed",
            "owner_user_id": 7,
            "result_status": "succeeded",
            "canonical_entity": {
                "id": 52,
                "name": "Apple Fixed",
                "base_amount": Decimal("150.00"),
                "updated_at": datetime(2026, 9, 19, 20, 46, tzinfo=timezone.utc),
            },
        },
    )

    assert completed["action_result"]["canonical_entity"]["base_amount"] == "150.00"
    assert completed["action_result"]["canonical_entity"]["updated_at"] == "2026-09-19 20:46:00+00:00"
    json.dumps(completed)


def test_resolved_action_envelope_normalizes_nested_decimal_values_for_jsonb():
    state = new_runtime_contract_state(run=_run(), contract_id="contract-decimal")
    state = record_initial_intent(state, operation_id="update_strategy", requested_mode="CREATE_PROPOSAL")
    state = record_final_operation(state, operation_id="update_strategy", mode="CREATE_PROPOSAL", reason=None)
    state = record_selection(
        state,
        canonical_target="BTC",
        target_source="explicit_message",
        original_target_text="Strategy",
        target_type="strategy",
        conversation_reference=None,
        conversation_reference_kind=None,
        supplied_inputs={"strategy_id": 52, "changed_fields": {"base_amount": Decimal("120.00")}},
    )

    sealed = seal_resolved_action_envelope(
        state,
        proposal_target={"strategy_id": 52},
        proposal_change={"changed_fields": {"base_amount": Decimal("120.00")}},
    )["resolved_action_envelope"]

    assert sealed["known_inputs"]["changed_fields"]["base_amount"] == "120.00"
    assert sealed["proposal_change"]["changed_fields"]["base_amount"] == "120.00"
    json.dumps(sealed)


def test_runtime_contract_identity_is_present_before_selector_and_intent_is_write_once():
    state = new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1")

    assert state["identity"] == {
        "run_id": "run-contract-1",
        "conversation_id": "conversation-contract-1",
        "trace_id": "trace-contract-1",
        "user_id": 7,
    }
    assert state["terminal_status"] == "pending"
    assert state["contract_version"] == RUNTIME_CONTRACT_VERSION

    selected = record_initial_intent(state, operation_id="evaluate_plan", requested_mode="EVALUATE")
    replay = record_initial_intent(selected, operation_id="evaluate_plan", requested_mode="EVALUATE")
    assert replay["initial_operation_id"] == "evaluate_plan"
    with pytest.raises(RuntimeContractImmutableFieldError):
        record_initial_intent(selected, operation_id="read_plan", requested_mode="READ")


def test_run_creation_exposes_only_safe_contract_identity_before_worker_execution():
    source = (ROOT / "api" / "finn_v2_api.py").read_text(encoding="utf-8")
    create_source = source.split("async def create_finn_v2_run(", 1)[1].split("@router.get", 1)[0]

    assert "db: AsyncSession = Depends(get_db)" in create_source
    assert "FinnV2RuntimeContractRepository(db).get_for_run(run_id=run_id)" in create_source
    assert '"contract_id": runtime_contract.contract_id' in create_source
    assert '"revision": runtime_contract.revision' in create_source
    assert "runtime_contract_missing_after_run_creation" in create_source


def test_runtime_repository_rejects_identity_mutation_and_replayed_initial_intent_is_not_a_transition():
    source = (ROOT / "infrastructure" / "repositories" / "finn_v2_runtime_contract_repository.py").read_text(encoding="utf-8")
    assert "must not create another state transition or revision" in source
    assert "runtime_contract_identity_is_immutable" in source
    assert "if current_state.get(\"initial_operation_id\") is not None:" in source


def test_follow_up_parent_contract_lookup_excludes_the_current_run():
    """A newly created child contract must never hide its conversation parent."""
    repository = (ROOT / "infrastructure" / "repositories" / "finn_v2_runtime_contract_repository.py").read_text(encoding="utf-8")
    orchestrator = (ROOT / "services" / "finn_v2_orchestrator_service.py").read_text(encoding="utf-8")

    assert "exclude_run_id" in repository
    assert "exclude_run_id=run_id" in orchestrator


def test_continuation_context_uses_the_persisted_parent_contract_state():
    """A short follow-up must receive released lineage and its active flow."""
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    expected_lineage = {
        "last_verified_context": {
            "operation_id": "evaluate_plan",
            "resolved_entities": {"asset": "ETH"},
            "response": "De planbeoordeling is vrijgegeven.",
            "evidence_refs": ["evidence-plan-1"],
        }
    }
    expected_flow = {
        "flow_id": "flow-setup-1",
        "operation_id": "create_setup",
        "target_asset": "ETH",
        "missing_required_inputs": ["timeframe"],
    }

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {"legacy_projection": True, "last_verified_context": {"asset": "STALE"}}

    class _Contracts:
        async def get_latest_for_conversation(self, **kwargs):
            assert kwargs["exclude_run_id"] == "child-run"
            return SimpleNamespace(
                run_id="parent-run",
                state_json={"lineage_state": expected_lineage, "guided_state": expected_flow},
            )

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(
        service._load_continuation_context(
            conversation_id="conversation-1",
            user_id=7,
            run_id="child-run",
        )
    )

    assert context["legacy_projection"] is True
    assert context["last_verified_context"] == expected_lineage["last_verified_context"]
    assert context["active_guided_operation"] == expected_flow


def test_read_only_turn_recovers_the_open_dca_draft_from_its_owner_contract(monkeypatch):
    from backend.services import finn_v2_orchestrator_service as module

    guided = {
        "operation_id": "create_setup", "open_proposal_id": "owned-draft",
        "collected_inputs": {"name": "Apple Smart", "symbol": "AAPL", "base_amount": 60},
    }

    class Conversations:
        async def get_context(self, **_kwargs):
            return {}

    class Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return SimpleNamespace(run_id="read-only-turn", state_json={"guided_state": {}})

    class Proposals:
        async def get_latest_open_for_conversation(self, **kwargs):
            assert kwargs == {"conversation_id": "conversation-1", "user_id": 7}
            return (
                SimpleNamespace(id="owned-draft", operation_type="create_setup"),
                SimpleNamespace(state_json={"guided_state": guided}),
            )

    monkeypatch.setattr(module, "FinnV2ProposalRepository", lambda _session: Proposals())
    service = object.__new__(module.FinnV2OrchestratorService)
    service.session = SimpleNamespace(execute=lambda: None)
    service.conversations = Conversations()
    service.runtime_contracts = Contracts()
    context = asyncio.run(service._load_continuation_context(
        conversation_id="conversation-1", user_id=7, run_id="current-run",
    ))
    assert context["proposal_revision"]["guided_state"]["collected_inputs"]["symbol"] == "AAPL"


def test_failed_turn_preserves_last_collecting_dca_draft_for_retry():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    draft = {
        "operation_id": "create_setup", "status": "collecting",
        "collected_inputs": {"name": "BTC Smart DCA", "base_amount": 100},
        "missing_required_inputs": ["low_score_percent"],
        "next_missing_input": "low_score_percent",
    }

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {"active_guided_operation": draft}

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return SimpleNamespace(state_json={"terminal_status": "failed", "guided_state": {}})

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()
    context = asyncio.run(service._load_continuation_context(
        conversation_id="smart-dca-retry", user_id=7, run_id="retry-run",
    ))
    assert context["active_guided_operation"] == draft


def test_currency_clarification_preserves_owner_bound_strategy_price_slots():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    draft = {
        "operation_id": "create_strategy", "status": "collecting",
        "collected_inputs": {"setup_id": 42, "name": "BTC Trend Plan", "base_amount": 100},
        "missing_required_inputs": ["entry", "stop_loss", "targets"],
        "next_missing_input": "entry", "awaiting_price_currency_reentry": True,
    }

    class Conversations:
        async def get_context(self, **_kwargs):
            return {"active_guided_operation": draft}

    class Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return SimpleNamespace(run_id="parent-run", state_json={
                "terminal_status": "clarification_required", "guided_state": {},
                "responses_clarification": {
                    "conversation_id": "conversation-1", "run_id": "parent-run",
                    "reason": "strategy_price_currency_conflict",
                },
            })

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = Conversations()
    service.runtime_contracts = Contracts()
    context = asyncio.run(service._load_continuation_context(
        conversation_id="conversation-1", user_id=7, run_id="child-run",
    ))
    assert context["active_guided_operation"] == draft


def test_successful_action_result_closes_stale_guided_indicator_state():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {
                "active_guided_operation": {
                    "operation_id": "update_indicator_configuration",
                    "missing_required_inputs": ["changed_fields"],
                    "status": "collecting",
                }
            }

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return SimpleNamespace(
                run_id="parent-run",
                state_json={
                    "guided_state": {
                        "operation_id": "create_indicator_configuration",
                        "status": "proposed",
                    },
                    "action_result": {
                        "entity_type": "indicator_configuration",
                        "entity_id": "macro:BTC:dxy",
                        "owner_user_id": 7,
                        "result_status": "succeeded",
                    },
                },
            )

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(
        service._load_continuation_context(
            conversation_id="conversation-indicators",
            user_id=7,
            run_id="child-run",
        )
    )

    assert context["previous_action_result"]["entity_id"] == "macro:BTC:dxy"
    assert "active_guided_operation" not in context
    assert "operation_state" not in context


def test_conversation_hydrates_its_latest_owner_action_result_not_global_history():
    """A follow-up may use only its own conversation's persisted action result."""
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    action_result = {
        "entity_type": "setup",
        "entity_id": 41,
        "canonical_name": "ETH swing",
        "owner_user_id": 7,
        "result_status": "succeeded",
    }

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {"legacy_projection": True}

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return None

        async def get_latest_action_result_for_conversation(self, **kwargs):
            assert kwargs == {
                "conversation_id": "new-conversation",
                "user_id": 7,
                "exclude_run_id": "child-run",
            }
            return SimpleNamespace(state_json={"action_result": action_result})

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(
        service._load_continuation_context(
            conversation_id="new-conversation",
            user_id=7,
            run_id="child-run",
        )
    )

    assert context["previous_action_result"] == action_result
    assert context["previous_action_result_source"] == "conversation_action_result"


def test_post_execution_conversation_projection_bridges_the_next_turn():
    """The immediate turn after confirmation must not see stale draft state."""
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    action_result = {
        "operation_id": "update_setup",
        "entity_type": "setup",
        "entity_id": "41",
        "canonical_name": "Apple Swing",
        "owner_user_id": 7,
        "result_status": "succeeded",
        "conversation_id": "conversation-after-confirmation",
    }
    active_target = {
        "entity_type": "setup",
        "entity_id": "41",
        "display_name": "Apple Swing",
        "owner_id": 7,
        "source": "verified_action_result",
    }

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {
                "active_guided_operation": {"operation_id": "update_setup", "status": "proposed"},
                "verified_action_result": action_result,
                "active_conversation_target": active_target,
            }

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            # The post-confirmation worker projection can lag a direct user
            # follow-up. The verified conversation mirror closes that gap.
            return SimpleNamespace(state_json={"guided_state": {}})

        async def get_latest_action_result_for_conversation(self, **_kwargs):
            return None

        async def get_recent_action_results_for_conversation(self, **_kwargs):
            return {}

        async def get_recent_action_results_for_user(self, **_kwargs):
            return {}

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(service._load_continuation_context(
        conversation_id="conversation-after-confirmation", user_id=7, run_id="next-run"
    ))

    assert context["previous_action_result"] == action_result
    assert context["previous_action_result_source"] == "verified_conversation_projection"
    assert context["canonical_entity_target"] == active_target
    assert context["recent_action_results"]["setup"] == action_result


def test_deleted_action_result_is_audited_but_not_reused_as_live_entity_lineage():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    deleted_result = {
        "operation_id": "delete_indicator_configuration",
        "entity_type": "indicator_configuration",
        "entity_id": "technical:BTC:rsi",
        "canonical_name": "RSI",
        "owner_user_id": 7,
        "result_status": "succeeded",
    }

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {}

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return SimpleNamespace(state_json={"action_result": deleted_result})

        async def get_latest_action_result_for_conversation(self, **_kwargs):
            return SimpleNamespace(state_json={"action_result": deleted_result})

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(service._load_continuation_context(
        conversation_id="conversation-indicator-delete",
        user_id=7,
        run_id="next-delete-run",
    ))

    assert "previous_action_result" not in context


def test_new_conversation_does_not_implicitly_load_an_unrelated_owner_action_result():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {}

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return None

        async def get_latest_action_result_for_conversation(self, **_kwargs):
            return None

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(
        service._load_continuation_context(
            conversation_id="new-conversation", user_id=7, run_id="child-run"
        )
    )

    assert "previous_action_result" not in context


def test_first_turn_hint_cannot_suppress_persisted_continuation_lookup():
    from backend.services.finn_v2_orchestrator_service import FinnV2OrchestratorService

    class _Conversations:
        async def get_context(self, **_kwargs):
            return {}

    class _Contracts:
        async def get_latest_for_conversation(self, **_kwargs):
            return None

        async def get_latest_action_result_for_conversation(self, **_kwargs):
            return None

    service = object.__new__(FinnV2OrchestratorService)
    service.conversations = _Conversations()
    service.runtime_contracts = _Contracts()

    context = asyncio.run(
        service._load_continuation_context(
            conversation_id="new-conversation",
            user_id=7,
            run_id="first-run",
            has_prior_run=False,
        )
    )

    assert context == {}


def test_persisted_parent_contract_content_reaches_the_structured_selector_input():
    """The selector receives released lineage content, not merely a parent id."""
    from backend.services.finn_v2_operation_classification_service import FinnV2OperationClassificationService
    from backend.services.finn_v2_structured_operation_selector_service import FinnV2StructuredOperationSelection

    captured = {}

    class _Selector:
        def select(self, **kwargs):
            captured.update(kwargs)
            return FinnV2StructuredOperationSelection(
                operation_id="explain_previous_evidence",
                confidence=0.9,
                entities={},
                target_asset=None,
                conversation_reference="previous_verified_response",
                missing_inputs=(),
                ambiguity_reason=None,
                semantic_frame={"goal": "explain", "object": "evidence", "reference_kind": "previous_verified_response"},
            ), None

    context = {
        "last_verified_context": {
            "verified_response_id": "verified-parent-1",
            "operation_id": "evaluate_plan",
            "resolved_entities": {"asset": "ETH"},
            "response": "De vrijgegeven planbeoordeling.",
            "evidence_refs": ["evidence-parent-1"],
        },
        "active_guided_operation": {
            "operation_id": "create_setup",
            "missing_required_inputs": ["name"],
        },
    }

    result = FinnV2OperationClassificationService(structured_selector=_Selector()).classify(
        message="Kun je de onderbouwing van die beoordeling toelichten?",
        conversation_context=context,
    )

    assert result.operation_id == "explain_previous_evidence"
    assert captured["verified_context"]["last_verified_context"] == context["last_verified_context"]
    assert captured["verified_context"]["active_guided_operation"] == context["active_guided_operation"]


def test_terminal_projection_uses_the_same_immutable_contract_identity():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="evaluate_plan",
        requested_mode="EVALUATE",
    )
    state = record_selection(
        state,
        canonical_target="BTC",
        target_source="explicit_current_turn",
        original_target_text="Bitcoin",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
        canonical_entity_target={
            "entity_type": "strategy",
            "entity_id": 44,
            "display_name": "BTC Breakout",
            "owner_id": 7,
            "relational_context": {"setup_id": 12},
            "resolution_source": "explicit_name",
        },
    )
    projection = terminal_projection(
        state,
        status="failed",
        mode="UNAVAILABLE",
        response={"mode": "UNAVAILABLE", "content": "Veilige foutrespons."},
        error_code="orchestrator_failed",
    )

    assert projection["contract_id"] == "contract-run-contract-1"
    assert projection["run_id"] == "run-contract-1"
    assert projection["initial_operation_id"] == "evaluate_plan"
    assert projection["canonical_entity_target"] == {
        "entity_type": "strategy",
        "entity_id": 44,
        "display_name": "BTC Breakout",
        "owner_id": 7,
        "relational_context": {"setup_id": 12},
        "resolution_source": "explicit_name",
    }
    assert projection["terminal_status"] == "failed"
    assert projection["terminal_response_type"] == "failure"


def test_terminal_projection_keeps_safe_proposal_confirmation_and_execution_provenance():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="create_strategy",
        requested_mode="CREATE_PROPOSAL",
    )
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="create_strategy",
        payload_hash="payload-hash",
        event="draft_created",
    )
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="create_strategy",
        payload_hash="payload-hash",
        event="confirmation_issued",
    )
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="create_strategy",
        payload_hash="payload-hash",
        event="confirmed",
    )
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="create_strategy",
        payload_hash="payload-hash",
        event="execution_succeeded",
        execution_id="execution-1",
    )

    projection = terminal_projection(
        state,
        status="completed",
        mode="CREATE_PROPOSAL",
        response={"proposal_id": "proposal-1"},
    )

    assert projection["proposal_lifecycle"] == {
        "proposal_id": "proposal-1",
        "operation_id": "create_strategy",
        "payload_hash": "payload-hash",
        "status": "succeeded",
        "execution_id": "execution-1",
    }
    with pytest.raises(RuntimeContractImmutableFieldError, match="proposal_status_is_terminal"):
        record_proposal_lifecycle(
            state,
            proposal_id="proposal-1",
            operation_id="create_strategy",
            payload_hash="payload-hash",
            event="execution_failed",
            execution_id="execution-1",
        )


def test_cancelled_proposal_replaces_stale_terminal_proposal_copy():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="update_bot",
        requested_mode="CREATE_PROPOSAL",
    )
    state["terminal_response"] = {
        "content": "Ik heb een voorstel klaarstaan.",
        "proposal_id": "proposal-1",
        "confirmation_required": True,
        "suggested_actions": [{"type": "confirm"}],
    }
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="update_bot",
        payload_hash="payload-hash",
        event="draft_created",
    )
    state = record_proposal_lifecycle(
        state,
        proposal_id="proposal-1",
        operation_id="update_bot",
        payload_hash="payload-hash",
        event="cancelled",
    )

    assert state["proposal_lifecycle"]["status"] == "cancelled"
    assert state["terminal_response"] == {
        "content": "Voorstel geannuleerd. Er is niets gewijzigd.",
        "direct_answer": "Voorstel geannuleerd. Er is niets gewijzigd.",
        "proposal_id": None,
        "confirmation_required": False,
        "suggested_actions": [],
    }


def test_explicit_canonical_target_cannot_be_replaced_after_selection():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="evaluate_plan",
        requested_mode="EVALUATE",
    )
    selected = record_selection(
        state,
        canonical_target="ETH",
        target_source="explicit_current_turn",
        original_target_text="Ethereum",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
    )

    assert selected["canonical_target"] == "ETH"
    assert record_selection(
        selected,
        canonical_target="ETH",
        target_source="explicit_current_turn",
        original_target_text="Ethereum",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
    )["canonical_target"] == "ETH"
    with pytest.raises(RuntimeContractImmutableFieldError):
        record_selection(
            selected,
            canonical_target="AAPL",
            target_source="workspace_context",
            original_target_text="Apple",
            target_type="asset",
            conversation_reference=None,
            conversation_reference_kind=None,
        )


def test_runtime_contract_derives_guided_inputs_from_the_canonical_action_contract():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="create_setup",
        requested_mode="CREATE_PROPOSAL",
    )

    selected = record_selection(
        state,
        canonical_target="ETH",
        target_source="explicit_current_turn",
        original_target_text="Ethereum",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
        # Extra fields must not become a parallel action schema in state.
        supplied_inputs={"symbol": "ETH", "timeframe": "4h", "unknown": "discard"},
    )

    assert selected["action_contract"] == {
        "operation_id": "create_setup",
        "version": FinnV2OperationRegistry.VERSION,
    }
    assert selected["supplied_inputs"] == {"symbol": "ETH", "timeframe": "4h"}
    assert selected["missing_inputs"] == ["setup_type", "name", "quote_currency"]


def test_runtime_contract_uses_create_strategy_contract_for_optional_and_missing_inputs():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="create_strategy",
        requested_mode="CREATE_PROPOSAL",
    )

    selected = record_selection(
        state,
        canonical_target="ETH",
        target_source="explicit_current_turn",
        original_target_text="Ethereum",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
        supplied_inputs={"setup_id": 41, "name": "ETH swing", "untrusted": "discard"},
    )

    assert selected["action_contract"] == {
        "operation_id": "create_strategy",
        "version": FinnV2OperationRegistry.VERSION,
    }
    assert selected["supplied_inputs"] == {"setup_id": 41, "name": "ETH swing"}
    assert selected["missing_inputs"] == [
        "execution_mode", "base_amount", "entry", "stop_loss", "targets", "risk_profile", "price_currency"
    ]


def test_runtime_contract_hydrates_only_registry_declared_current_run_reference_inputs():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="create_strategy",
        requested_mode="CREATE_PROPOSAL",
    )
    selected = record_selection(
        state,
        canonical_target="ETH",
        target_source="explicit_current_turn",
        original_target_text="Ethereum",
        target_type="asset",
        conversation_reference=None,
        conversation_reference_kind=None,
        supplied_inputs={"execution_mode": "fixed", "base_amount": 100},
    )

    hydrated = record_contextual_inputs(
        selected,
        supplied_inputs={"setup_id": 41, "bot_id": 99},
    )

    assert hydrated["supplied_inputs"] == {
        "setup_id": 41,
        "execution_mode": "fixed",
        "base_amount": 100,
    }
    assert hydrated["missing_inputs"] == ["name", "entry", "stop_loss", "targets", "risk_profile", "price_currency"]
    assert hydrated["transition_log"][-1] == {
        "type": "contextual_input_hydration",
        "operation_id": "create_strategy",
        "fields": ["setup_id"],
        "source": "current_run_user_scoped_evidence",
    }


def test_runtime_contract_never_replaces_an_explicit_reference_with_context_evidence():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="delete_setup",
        requested_mode="CREATE_PROPOSAL",
    )
    selected = record_selection(
        state,
        canonical_target=None,
        target_source=None,
        original_target_text=None,
        target_type=None,
        conversation_reference=None,
        conversation_reference_kind=None,
        supplied_inputs={"setup_id": 77},
    )

    assert record_contextual_inputs(selected, supplied_inputs={"setup_id": 41}) == selected


def test_final_operation_transition_is_registry_validated_and_drives_execution_inputs():
    state = record_initial_intent(
        new_runtime_contract_state(run=_run(), contract_id="contract-run-contract-1"),
        operation_id="evaluate_plan",
        requested_mode="EVALUATE",
    )

    transitioned = record_final_operation(
        state,
        operation_id="clarify_request",
        mode="CLARIFICATION",
        reason="classification_validation",
    )
    selected = record_selection(
        transitioned,
        canonical_target=None,
        target_source=None,
        original_target_text=None,
        target_type=None,
        conversation_reference=None,
        conversation_reference_kind=None,
    )

    assert selected["initial_operation_id"] == "evaluate_plan"
    assert selected["final_operation_id"] == "clarify_request"
    assert selected["operation_change_reason"] == "classification_validation"
    assert selected["action_contract"] == {
        "operation_id": "clarify_request",
        "version": FinnV2OperationRegistry.VERSION,
    }
    assert selected["missing_inputs"] == ["requested_change"]
    with pytest.raises(RuntimeContractImmutableFieldError):
        record_final_operation(
            selected,
            operation_id="unavailable",
            mode="UNAVAILABLE",
            reason="registry_contract_unavailable",
        )


def test_complete_run_never_creates_or_reconstructs_a_runtime_contract():
    source = (ROOT / "services" / "finn_v2_run_service.py").read_text(encoding="utf-8")
    complete_run_source = source.split("    async def complete_run(", 1)[1].split("    def _terminal_placeholder_response", 1)[0]

    assert "materialize_terminal" in complete_run_source
    assert "create_for_run" not in complete_run_source
    assert "_runtime_contract_projection" in complete_run_source


def test_new_contract_terminal_envelope_reads_persisted_projection_without_artifact_reconstruction():
    now = datetime.now(timezone.utc)
    projection = {
        "projection_version": RUNTIME_CONTRACT_VERSION,
        "contract_id": "contract-run-1",
        "run_id": "run-1",
        "conversation_id": "conversation-1",
        "initial_operation_id": "evaluate_plan",
        "final_operation_id": "evaluate_plan",
        "requested_mode": "EVALUATE",
        "final_mode": "EVALUATE",
        "terminal_status": "completed",
        "response": {
            "mode": "EVALUATE",
            "content": "Een geverifieerd antwoord.",
            "response_source": "v2_runtime",
            "verifier_status": "passed",
        },
    }
    run = SimpleNamespace(
        id="run-1", user_id=7, conversation_id="conversation-1", status="completed", interaction_mode="EVALUATE",
        visibility="visible", response_json={}, policy_json=None, created_at=now, updated_at=now, completed_at=now,
        error_code=None, error_message=None, retryable=False,
    )
    service = FinnV2RunService(session=object())
    service.runtime_contracts = SimpleNamespace(
        get_for_run=lambda **_kwargs: asyncio.sleep(0, result=SimpleNamespace(terminal_projection_json=projection))
    )
    service.delivery.get_delivery_artifacts = lambda **_kwargs: (_ for _ in ()).throw(AssertionError("new contract must not reconstruct artifacts"))

    envelope = asyncio.run(service.envelope_from_run(run))

    assert envelope.runtime_trace == projection
    assert envelope.response.content == "Een geverifieerd antwoord."


def test_new_contract_without_persisted_terminal_projection_never_falls_back_to_legacy_compact():
    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id="run-missing-projection", user_id=7, conversation_id="conversation-1", status="failed", interaction_mode=None,
        visibility="visible", response_json={}, policy_json=None, created_at=now, updated_at=now, completed_at=now,
        error_code="failure", error_message="failure", retryable=False,
    )
    service = FinnV2RunService(session=object())
    service.runtime_contracts = SimpleNamespace(
        get_for_run=lambda **_kwargs: asyncio.sleep(
            0, result=SimpleNamespace(contract_id="contract-missing", contract_version=RUNTIME_CONTRACT_VERSION, terminal_projection_json=None)
        )
    )
    service.delivery.get_delivery_artifacts = lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not read legacy artifacts"))

    envelope = asyncio.run(service.envelope_from_run(run))

    assert envelope.runtime_trace["error_code"] == "runtime_contract_terminal_projection_missing"
    assert envelope.runtime_trace.get("terminal_projection") != "legacy_compact"


def test_new_contract_migration_has_one_contract_per_run_and_revision_guard():
    source = (ROOT / "scripts" / "migrations" / "2026_09_04_finn_v2_runtime_contract_foundation.py").read_text(encoding="utf-8")
    assert "run_id TEXT NOT NULL UNIQUE" in source
    assert "revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)" in source
    assert "terminal_projection_json JSONB" in source


def test_owned_worker_lifecycle_passes_only_run_identity_between_sessions():
    source = (ROOT / "services" / "finn_v2_run_service.py").read_text(encoding="utf-8")
    owned = source.split("async def run_foundation_lifecycle_owned", 1)[1].split("    def _is_visible_run", 1)[0]
    assert "run_id=run_id" in owned
    assert "complete_run(" in owned
    assert "create_for_run" not in owned


def test_owned_worker_lifecycle_has_a_terminal_deadline_independent_of_delivery():
    source = (ROOT / "services" / "finn_v2_run_service.py").read_text(encoding="utf-8")
    owned = source.split("async def run_foundation_lifecycle_owned", 1)[1].split("    def _is_visible_run", 1)[0]

    assert "_await_selection_or_lifecycle(" in owned
    assert "return_when=asyncio.FIRST_COMPLETED" in source
    assert "lifecycle_deadline_seconds()" in owned
    assert 'error_code="lifecycle_deadline_exceeded"' in owned
    assert "_cancel_lifecycle_within_reserve" in owned
    assert "timeout=_remaining(reserve=True)" in owned
    assert "lifecycle_released = asyncio.Event()" in owned
    assert "lifecycle_released.set()" in owned
    assert "lifecycle_released.wait()" in owned
    assert "did not release its session within the bounded reserve" in owned
    assert "lifecycle stopped after an external terminal transition" in owned


def test_verifying_failure_materializes_one_typed_terminal_projection():
    """A verifier timeout must never leave an evaluate run in ``verifying``."""
    service = object.__new__(FinnV2RunService)
    persisted = []

    class _Contracts:
        async def materialize_terminal(self, **kwargs):
            persisted.append(("contract", kwargs))
            return SimpleNamespace(terminal_projection_json={
                "run_id": kwargs["run_id"], "terminal_status": kwargs["status"],
                "error_code": kwargs["error_code"], "response": kwargs["response"],
            })

    async def _persist_transition(*_args, **kwargs):
        persisted.append(("run", kwargs))

    async def _rollback_failed_session(**_kwargs):
        return None

    service.runtime_contracts = _Contracts()
    service.persist_transition = _persist_transition
    service._rollback_failed_session = _rollback_failed_session
    service._session_requires_rollback = lambda: False

    asyncio.run(service.fail_run(
        run_id="evaluate-verifying-timeout",
        user_id=7,
        error_code="lifecycle_deadline_exceeded",
        error_message="verification timed out",
        failure_stage="verifying",
        primary_exception=TimeoutError("verification timed out"),
    ))

    assert persisted[0][0] == "contract"
    assert persisted[0][1]["status"] == "failed"
    assert persisted[0][1]["error_code"] == "lifecycle_deadline_exceeded"
    assert persisted[1][0] == "run"
    assert persisted[1][1]["next_status"] == "failed"


def test_selector_persistence_precedes_post_selection_execution_and_has_a_separate_budget():
    orchestrator = (ROOT / "services" / "finn_v2_orchestrator_service.py").read_text(encoding="utf-8")
    lifecycle = (ROOT / "services" / "finn_v2_run_service.py").read_text(encoding="utf-8")

    assert "self.analysis.analyze_async(" in orchestrator
    assert "asyncio.to_thread(\n                    self.analysis.analyze" not in orchestrator
    assert "selector_phase_deadline_seconds" in orchestrator
    assert orchestrator.index("record_selection(") < orchestrator.index("execute_tool_plan(")
    assert orchestrator.index("selection_persisted()") < orchestrator.index("execute_tool_plan(")
    assert "selection_ready.wait()" in lifecycle
    assert "selector_started.wait()" in lifecycle
    assert lifecycle.index("selector_started.wait()") < lifecycle.index("selection_ready.wait()")
    assert "selector_phase_started" in lifecycle
    assert "selector_started()" in orchestrator
    assert "terminal_persistence_reserve_seconds" in lifecycle
    assert "deadline = monotonic()" in lifecycle
    assert "_remaining(reserve=True)" in lifecycle
    assert "before_selector_provider" in orchestrator
    assert orchestrator.index("before_selector_provider") < orchestrator.index("selector_started()")


def test_reasoning_provider_call_does_not_block_the_lifecycle_event_loop():
    source = (ROOT / "services" / "finn_v2_reasoning_service.py").read_text(encoding="utf-8")

    assert "await openai_client.ask_gpt_structured_response_async(" in source
    assert "asyncio.to_thread(\n                    openai_client.ask_gpt_structured_response" not in source


def test_semantic_verifier_has_the_same_database_and_deadline_boundary():
    verifier = (ROOT / "services" / "finn_v2_response_verifier_service.py").read_text(encoding="utf-8")
    semantic = (ROOT / "services" / "finn_v2_semantic_verifier_service.py").read_text(encoding="utf-8")

    assert verifier.index("_commit_before_provider_call()") < verifier.index("semantic.verify_async(")
    assert "remaining_lifecycle_seconds" in verifier
    assert "remaining_lifecycle_seconds" in semantic
    assert "semantic_verifier_budget_exhausted" in semantic


def test_orchestrator_persists_final_operation_before_contract_derived_selection():
    orchestrator = (ROOT / "services" / "finn_v2_orchestrator_service.py").read_text(encoding="utf-8")

    assert orchestrator.index("record_initial_intent(") < orchestrator.index("record_final_operation(")
    assert orchestrator.index("record_final_operation(") < orchestrator.index("record_selection(")
    assert orchestrator.index("record_selection(") < orchestrator.index("execute_tool_plan(")


def test_selected_capability_uses_the_post_selector_registry_fast_path():
    orchestrator = (ROOT / "services" / "finn_v2_orchestrator_service.py").read_text(encoding="utf-8")
    run_service = FinnV2RunService(session=object())

    assert 'execution_view["initial_operation_id"] == "capability"' in orchestrator
    assert orchestrator.index("capability_fast_path_completed") < orchestrator.index("execute_tool_plan(")

    response = run_service._terminal_placeholder_response(
        interaction_mode="CAPABILITY",
        terminal_status="completed",
        orchestrator={},
        verifier={},
        reasoning={},
        delivery_envelope={},
    )

    assert response["mode"] == "CAPABILITY"
    assert response["verifier_status"] == "registry_grounded"
    assert "tradingcontext" in response["content"]


@pytest.mark.parametrize("locale, expected", [
    ("nl", "Antwoord gestopt."),
    ("en", "Response stopped."),
    ("de", "Antwort gestoppt."),
])
def test_cancel_run_persists_the_same_localized_text_as_the_chat(locale, expected):
    service = FinnV2RunService(session=object())
    service.runs = SimpleNamespace(get_by_id_for_user=AsyncMock(return_value=SimpleNamespace(
        workspace_hints_json={"locale": locale}, client_context_json={},
    )))
    service.runtime_contracts = SimpleNamespace(materialize_terminal=AsyncMock(
        return_value=SimpleNamespace(terminal_projection_json={"status": "canceled"}),
    ))
    service.persist_transition = AsyncMock()

    asyncio.run(service.cancel_run(run_id="run-stop", user_id=7))

    contract_response = service.runtime_contracts.materialize_terminal.await_args.kwargs["response"]
    persisted = service.persist_transition.await_args.kwargs["response_json"]
    assert contract_response["content"] == expected
    assert persisted["content"] == expected
    assert service.persist_transition.await_args.kwargs["next_status"] == "canceled"


@pytest.mark.parametrize("first_status, second_status", [
    ("completed", "canceled"),
    ("canceled", "completed"),
])
def test_first_terminal_writer_wins_when_stop_races_with_completion(first_status, second_status):
    repo = object.__new__(FinnV2RuntimeContractRepository)
    row = SimpleNamespace(state_json={"terminal_status": first_status})
    repo._required_for_update = AsyncMock(return_value=row)
    repo._write_revision = AsyncMock()

    with pytest.raises(RuntimeContractConflictError, match="runtime_contract_already_terminal"):
        asyncio.run(repo.materialize_terminal(
            run_id="run-stop", status=second_status, mode="UNAVAILABLE",
            response={"content": "late response"},
        ))

    assert row.state_json["terminal_status"] == first_status
    repo._write_revision.assert_not_awaited()


def test_collecting_setup_draft_uses_product_copy_in_its_terminal_placeholder():
    run_service = FinnV2RunService(session=object())

    response = run_service._terminal_placeholder_response(
        interaction_mode="CREATE_PROPOSAL",
        terminal_status="clarification_required",
        orchestrator={},
        verifier={},
        reasoning={},
        delivery_envelope={},
        setup_draft={
            "operation_id": "create_setup",
            "requested_slot": "dca_frequency",
            "supplied_inputs": {"name": "FINN DCA Flow 0914"},
        },
    )

    assert response["mode"] == "CLARIFICATION"
    assert "dagelijks" in response["content"]
    assert "dca_frequency" not in response["content"]


def test_guided_question_overrides_mismatched_model_copy_for_the_actual_slot():
    run_service = FinnV2RunService(session=object())
    response = run_service._align_guided_clarification(
        {"mode": "CLARIFICATION", "content": "Je zei eerder wekelijks. Vast of Smart DCA?",
         "proposal_id": "wrong", "confirmation_required": True},
        terminal_status="clarification_required",
        guided_draft={
            "operation_id": "create_setup", "draft_status": "collecting",
            "requested_slot": "timeframe", "supplied_inputs": {"setup_type": "dca"},
        },
        locale="nl",
    )
    assert response["content"] == (
        "Welk analysetijdsframe wil je voor deze setup gebruiken, bijvoorbeeld 1D (daggrafiek) "
        "of 4H (vieruursgrafiek)? Dit bepaalt niet hoe vaak je DCA koopt; dat vraag ik apart."
    )
    assert response["proposal_id"] is None
    assert response["confirmation_required"] is False
    assert response["choice_options"] == [
        {"label": "1D", "reply": "1D"}, {"label": "4H", "reply": "4H"},
    ]
    assert [choice.reply for choice in VerifiedResponse(**response).choice_options] == ["1D", "4H"]
    coach = {"mode": "COACH", "content": "Je plan vraagt om geduld."}
    assert run_service._align_guided_clarification(
        coach, terminal_status="completed", guided_draft={}, locale="nl",
    ) is coach


def test_guided_pair_choices_match_the_requested_slot_not_prior_question():
    response = FinnV2RunService._align_guided_clarification(
        {"mode": "CLARIFICATION", "content": "Choose a timeframe", "choice_options": [
            {"label": "1D", "reply": "1D"}]},
        terminal_status="clarification_required",
        guided_draft={
            "operation_id": "create_setup", "draft_status": "collecting",
            "requested_slot": "quote_currency", "supplied_inputs": {"symbol": "BTC"},
        },
        locale="nl",
    )
    assert response["choice_options"] == [
        {"label": "EUR", "reply": "EUR"}, {"label": "USDT", "reply": "USDT"},
    ]
    assert response["proposal_id"] is None
    assert response["confirmation_required"] is False


def test_guided_choice_options_are_limited_to_supported_questions():
    assert FinnV2OperationStateService.clarification_choice_options(
        "setup_type", operation_id="create_setup", locale="nl",
    ) == [
        {"label": "Trade", "reply": "Trade"},
        {"label": "DCA", "reply": "DCA"},
    ]
    assert FinnV2OperationStateService.clarification_choice_options(
        "dca_frequency", operation_id="create_setup", locale="en",
    ) == [
        {"label": "Daily", "reply": "Daily"},
        {"label": "Weekly", "reply": "Weekly"},
        {"label": "Monthly", "reply": "Monthly"},
    ]
    assert FinnV2OperationStateService.clarification_choice_options(
        "timeframe", operation_id="delete_setup", locale="nl",
    ) == []
    assert FinnV2OperationStateService.clarification_choice_options(
        "name", operation_id="create_setup", locale="nl",
    ) == []


def test_asset_correction_is_visible_in_guided_clarification():
    response = FinnV2RunService._align_guided_clarification(
        {"mode": "CLARIFICATION", "content": "old question"},
        terminal_status="clarification_required",
        guided_draft={
            "operation_id": "create_setup", "draft_status": "collecting",
            "requested_slot": "timeframe",
            "supplied_inputs": {"symbol": "AAPL", "setup_type": "dca"},
        },
        locale="nl",
        user_message="Ik bedoel Apple in plaats van ETH",
    )
    assert response["content"].startswith("Ik gebruik nu AAPL voor dit concept.")
    assert "analysetijdsframe" in response["content"]


def test_two_asset_change_without_scope_asks_which_product_surface():
    response = FinnV2RunService._align_guided_clarification(
        {"mode": "CLARIFICATION", "content": "Wat wil je verbeteren?"},
        terminal_status="clarification_required",
        guided_draft={
            "operation_id": "clarify_request", "draft_status": "collecting",
            "requested_slot": "requested_change", "supplied_inputs": {},
        },
        locale="nl",
        user_message="Haal Apple weg en voeg BTC/EUR toe",
    )
    assert response["content"] == "Bedoel je een wijziging in je watchlist of je portfolio?"


def test_cancelled_guided_draft_uses_natural_terminal_copy():
    run_service = FinnV2RunService(session=object())

    response = run_service._terminal_placeholder_response(
        interaction_mode="CREATE_PROPOSAL",
        terminal_status="clarification_required",
        orchestrator={},
        verifier={},
        reasoning={},
        delivery_envelope={},
        setup_draft={
            "operation_id": "create_strategy",
            "draft_status": "cancelled",
            "supplied_inputs": {"name": "Visible Card Strategy"},
        },
    )

    assert response["mode"] == "CLARIFICATION"
    assert response["verifier_status"] == "registry_grounded"
    assert response["content"] == "Het strategievoorstel is geannuleerd. Er is niets gewijzigd."


@pytest.mark.parametrize("locale,phrase", [
    ("nl", "Het tradevoorstel is geannuleerd."),
    ("en", "The trade proposal was cancelled."),
    ("de", "Der Tradevorschlag wurde abgebrochen."),
])
def test_cancelled_manual_trade_draft_has_localized_terminal_copy(locale, phrase):
    response = FinnV2RunService(session=object())._terminal_placeholder_response(
        interaction_mode="CREATE_PROPOSAL", terminal_status="clarification_required",
        orchestrator={}, verifier={}, reasoning={}, delivery_envelope={},
        setup_draft={"operation_id": "create_manual_trade_plan", "draft_status": "cancelled"},
        locale=locale,
    )
    assert response["mode"] == "CLARIFICATION"
    assert response["verifier_status"] == "registry_grounded"
    assert phrase in response["content"]


def test_collecting_strategy_and_bot_drafts_use_contract_questions_not_internal_keys():
    run_service = FinnV2RunService(session=object())

    strategy = run_service._terminal_placeholder_response(
        interaction_mode="CREATE_PROPOSAL",
        terminal_status="clarification_required",
        orchestrator={},
        verifier={},
        reasoning={},
        delivery_envelope={},
        setup_draft={
            "operation_id": "create_strategy",
            "requested_slot": "execution_mode",
            "supplied_inputs": {"setup_id": 332},
        },
    )
    bot = run_service._terminal_placeholder_response(
        interaction_mode="CREATE_PROPOSAL",
        terminal_status="clarification_required",
        orchestrator={},
        verifier={},
        reasoning={},
        delivery_envelope={},
        setup_draft={
            "operation_id": "create_bot",
            "requested_slot": "name",
            "supplied_inputs": {"strategy_id": 330},
        },
    )

    assert "execution_mode" not in strategy["content"]
    assert "vast bedrag" in strategy["content"].lower()
    assert "eigen curve" in strategy["content"].lower()
    assert "name" not in bot["content"].lower()
    assert "bot" in bot["content"].lower()


def test_limited_terminal_responses_publish_a_safe_typed_reason():
    service = FinnV2RunService(session=object())

    assert service._terminal_reason(
        terminal_status="downgraded",
        orchestrator={"unavailable_codes": ["active_setup_not_available"]},
        policy={},
        verifier={"reason_codes": ["evidence_scope_incomplete"]},
        reasoning={},
    ) == "evidence_scope_incomplete"
    assert service._terminal_reason(
        terminal_status="unavailable", orchestrator={}, policy={}, verifier={}, reasoning={}
    ) == "terminal_unavailable"
    assert service._terminal_reason(
        terminal_status="completed", orchestrator={}, policy={}, verifier={}, reasoning={}
    ) is None

    assert service._terminal_reason(
        terminal_status="downgraded",
        orchestrator={},
        policy={"blocking_codes": ["proposals_disabled"]},
        verifier={"reason_codes": ["response_not_answering_question"]},
        reasoning={},
    ) == "proposals_disabled"


def test_selector_provider_budget_leaves_time_for_the_persisted_selection(monkeypatch):
    monkeypatch.setenv("FINN_V2_SELECTOR_PHASE_DEADLINE_SECONDS", "35")
    monkeypatch.setenv("FINN_V2_TERMINAL_PERSISTENCE_RESERVE_SECONDS", "2")
    flags = FinnV2FlagService()
    selector = (ROOT / "services" / "finn_v2_structured_operation_selector_service.py").read_text(encoding="utf-8")

    assert flags.selector_provider_timeout_seconds() == 10
    assert flags.selector_phase_deadline_seconds() == 12
    assert flags.responses_lifecycle_deadline_seconds() == 60
    monkeypatch.setenv("FINN_V2_RESPONSES_LIFECYCLE_DEADLINE_SECONDS", "100")
    assert flags.responses_lifecycle_deadline_seconds() == 60
    assert flags.selector_provider_timeout_seconds() < flags.lifecycle_deadline_seconds()
    assert flags.selector_max_output_tokens() == 240
    assert "timeout_seconds=selector_timeout_seconds" in (
        ROOT / "services" / "finn_v2_operation_classification_service.py"
    ).read_text(encoding="utf-8")
    assert "selector_timeout_seconds=self.flags.selector_provider_timeout_seconds()" in (
        ROOT / "services" / "finn_v2_orchestrator_service.py"
    ).read_text(encoding="utf-8")
    assert "selector_max_output_tokens=self.flags.selector_max_output_tokens()" in (
        ROOT / "services" / "finn_v2_orchestrator_service.py"
    ).read_text(encoding="utf-8")
    assert "phase_budget_seconds" in selector


def test_verifier_rechecks_safe_downgrades_through_the_canonical_deterministic_path():
    source = (ROOT / "services" / "finn_v2_response_verifier_service.py").read_text(encoding="utf-8")

    assert "await self._verify(" not in source
    assert source.count("self._deterministic_verify(") >= 3


def test_worker_dispatch_keeps_the_created_contract_attached_to_the_same_run(monkeypatch):
    """Exercise the production worker entrypoint without replacing it by complete_run."""
    from backend.celery_task import finn_v2_task

    run = SimpleNamespace(id="run-worker-1", user_id=7, status="created")
    created_contracts = {run.id: "contract-run-worker-1"}
    calls = []

    class _Result:
        def scalars(self):
            return SimpleNamespace(first=lambda: run)

    class _Session:
        async def execute(self, _statement):
            return _Result()

        async def commit(self):
            return None

    class _Context:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_args):
            return False

    class _Dispatches:
        def __init__(self, _session):
            pass

        async def claim(self, **_kwargs):
            return SimpleNamespace(dispatch_id="dispatch-worker-1")

        async def heartbeat(self, **_kwargs):
            calls.append("heartbeat")

        async def mark_completed(self, dispatch_id):
            calls.append(("completed", dispatch_id))

        async def mark_failure(self, **_kwargs):
            raise AssertionError("worker must not fail")

    class _RunService:
        def __init__(self, _session):
            self.runtime_contracts = SimpleNamespace(record_phase_timestamp=self._record_phase_timestamp)

        async def _record_phase_timestamp(self, *, run_id, phase):
            calls.append(("phase", run_id, phase))

        @classmethod
        async def run_foundation_lifecycle_owned(cls, *, run_id, user_id):
            assert created_contracts[run_id] == "contract-run-worker-1"
            run.status = "completed"
            calls.append(("lifecycle", run_id, user_id))

    monkeypatch.setattr(finn_v2_task, "async_session_factory", lambda: _Context())
    monkeypatch.setattr(finn_v2_task, "FinnV2DispatchRepository", _Dispatches)
    monkeypatch.setattr(finn_v2_task, "FinnV2RunService", _RunService)

    assert asyncio.run(finn_v2_task._process_finn_v2_run(run_id=run.id, owner="worker-1")) == run.id
    assert calls == [
        ("phase", run.id, "dispatch_claimed"),
        "heartbeat",
        ("lifecycle", run.id, 7),
        ("completed", "dispatch-worker-1"),
    ]
