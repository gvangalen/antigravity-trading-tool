"""The new memory and advice links fail closed at the owner and market boundary."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from backend.services.finn_advice_learning_service import FinnAdviceLearningService
from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService


class Rows:
    def __init__(self, value=None):
        self.value = value

    def mappings(self):
        return self

    def one_or_none(self):
        return self.value

    def first(self):
        return self.value

    def all(self):
        return self.value or []

    def scalar_one_or_none(self):
        return self.value


def session(*rows):
    remaining = iter(Rows(row) for row in rows)

    async def execute(query, params):
        return next(remaining)

    return SimpleNamespace(execute=AsyncMock(side_effect=execute), commit=AsyncMock())


def test_advice_pair_must_be_unambiguous_and_coach_requested():
    assert FinnAdviceLearningService.exact_pair(
        "Wat vind je van BTC/USDT?", "Voor BTC/USDT past wachten bij je plan.",
    ) == "BTC/USDT"
    assert FinnAdviceLearningService.exact_pair(
        "Wat vind je van BTC/USDT?", "BTC/USDT verschilt van BTC/EUR.",
    ) is None
    assert FinnAdviceLearningService.exact_pair(
        "Wat vind je van BTC/EUR?", "Voor BTC/USDT past wachten.",
    ) is None
    quiet = session()
    result = asyncio.run(FinnAdviceLearningService(quiet).capture_for_answer(
        message="Wat is de BTC/USDT koers?", answer="BTC/USDT staat op 100.",
    ))
    assert result is None
    quiet.execute.assert_not_awaited()


def test_memory_candidate_requires_owner_conversation_version_and_exact_text():
    future = datetime.now(timezone.utc) + timedelta(days=1)
    db = session({"candidate_text": "Ik wil rustig opbouwen.", "version": 2,
                  "status": "offered", "expires_at": future})
    asyncio.run(FinnMemoryCandidateService(db).validate_acceptance(
        user_id=7, conversation_id="conv-7", candidate_id="memory-7",
        version=2, message="Ik wil rustig opbouwen.",
    ))
    params = db.execute.await_args.args[1]
    assert params == {"id": "memory-7", "user_id": 7, "conversation_id": "conv-7"}
    denied = session(None)
    with pytest.raises(ValueError, match="memory_candidate_unavailable"):
        asyncio.run(FinnMemoryCandidateService(denied).validate_acceptance(
            user_id=8, conversation_id="conv-7", candidate_id="memory-7",
            version=2, message="Ik wil rustig opbouwen.",
        ))
    changed = session({"candidate_text": "Ik wil rustig opbouwen.", "version": 2,
                       "status": "offered", "expires_at": future})
    with pytest.raises(ValueError, match="memory_candidate_unavailable"):
        asyncio.run(FinnMemoryCandidateService(changed).validate_acceptance(
            user_id=7, conversation_id="conv-7", candidate_id="memory-7",
            version=2, message="Ik wil veel risico nemen.",
        ))


def test_confirmed_chat_memory_cannot_claim_an_existing_profile_line():
    db = session({"client_context_json": {}, "conversation_id": "conv-7"},
                 {"ai_preferences": {"trader_context": "Ik wil rustig opbouwen."}})
    with pytest.raises(ValueError, match="memory_candidate_already_in_profile"):
        asyncio.run(FinnMemoryCandidateService(db).preflight_execution(
            user_id=7, proposal_run_id="run-7", saved_note="Ik wil rustig opbouwen.",
            context_update_mode="append",
        ))
    assert db.execute.await_count == 2
    assert "FOR UPDATE" in str(db.execute.await_args.args[0])


def test_standalone_confirmed_chat_note_gets_a_managed_item():
    db = session({"client_context_json": {}, "conversation_id": "conv-7"}, None)
    asyncio.run(FinnMemoryCandidateService(db).confirm_execution(
        user_id=7, proposal_run_id="run-7", proposal_id="proposal-7",
        saved_note="Ik wil rustig opbouwen.", context_update_mode="append",
    ))
    sql, params = db.execute.await_args.args
    assert "INSERT INTO finn_memory_items" in str(sql)
    assert params["source_candidate_id"] is None
    assert params["saved_text"] == "Ik wil rustig opbouwen."


@pytest.mark.parametrize("length", [241, 800, 1000])
def test_standalone_profile_note_lengths_remain_confirmable(length):
    note = "A" * length
    preflight = session({"client_context_json": {}, "conversation_id": "conv-7"},
                        {"ai_preferences": {"trader_context": ""}})
    asyncio.run(FinnMemoryCandidateService(preflight).preflight_execution(
        user_id=7, proposal_run_id="run-7", saved_note=note,
        context_update_mode="append",
    ))
    confirmed = session({"client_context_json": {}, "conversation_id": "conv-7"}, None)
    asyncio.run(FinnMemoryCandidateService(confirmed).confirm_execution(
        user_id=7, proposal_run_id="run-7", proposal_id="proposal-7",
        saved_note=note, context_update_mode="append",
    ))
    assert len(confirmed.execute.await_args.args[1]["saved_text"]) == length


def test_withdraw_refuses_a_stale_item_after_profile_was_changed():
    db = session({"ai_preferences": {"trader_context": "Een andere voorkeur."}},
                 {"saved_text": "Ik wil rustig opbouwen.", "version": 1,
                  "status": "active"})
    with pytest.raises(ValueError, match="memory_item_profile_changed"):
        asyncio.run(FinnMemoryCandidateService(db).change_item(
            user_id=7, item_id="item-7", version=1, new_text=None,
        ))
    assert db.execute.await_count == 2
    db.commit.assert_not_awaited()


@pytest.mark.parametrize("length", [241, 800, 1000])
def test_managed_note_can_be_edited_to_profile_contract_limit(length):
    db = session({"ai_preferences": {"trader_context": "Old note"}},
                 {"saved_text": "Old note", "version": 1, "status": "active"}, 2)
    replacement = "A" * length
    with patch("backend.infrastructure.repositories.user_repository.UserRepository.update_ai_preferences",
               new=AsyncMock()) as update:
        result = asyncio.run(FinnMemoryCandidateService(db).change_item(
            user_id=7, item_id="item-7", version=1, new_text=replacement,
        ))
    assert result["text"] == replacement
    update.assert_awaited_once_with(7, {"trader_context": replacement}, commit=False)
    db.commit.assert_awaited_once()


def test_advice_decision_rejects_unverified_and_cross_pair():
    unverified = session({
        "conversation_id": "conv-7", "message": "Wat vind je van BTC/USDT?",
        "response_json": {"verifier_status": "failed", "mode": "READ",
                          "content": "BTC/USDT"}, "status": "completed",
        "completed_at": datetime.now(timezone.utc),
    })
    with pytest.raises(HTTPException) as exc:
        asyncio.run(FinnAdviceLearningService(unverified).record_decision(
            user_id=7, source_run_id="run-7", market_id=31,
            choice="consider", idempotency_key="decision-7",
        ))
    assert exc.value.status_code == 409
    assert unverified.execute.await_count == 1

    cross_pair = session({
        "conversation_id": "conv-7", "message": "Wat vind je van BTC/USDT?",
        "response_json": {"verifier_status": "passed", "mode": "READ",
                          "content": "BTC/USDT past bij je plan.",
                          "advice_capture": {"market_id": 31}}, "status": "completed",
        "completed_at": datetime.now(timezone.utc),
    }, {"asset_symbol": "BTC", "quote_currency": "EUR"})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(FinnAdviceLearningService(cross_pair).record_decision(
            user_id=7, source_run_id="run-7", market_id=32,
            choice="consider", idempotency_key="decision-7",
        ))
    assert exc.value.status_code == 409
    assert cross_pair.execute.await_count == 1


@pytest.mark.parametrize("choice,market_id,order_side,linked", [
    ("skip", 31, "buy", None),
    ("consider", 32, "buy", None),
    ("consider", 31, "sell", None),
    ("consider", 31, "buy", 910),
])
def test_paper_link_rejects_wrong_choice_pair_side_and_reuse(choice, market_id, order_side, linked):
    now = datetime.now(timezone.utc)
    db = session({"id": "decision-7", "choice": choice, "market_id": 31,
                  "decided_at": now, "completed_at": now - timedelta(minutes=1),
                  "source_status": "completed", "order_id": linked})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(FinnAdviceLearningService(db).require_order_link(
            user_id=7, decision_id="decision-7", market_id=market_id,
            order_side=order_side,
        ))
    assert exc.value.status_code == 409
    assert db.execute.await_args.args[1]["user_id"] == 7


def test_paper_link_rejects_source_run_that_is_no_longer_completed():
    now = datetime.now(timezone.utc)
    db = session({"id": "decision-7", "choice": "consider", "market_id": 31,
                  "decided_at": now, "completed_at": now - timedelta(minutes=1),
                  "source_status": "failed", "order_id": None})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(FinnAdviceLearningService(db).require_order_link(
            user_id=7, decision_id="decision-7", market_id=31, order_side="buy",
        ))
    assert exc.value.status_code == 409
