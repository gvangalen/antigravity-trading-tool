from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
from fastapi import Request
from sqlalchemy.dialects import postgresql

from backend.api import finn_v2_api
from backend.main import app


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def mappings(self):
        return self

    def all(self):
        return self.rows

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


def test_v2_history_is_owner_scoped_and_restores_only_visible_text(monkeypatch):
    from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository

    async def no_open_proposal(self, *, conversation_id, user_id):
        assert user_id == 351
        return None

    monkeypatch.setattr(FinnV2ProposalRepository, "get_latest_open_for_conversation", no_open_proposal)
    now = datetime.now(timezone.utc)
    conversation = SimpleNamespace(
        id="finn-v2-conv-owned", user_id=351, title="FINN Core V2 shadow conversation",
        updated_at=now,
    )
    runs = [
        SimpleNamespace(id="run-first", message="Welke setup heb ik?", status="completed", response_json={
            "content": "Je BTC-setup.", "memory_offer": "Ik wil rustig vermogen opbouwen.",
        }),
        SimpleNamespace(message="Maak een voorstel", response_json={
            "content": "Dit is het voorstel.", "proposal_id": "old-proposal-secret",
        }),
        SimpleNamespace(message="Maak een BTC-setup", status="clarification_required", response_json={
            "content": "Kies 1D of 4H.",
            "choice_options": [{"label": "1D", "reply": "1D"}, {"label": "4H", "reply": "4H"}],
            "_runtime_contract_projection": {"setup_draft": {
                "operation_id": "create_setup", "requested_slot": "timeframe",
                "missing_inputs": ["timeframe"], "draft_status": "collecting",
            }},
        }),
    ]

    class _Db:
        async def execute(self, statement, params=None):
            if params is not None:
                assert params == {"user_id": 351, "conversation_id": "finn-v2-conv-owned"}
                if "FROM finn_memory_candidates" in str(statement):
                    return _Rows([{"source_run_id": "run-first", "id": "offer-first",
                                   "candidate_text": "Ik wil rustig vermogen opbouwen.", "version": 1}])
                if "FROM finn_advice_decisions" in str(statement):
                    return _Rows([])
            sql = str(statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
            ))
            assert "user_id = 351" in sql
            if "FROM finn_v2_conversations" in sql:
                return _Rows([conversation] if "finn-v2-conv-other" not in sql else [])
            assert "visibility = 'visible'" in sql
            if "finn_v2_runs.message" in sql and "finn_v2_runs.id" not in sql:
                return _Rows([runs[0].message])
            return _Rows(runs)

    async def _current_user(request: Request):
        assert request.headers["authorization"] == "Bearer history-test"
        return {"id": 351, "role": "user"}

    async def _db():
        yield _Db()

    app.dependency_overrides[finn_v2_api.get_current_user] = _current_user
    app.dependency_overrides[finn_v2_api.get_db] = _db

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            headers = {"Authorization": "Bearer history-test"}
            listing = await client.get("/api/assistant/v2/conversations", headers=headers)
            detail = await client.get("/api/assistant/v2/conversations/finn-v2-conv-owned", headers=headers)
            foreign = await client.get("/api/assistant/v2/conversations/finn-v2-conv-other", headers=headers)
            return listing, detail, foreign

    try:
        listing, detail, foreign = asyncio.run(exercise())
    finally:
        app.dependency_overrides.clear()

    assert listing.status_code == 200
    assert listing.json()[0]["title"] == "Welke setup heb ik?"
    assert detail.status_code == 200
    assert detail.json()["messages"] == [
        {"role": "user", "content": "Welke setup heb ik?"},
        {"role": "assistant", "content": "Je BTC-setup.",
         "run_id": "run-first", "memory_offer": "Ik wil rustig vermogen opbouwen.",
         "memory_offer_id": "offer-first", "memory_offer_version": 1},
        {"role": "user", "content": "Maak een voorstel"},
        {"role": "assistant", "content": "Dit is het voorstel."},
        {"role": "user", "content": "Maak een BTC-setup"},
        {"role": "assistant", "content": "Kies 1D of 4H.",
         "guided_draft": {"operation_id": "create_setup", "requested_slot": "timeframe",
                          "missing_inputs": ["timeframe"], "draft_status": "collecting"},
         "choice_options": [{"label": "1D", "reply": "1D"}, {"label": "4H", "reply": "4H"}]},
    ]
    assert foreign.status_code == 404


def test_v2_history_restores_only_latest_owner_scoped_pending_proposal(monkeypatch):
    from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository

    proposal = SimpleNamespace(
        id="finn-v2-proposal-open", run_id="run-open", operation_type="create_setup",
        asset="ETH", payload_json={"change": {"setup_fields": {"name": "ETH QA"}}},
    )
    contract = SimpleNamespace(state_json={"setup_draft": {
        "operation_id": "create_setup", "draft_status": "complete",
        "supplied_inputs": {"name": "ETH QA", "symbol": "ETH", "timeframe": "1D"},
        "missing_inputs": [],
    }})

    async def latest_open(self, *, conversation_id, user_id):
        assert (conversation_id, user_id) == ("finn-v2-conv-owned", 351)
        return proposal, contract

    monkeypatch.setattr(FinnV2ProposalRepository, "get_latest_open_for_conversation", latest_open)

    class _Db:
        async def execute(self, statement, params=None):
            if params is not None:
                assert params == {"user_id": 351, "conversation_id": "finn-v2-conv-owned"}
                return _Rows([])
            sql = str(statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
            ))
            assert "user_id = 351" in sql
            if "FROM finn_v2_conversations" in sql:
                return _Rows([SimpleNamespace(id="finn-v2-conv-owned")])
            return _Rows([
                SimpleNamespace(id="run-old", message="Oud voorstel", response_json={
                    "content": "Oude kaart", "proposal_id": "old-proposal",
                }),
                SimpleNamespace(id="run-open", message="Nieuw voorstel", response_json={
                    "content": "Dit is je ETH-concept.", "proposal_id": proposal.id,
                }),
            ])

    async def _current_user():
        return {"id": 351, "role": "user"}

    async def _db():
        yield _Db()

    app.dependency_overrides[finn_v2_api.get_current_user] = _current_user
    app.dependency_overrides[finn_v2_api.get_db] = _db

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            return await client.get("/api/assistant/v2/conversations/finn-v2-conv-owned")

    try:
        response = asyncio.run(exercise())
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assistants = [item for item in response.json()["messages"] if item["role"] == "assistant"]
    assert "pending_proposal" not in assistants[0]
    pending = assistants[1]["pending_proposal"]
    assert pending["proposal_id"] == proposal.id
    assert pending["run_id"] == proposal.run_id
    assert pending["draft"]["supplied_inputs"]["name"] == "ETH QA"
    assert "confirmation_token" not in str(response.json())
