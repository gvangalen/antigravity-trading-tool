from __future__ import annotations

import asyncio
import json
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, constr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.domain.finn_v2_contract import is_terminal_status
from backend.domain.finn_v2_runtime_contract import RuntimeContractConflictError
from backend.infrastructure.database import async_session_factory, get_db, measure_read_connection_acquire
from backend.infrastructure.models import FinnV2Conversation, FinnV2Run
from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import FinnV2RuntimeContractRepository
from backend.schemas.finn_v2_schema import (
    AgentRunCancelResponse,
    AgentRunRequest,
    AgentRunStatusEnvelope,
)
from backend.services.finn_v2_gateway_service import FinnV2GatewayService
from backend.services.finn_v2_run_service import FinnV2RunService
from backend.schemas.finn_v2_proposal_review import requested_state_for_review
from backend.utils.auth_utils import get_current_user


router = APIRouter()


class MemoryCandidateDismissRequest(BaseModel):
    version: int


class MemoryItemEditRequest(BaseModel):
    version: int
    text: constr(min_length=1, max_length=1000)


@router.get("/assistant/v2/memory-items")
async def list_memory_items(offset: int = 0,
                            current_user: dict = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    if offset < 0 or offset > 10000:
        raise HTTPException(422, "Ongeldige paginering")
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
    rows = await FinnMemoryCandidateService(db).list_items(
        user_id=int(current_user["id"]), offset=offset,
    )
    return {"items": rows[:50], "has_more": len(rows) > 50}


@router.patch("/assistant/v2/memory-items/{item_id}")
async def edit_memory_item(item_id: str, payload: MemoryItemEditRequest,
                           current_user: dict = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
    try:
        return await FinnMemoryCandidateService(db).change_item(
            user_id=int(current_user["id"]), item_id=item_id,
            version=payload.version, new_text=payload.text,
        )
    except ValueError as exc:
        raise HTTPException(409, "Deze onthouden voorkeur is gewijzigd. Vernieuw je profiel.") from exc


@router.delete("/assistant/v2/memory-items/{item_id}")
async def withdraw_memory_item(item_id: str, version: int,
                               current_user: dict = Depends(get_current_user),
                               db: AsyncSession = Depends(get_db)):
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
    try:
        return await FinnMemoryCandidateService(db).change_item(
            user_id=int(current_user["id"]), item_id=item_id,
            version=version, new_text=None,
        )
    except ValueError as exc:
        raise HTTPException(409, "Deze onthouden voorkeur is gewijzigd. Vernieuw je profiel.") from exc


@router.get("/assistant/v2/memory-candidates/{candidate_id}")
async def get_memory_candidate(candidate_id: str,
                               current_user: dict = Depends(get_current_user),
                               db: AsyncSession = Depends(get_db)):
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
    try:
        return await FinnMemoryCandidateService(db).get(
            user_id=int(current_user["id"]), candidate_id=candidate_id,
        )
    except LookupError as exc:
        raise HTTPException(404, "Onthoudvoorstel niet gevonden") from exc


@router.post("/assistant/v2/memory-candidates/{candidate_id}/dismiss")
async def dismiss_memory_candidate(candidate_id: str,
                                   payload: MemoryCandidateDismissRequest,
                                   current_user: dict = Depends(get_current_user),
                                   db: AsyncSession = Depends(get_db)):
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService
    try:
        return await FinnMemoryCandidateService(db).dismiss(
            user_id=int(current_user["id"]), candidate_id=candidate_id,
            version=payload.version,
        )
    except ValueError as exc:
        raise HTTPException(409, "Onthoudvoorstel niet meer beschikbaar") from exc


class AdviceDecisionRequest(BaseModel):
    source_run_id: constr(min_length=8, max_length=128)
    market_id: int
    choice: constr(regex="^(consider|skip|depart)$")
    idempotency_key: constr(min_length=8, max_length=128)


@router.post("/assistant/v2/advice-decisions")
async def record_advice_decision(
    payload: AdviceDecisionRequest,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from backend.services.finn_advice_learning_service import FinnAdviceLearningService

    return await FinnAdviceLearningService(db).record_decision(
        user_id=int(current_user["id"]), source_run_id=payload.source_run_id,
        market_id=payload.market_id, choice=payload.choice,
        idempotency_key=payload.idempotency_key,
    )


@router.get("/assistant/v2/advice-decisions/paper-eligible")
async def list_paper_eligible_advice_decisions(
    market_id: int,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import text

    if market_id <= 0:
        raise HTTPException(422, "Ongeldig handelspaar")
    rows = (await db.execute(text("""
        SELECT d.id,d.trading_pair,d.choice,d.decided_at,
               LEFT(d.advice_snapshot,100) AS answer_excerpt
        FROM finn_advice_decisions d
        LEFT JOIN finn_advice_trade_links l ON l.user_id=d.user_id AND l.decision_id=d.id
        WHERE d.user_id=:user_id AND d.market_id=:market_id
          AND d.choice IN ('consider','depart') AND l.order_id IS NULL
          AND d.decided_at > NOW() - INTERVAL '30 days'
        ORDER BY d.decided_at DESC LIMIT 10
    """), {"user_id": int(current_user["id"]), "market_id": market_id})).mappings().all()
    return {"items": [dict(row) for row in rows]}


@router.delete("/assistant/v2/advice-decisions/{decision_id}")
async def delete_advice_decision(decision_id: str,
                                 current_user: dict = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)):
    owner_id = int(current_user["id"])
    row = (await db.execute(text("""
        SELECT d.id, EXISTS (
            SELECT 1 FROM finn_advice_trade_links l
            WHERE l.user_id=d.user_id AND l.decision_id=d.id
        ) AS linked
        FROM finn_advice_decisions d
        WHERE d.id=:id AND d.user_id=:user_id FOR UPDATE OF d
    """), {"id": decision_id, "user_id": owner_id})).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Keuze niet gevonden")
    if row["linked"]:
        raise HTTPException(409, "Deze keuze is gekoppeld aan een Paper-trade en blijft bij de reflectie bewaard")
    await db.execute(text("""
        DELETE FROM finn_advice_decisions
        WHERE id=:id AND user_id=:user_id
    """), {"id": decision_id, "user_id": owner_id})
    await db.commit()
    return {"deleted": True}


@router.get("/assistant/v2/conversations")
async def list_finn_v2_conversations(
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List only the owner's visible FINN 2.0 conversations."""
    user_id = int(current_user["id"])
    await measure_read_connection_acquire(db, route="finn_conversations", trace_id=getattr(request.state, "trace_id", None))
    rows = (await db.execute(
        select(FinnV2Conversation)
        .where(FinnV2Conversation.user_id == user_id)
        .order_by(FinnV2Conversation.updated_at.desc())
        .limit(20)
    )).scalars().all()
    result = []
    for row in rows:
        first_run = (await db.execute(
            select(FinnV2Run.message)
            .where(
                FinnV2Run.user_id == user_id,
                FinnV2Run.conversation_id == row.id,
                FinnV2Run.visibility == "visible",
            )
            .order_by(FinnV2Run.created_at.asc())
            .limit(1)
        )).scalar_one_or_none()
        if first_run is None:
            continue
        # V2 rows still carry a legacy internal placeholder title. The first
        # visible user turn is the readable conversation title.
        title = str(first_run or "FINN gesprek").strip()
        result.append({"id": row.id, "title": title[:88], "updated_at": row.updated_at})
    return result


@router.get("/assistant/v2/conversations/{conversation_id}")
async def get_finn_v2_conversation(
    conversation_id: str,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Restore visible conversation text and its latest still-open proposal."""
    user_id = int(current_user["id"])
    row = (await db.execute(
        select(FinnV2Conversation).where(
            FinnV2Conversation.id == conversation_id,
            FinnV2Conversation.user_id == user_id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="FINN gesprek niet gevonden")
    runs = (await db.execute(
        select(FinnV2Run)
        .where(
            FinnV2Run.user_id == user_id,
            FinnV2Run.conversation_id == conversation_id,
            FinnV2Run.visibility == "visible",
        )
        .order_by(FinnV2Run.created_at.asc())
        .limit(100)
    )).scalars().all()
    offered = (await db.execute(text("""
        SELECT source_run_id,id,candidate_text,version
        FROM finn_memory_candidates
        WHERE user_id=:user_id AND conversation_id=:conversation_id
          AND status='offered' AND expires_at>NOW()
    """), {"user_id": user_id, "conversation_id": conversation_id})).mappings().all()
    offered_by_run = {item["source_run_id"]: item for item in offered}
    decisions = (await db.execute(text("""
        SELECT source_run_id,id,choice FROM finn_advice_decisions
        WHERE user_id=:user_id AND conversation_id=:conversation_id
    """), {"user_id": user_id, "conversation_id": conversation_id})).mappings().all()
    decisions_by_run = {item["source_run_id"]: item for item in decisions}
    from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository

    latest_open = await FinnV2ProposalRepository(db).get_latest_open_for_conversation(
        conversation_id=conversation_id, user_id=user_id,
    )
    pending_by_run = {}
    if latest_open is not None:
        proposal, contract = latest_open
        state = dict(contract.state_json or {})
        guided = dict(state.get("guided_state") or {})
        operation_id = str(proposal.operation_type or "")
        draft_key = "setup_draft" if operation_id == "create_setup" else "action_draft"
        draft = dict(state.get(draft_key) or {})
        if not draft:
            draft = {
                "operation_id": operation_id,
                "draft_status": "complete",
                "supplied_inputs": dict(guided.get("collected_inputs") or {}),
                "missing_inputs": [],
            }
        change = dict((proposal.payload_json or {}).get("change") or {})
        pending_by_run[proposal.run_id] = {
            "proposal_id": proposal.id,
            "run_id": proposal.run_id,
            "conversation_id": conversation_id,
            "operation_id": operation_id,
            "asset": proposal.asset,
            "draft": draft,
            "before_state": dict(change.get("before_state") or change.get("before") or {}),
            "requested_state": requested_state_for_review(change),
        }
    messages = []
    for run in runs:
        if run.message and run.message != "[redacted by finn_v2_retention]":
            messages.append({"role": "user", "content": run.message})
        response = run.response_json or {}
        content = response.get("content") if isinstance(response, dict) else None
        if isinstance(content, str) and content.strip():
            message = {"role": "assistant", "content": content}
            if getattr(run, "status", None) == "completed" and isinstance(response, dict):
                message["run_id"] = run.id
                candidate = offered_by_run.get(run.id)
                if candidate is not None and response.get("memory_offer") == candidate["candidate_text"]:
                    message["memory_offer"] = candidate["candidate_text"]
                    message["memory_offer_id"] = candidate["id"]
                    message["memory_offer_version"] = candidate["version"]
                capture = response.get("advice_capture")
                decision = decisions_by_run.get(run.id)
                if decision is not None:
                    message["advice_decision"] = {"id": decision["id"],
                                                  "choice": decision["choice"]}
                if decision is None and isinstance(capture, dict):
                    if (isinstance(capture.get("market_id"), int)
                            and isinstance(capture.get("trading_pair"), str)):
                        message["advice_capture"] = {
                            "market_id": capture["market_id"],
                            "trading_pair": capture["trading_pair"],
                        }
            if getattr(run, "status", None) == "clarification_required" and isinstance(response, dict):
                projection = dict(response.get("_runtime_contract_projection") or {})
                guided_draft = dict(projection.get("setup_draft") or projection.get("action_draft") or {})
                choices = list(response.get("choice_options") or [])
                if guided_draft.get("requested_slot") and guided_draft.get("missing_inputs") and choices:
                    message["guided_draft"] = guided_draft
                    message["choice_options"] = choices
            pending = pending_by_run.get(getattr(run, "id", None))
            if pending is not None:
                message["pending_proposal"] = pending
            messages.append(message)
    return {"id": row.id, "messages": messages}

# Prevent proxy buffering from hiding the terminal event or keeping a closed
# generator observable as an open client stream.
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def get_gateway_service(db: AsyncSession = Depends(get_db)) -> FinnV2GatewayService:
    return FinnV2GatewayService(db)


def get_run_service(db: AsyncSession = Depends(get_db)) -> FinnV2RunService:
    return FinnV2RunService(db)


def _sse(event_name: str, payload: dict) -> str:
    # Match FastAPI's polling response encoding exactly; ``default=str``
    # serializes datetimes with a space and caused transport-only drift.
    return f"event: {event_name}\ndata: {json.dumps(jsonable_encoder(payload))}\n\n"


async def _load_run_envelope(*, run_id: str, user_id: int) -> AgentRunStatusEnvelope:
    """Build a transport envelope without retaining a DB session across SSE waits."""
    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        run_service = FinnV2RunService(session)
        run = await gateway.get_run(run_id=run_id, user_id=user_id)
        return await run_service.envelope_from_run(run)


@router.post("/assistant/v2/runs", response_model=AgentRunStatusEnvelope)
async def create_finn_v2_run(
    request: AgentRunRequest,
    raw_request: Request,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    gateway: FinnV2GatewayService = Depends(get_gateway_service),
    run_service: FinnV2RunService = Depends(get_run_service),
):
    run_id = await gateway.run_foundation_now(
        user_id=int(current_user["id"]),
        request_payload=request.dict(),
        request_path=raw_request.url.path,
        request_id=getattr(raw_request.state, "trace_id", None),
        trace_id=getattr(raw_request.state, "trace_id", None),
    )
    run = await gateway.get_run(run_id=run_id, user_id=int(current_user["id"]))
    envelope = await run_service.envelope_from_run(run)
    # The creation response is the sole nonterminal transport that needs this
    # metadata. Bounded polling therefore does not add a contract query for
    # every progress update.
    runtime_contract = await FinnV2RuntimeContractRepository(db).get_for_run(run_id=run_id)
    if runtime_contract is None:
        raise HTTPException(status_code=500, detail="runtime_contract_missing_after_run_creation")
    envelope.runtime_trace = {
        "contract": {
            "contract_id": runtime_contract.contract_id,
            "contract_version": runtime_contract.contract_version,
            "revision": runtime_contract.revision,
            "run_id": run.id,
            "conversation_id": run.conversation_id,
        }
    }
    return envelope


@router.get("/assistant/v2/runs/{run_id}", response_model=AgentRunStatusEnvelope)
async def get_finn_v2_run(
    run_id: str,
    current_user: dict = Depends(get_current_user),
):
    return await _load_run_envelope(run_id=run_id, user_id=int(current_user["id"]))


@router.post("/assistant/v2/runs/{run_id}/cancel", response_model=AgentRunCancelResponse)
async def cancel_finn_v2_run(
    run_id: str,
    current_user: dict = Depends(get_current_user),
    gateway: FinnV2GatewayService = Depends(get_gateway_service),
    run_service: FinnV2RunService = Depends(get_run_service),
):
    run = await gateway.get_run(run_id=run_id, user_id=int(current_user["id"]))
    if is_terminal_status(run.status):
        return AgentRunCancelResponse(run=await run_service.envelope_from_run(run))
    try:
        await run_service.cancel_run(run_id=run_id, user_id=int(current_user["id"]))
    except RuntimeContractConflictError as exc:
        # A terminal worker result won after the first status read. Return the
        # authoritative terminal result as a successful idempotent response.
        if str(exc) != "runtime_contract_already_terminal":
            raise
        # The worker uses its own transaction. A fresh session avoids reusing
        # the request session's pre-race ORM snapshot.
        for _ in range(20):
            terminal = await _load_run_envelope(run_id=run_id, user_id=int(current_user["id"]))
            if is_terminal_status(terminal.status):
                return AgentRunCancelResponse(run=terminal)
            await asyncio.sleep(0.05)
        return AgentRunCancelResponse(run=terminal)
    refreshed = await gateway.get_run(run_id=run_id, user_id=int(current_user["id"]))
    return AgentRunCancelResponse(run=await run_service.envelope_from_run(refreshed))


@router.get("/assistant/v2/runs/{run_id}/stream")
async def stream_finn_v2_run(
    run_id: str,
    raw_request: Request,
    current_user: dict = Depends(get_current_user),
):
    async def event_generator() -> AsyncGenerator[str, None]:
        last_status = None
        while True:
            if await raw_request.is_disconnected():
                return

            envelope = await _load_run_envelope(run_id=run_id, user_id=int(current_user["id"]))
            if envelope.status != last_status:
                yield _sse(f"run.{envelope.status}", envelope.dict())
                last_status = envelope.status
            if is_terminal_status(envelope.status):
                return
            await asyncio.sleep(0.1)

    return StreamingResponse(
        event_generator(), media_type="text/event-stream", headers=_SSE_HEADERS,
    )
