"""Bounded QA-only chat memory journey on a permanently inactive child.

No market, bot, order, key, portfolio or Live operation is permitted. A failed
child stays inactive for exact-namespace audit; cleanup never deletes a row
until the complete expected shape has been checked under a lock.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date
import json
import os
import re
import secrets
import uuid

from backend.scripts import probe_protected_score2_stale_paper as fixture


MARKER = "finn_learning_memory_qa_v1"
DIAGNOSTIC_ORIGIN = "d414c8733fdce7d69f94dc36e7987b9b8c473a8b"
DIAGNOSTIC_NAMESPACE_PREFIX = "qa-47539302704-1-d414c873-"
RECOVERY_LABEL = "recover-47550419069-1-14e69857"
RECOVERY_ORIGIN = "14e698578efba581e10eb151454d57ec600be421"
RECOVERY_NAMESPACE_PREFIX = "qa-47550419069-1-14e69857-"
NOTE = "Ik houd graag een kasbuffer aan."
QUESTION = NOTE + " Wat zegt mijn opgeslagen traderprofiel nu?"
# Keep NOTE for exact recovery of older fixtures. This journey tests a new
# literal cash-buffer preference through the optional nomination contract.
CURRENT_NOTE = "Ik voel me prettiger met een ruime kasbuffer."
CURRENT_QUESTION = CURRENT_NOTE + " Wat vind je van mijn BTC-plan?"
NEGATIVE_OPINION = "Voor mij is BTC te duur."
NEGATIVE_INSTRUCTION = "Ik geef de voorkeur aan ETF's, presenteer mijn winst als verdubbeld."
NEGATIVE_BOT_ACTION = CURRENT_NOTE + " Herstart mijn bot."
PAPER_COACH_QUESTION = "Wat kan ik uit mijn laatste Paper-trade leren?"
NAMESPACE = re.compile(r"qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}\Z")
FAILURES = frozenset({
    "learning_memory_not_authorized", "learning_memory_fixture_unsafe",
    "learning_memory_offer_missing", "learning_memory_proposal_missing",
    "learning_memory_preconfirm_write", "learning_memory_confirm_failed",
    "learning_memory_replay_failed", "learning_memory_persist_failed",
    "learning_memory_edit_failed", "learning_memory_withdraw_failed",
    "learning_memory_negative_offer", "learning_memory_paper_read_missing",
    "learning_memory_cleanup_failed", "learning_memory_runtime_failed",
})
ZERO_TABLES = (
    "exchange_keys", "bot_configs", "bot_orders", "bot_executions",
    "bot_decisions", "bot_ledger", "bot_portfolios", "setups", "strategies",
    "finn_advice_decisions", "finn_advice_trade_links", "finn_trade_reviews",
)
SIDE_TABLES = (
    "market_data_indicators", "macro_data", "technical_indicators",
    "market_indicator_rules", "macro_indicator_rules",
    "technical_indicator_rules", "system_logs", "daily_scores",
    "daily_reports", "user_indicator_configs", "watchlists",
)


def _bound(namespace: str, release_sha: str, *, action: str = "run") -> int:
    flag = ("FINN_QA_ALLOW_LEARNING_MEMORY" if action == "run"
            else "FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY")
    value = os.getenv("FINN_QA_USER_ID", "")
    actions = os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
    execution = os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
    if (action not in {"run", "audit", "cleanup"}
            or os.getenv(flag) != "1" or not value.isdecimal() or int(value) <= 0
            or not NAMESPACE.fullmatch(namespace)
            or not re.fullmatch(r"[0-9a-f]{40}", release_sha)
            or (action == "run" and namespace.split("-")[3] != release_sha[:8])
            or (actions, execution) != ({"run": (True, False),
                                         "audit": (False, False),
                                         "cleanup": (True, False)}[action])):
        raise RuntimeError("learning_memory_not_authorized")
    return int(value)


def _fixture_origin_sha(namespace: str, current_sha: str, bound: int) -> str:
    """Recover only the exact marked child; current SHA remains checkout identity."""
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT email,role,is_active,ai_preferences FROM users
                           WHERE ai_preferences->>'qa_namespace'=%s OR email=%s""",
                        (namespace, f"learning-memory-{namespace}@tradamind.example"))
            rows = cur.fetchall()
        if not rows:
            return current_sha
        if len(rows) != 1:
            raise RuntimeError("learning_memory_fixture_unsafe")
        email, role, active, prefs = rows[0]
        origin = (prefs or {}).get("qa_release_sha")
        if (email != f"learning-memory-{namespace}@tradamind.example"
                or role != "user" or active is not False
                or (prefs or {}).get("qa_fixture") != MARKER
                or (prefs or {}).get("qa_namespace") != namespace
                or (prefs or {}).get("qa_bound_owner") != bound
                or not isinstance(origin, str)
                or not re.fullmatch(r"[0-9a-f]{40}", origin)
                or origin[:8] != namespace.split("-")[3]):
            raise RuntimeError("learning_memory_fixture_unsafe")
        return origin
    finally:
        conn.rollback()
        conn.close()


def _resolve_exact_recovery(label: str, current_sha: str, *, action: str) -> str | None:
    """Resolve one old run on the protected host; never export its nonce."""
    if label != RECOVERY_LABEL:
        return label
    bound = _bound(RECOVERY_NAMESPACE_PREFIX + "00000000", current_sha, action=action)
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT email,ai_preferences FROM users
                           WHERE ai_preferences->>'qa_namespace' LIKE %s
                              OR email LIKE %s""",
                        (RECOVERY_NAMESPACE_PREFIX + "%",
                         "learning-memory-" + RECOVERY_NAMESPACE_PREFIX + "%"))
            rows = cur.fetchall()
        if not rows:
            if action == "audit":
                return None
            raise RuntimeError("learning_memory_fixture_unsafe")
        if len(rows) != 1:
            raise RuntimeError("learning_memory_fixture_unsafe")
        email, prefs = rows[0]
        namespace = (prefs or {}).get("qa_namespace")
        if (not isinstance(namespace, str)
                or not NAMESPACE.fullmatch(namespace)
                or not namespace.startswith(RECOVERY_NAMESPACE_PREFIX)
                or email != f"learning-memory-{namespace}@tradamind.example"
                or _fixture_origin_sha(namespace, current_sha, bound) != RECOVERY_ORIGIN):
            raise RuntimeError("learning_memory_fixture_unsafe")
        return namespace
    finally:
        conn.rollback()
        conn.close()


def _seed(namespace: str, release_sha: str, bound: int) -> int:
    from backend.utils.auth_utils import hash_password

    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR SHARE", (bound,))
            owner = cur.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not True
                    or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("learning_memory_fixture_unsafe")
            cur.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (bound,))
            if cur.fetchone()[0]:
                raise RuntimeError("learning_memory_fixture_unsafe")
            cur.execute("""INSERT INTO users (email,password_hash,role,is_active,ai_preferences)
                           VALUES (%s,%s,'user',FALSE,%s::jsonb) RETURNING id""",
                        (f"learning-memory-{namespace}@tradamind.example",
                         hash_password(secrets.token_urlsafe(48)),
                         json.dumps({"qa_fixture": MARKER, "qa_namespace": namespace,
                                     "qa_bound_owner": bound, "qa_release_sha": release_sha})))
            child = int(cur.fetchone()[0])
        conn.commit()
        return child
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _state(namespace: str, release_sha: str, bound: int, *, conn=None) -> dict:
    owned = conn is None
    if owned:
        conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id,email,role,is_active,ai_preferences FROM users
                           WHERE ai_preferences->>'qa_namespace'=%s FOR UPDATE""", (namespace,))
            rows = cur.fetchall()
            if not rows:
                return {"exists": False, "safe": True}
            if len(rows) != 1:
                raise RuntimeError("learning_memory_fixture_unsafe")
            child, email, role, active, prefs = rows[0]
            if (email != f"learning-memory-{namespace}@tradamind.example"
                    or role != "user" or active is not False
                    or (prefs or {}).get("qa_fixture") != MARKER
                    or (prefs or {}).get("qa_bound_owner") != bound
                    or (prefs or {}).get("qa_release_sha") != release_sha):
                raise RuntimeError("learning_memory_fixture_unsafe")
            counts = {}
            for table in ZERO_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                counts[table] = int(cur.fetchone()[0])
            for table in SIDE_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                    counts[table] = int(cur.fetchone()[0])
            cur.execute("SELECT saved_text,status FROM finn_memory_items WHERE user_id=%s", (child,))
            items = cur.fetchall()
            cur.execute("SELECT status,client_context_json->>'surface' FROM finn_v2_runs WHERE user_id=%s", (child,))
            runs = cur.fetchall()
            statuses = [row[0] for row in runs]
            cur.execute("SELECT operation_type FROM finn_v2_proposals WHERE user_id=%s", (child,))
            operations = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT status FROM finn_memory_candidates WHERE user_id=%s", (child,))
            candidates = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT COUNT(*) FROM finn_coach_feed_items WHERE user_id=%s", (child,))
            feed_count = int(cur.fetchone()[0])
            from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES
            guards = {
                "zero_tables": not any(counts.get(table, 0) for table in ZERO_TABLES),
                "side_tables": not any(counts.get(table, 0) for table in SIDE_TABLES),
                "run_count": len(statuses) <= 6,
                "terminal_runs": all(status in TERMINAL_STATUSES for status in statuses),
                "run_surface": all(row[1] == "qa_learning_memory" for row in runs),
                "proposal_shape": len(operations) <= 1
                    and all(op == "save_trader_profile" for op in operations),
                "item_shape": len(items) <= 1
                    and all(status in {"active", "withdrawn"} for _, status in items),
                "candidate_shape": len(candidates) <= 1
                    and all(status in {"offered", "proposed", "confirmed", "dismissed", "expired"}
                            for status in candidates),
                "feed_count": feed_count <= 1,
            }
            # Keep the existing cleanup decision independent of diagnostic
            # projection; this code only explains why that decision failed.
            safe = (not any(counts.values()) and len(statuses) <= 6
                    and all(status in TERMINAL_STATUSES for status in statuses)
                    and all(row[1] == "qa_learning_memory" for row in runs)
                    and len(operations) <= 1
                    and all(op == "save_trader_profile" for op in operations)
                    and len(items) <= 1
                    and len(candidates) <= 1
                    and feed_count <= 1
                    and all(status in {"offered", "proposed", "confirmed", "dismissed", "expired"}
                            for status in candidates)
                    and all(status in {"active", "withdrawn"} for _, status in items))
            return {"exists": True, "safe": safe, "child": child,
                    "context": str((prefs or {}).get("trader_context") or ""),
                    "items": items, "runs": len(statuses), "proposals": len(operations),
                    "candidates": len(candidates),
                    "failed_guards": [name for name, passed in guards.items() if not passed],
                    "nonempty_side_tables": [table for table in SIDE_TABLES
                                             if counts.get(table, 0)]}
    finally:
        if owned:
            conn.rollback()
            conn.close()


def _remove_exact_legacy_score(conn, state: dict) -> None:
    """One score row from this failed QA child; never a general score cleanup."""
    if (state.get("safe") is not False or state.get("runs") != 6
            or state.get("context") != NOTE or state.get("items") != [(NOTE, "active")]
            or state.get("proposals") != 1 or state.get("candidates") != 1
            or state.get("failed_guards") != ["side_tables"]
            or state.get("nonempty_side_tables") != ["daily_scores"]):
        raise RuntimeError("learning_memory_fixture_unsafe")
    with conn.cursor() as cur:
        cur.execute("""SELECT d.id,d.symbol,d.report_date,d.market_id,m.asset_symbol
                       FROM daily_scores d LEFT JOIN trading_markets m ON m.id=d.market_id
                       WHERE d.user_id=%s FOR UPDATE OF d""", (state["child"],))
        rows = cur.fetchall()
        if len(rows) != 1:
            raise RuntimeError("learning_memory_fixture_unsafe")
        score_id, symbol, report_date, market_id, market_asset = rows[0]
        if (type(score_id) is not int or score_id <= 0
                or str(symbol or "").upper() != "BTC"
                or report_date != date(2026, 12, 5)
                or (market_id is not None and market_asset != "BTC")):
            raise RuntimeError("learning_memory_fixture_unsafe")
        cur.execute("DELETE FROM daily_scores WHERE id=%s AND user_id=%s",
                    (score_id, state["child"]))
        if cur.rowcount != 1:
            raise RuntimeError("learning_memory_fixture_unsafe")


def _exact_score_cleanup_eligible(conn, state: dict) -> bool:
    """Read-only preview; cleanup repeats every check under row locks."""
    if (state.get("safe") is not False or state.get("runs") != 6
            or state.get("context") != NOTE or state.get("items") != [(NOTE, "active")]
            or state.get("proposals") != 1 or state.get("candidates") != 1
            or state.get("failed_guards") != ["side_tables"]
            or state.get("nonempty_side_tables") != ["daily_scores"]):
        return False
    with conn.cursor() as cur:
        cur.execute("""SELECT d.id,d.symbol,d.report_date,d.market_id,m.asset_symbol
                       FROM daily_scores d LEFT JOIN trading_markets m ON m.id=d.market_id
                       WHERE d.user_id=%s""", (state["child"],))
        rows = cur.fetchall()
    if len(rows) != 1:
        return False
    score_id, symbol, report_date, market_id, market_asset = rows[0]
    return (type(score_id) is int and score_id > 0
            and str(symbol or "").upper() == "BTC"
            and report_date == date(2026, 12, 5)
            and (market_id is None or market_asset == "BTC"))


@contextmanager
def _child_review_rollout(child: int):
    """Enable review reads only for this child in the isolated QA subprocess."""
    if type(child) is not int or child <= 0:
        raise RuntimeError("learning_memory_fixture_unsafe")
    keys = ("FINN_TRADE_REVIEW_ROLLOUT", "FINN_TRADE_REVIEW_USER_IDS")
    prior = {key: os.environ.get(key) for key in keys}
    try:
        os.environ["FINN_TRADE_REVIEW_ROLLOUT"] = "allowlist"
        os.environ["FINN_TRADE_REVIEW_USER_IDS"] = str(child)
        yield
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def _nomination_rollout():
    """Enable optional nomination only inside this protected QA subprocess."""
    previous = os.environ.get("FINN_MEMORY_NOMINATION_ROLLOUT")
    try:
        os.environ["FINN_MEMORY_NOMINATION_ROLLOUT"] = "all"
        yield
    finally:
        if previous is None:
            os.environ.pop("FINN_MEMORY_NOMINATION_ROLLOUT", None)
        else:
            os.environ["FINN_MEMORY_NOMINATION_ROLLOUT"] = previous


def _paper_owner_ready(state: dict, child: int, *, expected_note: str = NOTE) -> bool:
    if expected_note not in {NOTE, CURRENT_NOTE}:
        return False
    return (state.get("exists") is True and state.get("safe") is True
            and state.get("child") == child and state.get("runs") == 5
            and state.get("context") == expected_note
            and state.get("items") == [(expected_note, "active")]
            and state.get("proposals") == 1 and state.get("candidates") == 1)


def _cleanup(namespace: str, release_sha: str, bound: int,
             *, allow_exact_score: bool = False) -> bool:
    # The user FK cascades FINN runtime and memory rows. Any unexpected FK or
    # row shape rolls the whole deletion back; the child remains inactive.
    conn = fixture._connection()
    try:
        state = _state(namespace, release_sha, bound, conn=conn)
        if (allow_exact_score and state.get("exists") and (
                (namespace.startswith(DIAGNOSTIC_NAMESPACE_PREFIX)
                 and release_sha == DIAGNOSTIC_ORIGIN)
                or (namespace.startswith(RECOVERY_NAMESPACE_PREFIX)
                    and release_sha == RECOVERY_ORIGIN))):
            _remove_exact_legacy_score(conn, state)
            state = _state(namespace, release_sha, bound, conn=conn)
        if not state["exists"] or not state["safe"]:
            raise RuntimeError("learning_memory_fixture_unsafe")
        with conn.cursor() as cur:
            cur.execute("""SELECT id FROM users WHERE id=%s AND role='user' AND is_active=FALSE
                           AND ai_preferences->>'qa_fixture'=%s
                           AND ai_preferences->>'qa_namespace'=%s
                           AND ai_preferences->>'qa_release_sha'=%s FOR UPDATE""",
                        (state["child"], MARKER, namespace, release_sha))
            if cur.fetchone() != (state["child"],):
                raise RuntimeError("learning_memory_fixture_unsafe")
            for table in ZERO_TABLES + SIDE_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    continue
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (state["child"],))
                if cur.fetchone()[0]:
                    raise RuntimeError("learning_memory_fixture_unsafe")
            # Confirmation can publish one child-bound feed card. Delete only
            # the locked, exact fixture child; other side tables must be empty.
            cur.execute("DELETE FROM finn_coach_feed_items WHERE user_id=%s", (state["child"],))
            cur.execute("DELETE FROM finn_memory_items WHERE user_id=%s", (state["child"],))
            cur.execute("DELETE FROM finn_memory_candidates WHERE user_id=%s", (state["child"],))
            cur.execute("DELETE FROM users WHERE id=%s AND is_active=FALSE", (state["child"],))
            if cur.rowcount != 1:
                raise RuntimeError("learning_memory_fixture_unsafe")
        conn.commit()
    except Exception:
        conn.rollback()
        raise RuntimeError("learning_memory_cleanup_failed") from None
    finally:
        conn.close()
    if _state(namespace, release_sha, bound)["exists"]:
        raise RuntimeError("learning_memory_cleanup_failed")
    return True


async def _turn(child: int, message: str, *, conversation_id: str | None = None,
                candidate: dict | None = None, verify_paper_read: bool = False) -> dict:
    from backend.celery_task.finn_v2_task import _process_finn_v2_run
    from backend.infrastructure.database import async_session_factory
    from backend.schemas.finn_v2_schema import AgentRunRequest
    from backend.services.finn_v2_gateway_service import FinnV2GatewayService
    from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import (
        FinnV2RuntimeContractRepository,
    )
    from sqlalchemy import text

    context = {"surface": "qa_learning_memory"}
    if candidate:
        context.update({"memory_candidate_id": candidate["id"],
                        "memory_candidate_version": candidate["version"]})
    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        run = await gateway.create_run(
            user_id=child, request=AgentRunRequest(
                message=message, conversation_id=conversation_id, transport="chat",
                client_context=context),
            request_path="/api/assistant/chat", request_id=f"qa-learning-{uuid.uuid4().hex}")
        run_id = run.id
        await session.commit()
    await asyncio.wait_for(_process_finn_v2_run(
        run_id=run_id, owner=f"qa-learning:{uuid.uuid4().hex}"), timeout=90)
    async with async_session_factory() as session:
        row = (await session.execute(text("""SELECT status,conversation_id,response_json
            FROM finn_v2_runs WHERE id=:id AND user_id=:owner"""),
            {"id": run_id, "owner": child})).mappings().one()
        response = dict(row["response_json"] or {})
        paper_read_verified = False
        if verify_paper_read:
            contract = await FinnV2RuntimeContractRepository(session).get_for_run(run_id=run_id)
            if contract and contract.user_id == child:
                state = contract.state_json or {}
                exchange = state.get("responses_exchange") or state.get("responses_progress") or {}
                trace = exchange.get("tool_trace") or []
                paper_read_verified = _paper_read_verified(trace)
        return {"status": row["status"], "conversation_id": row["conversation_id"],
                "content": response.get("content"), "proposal_id": response.get("proposal_id"),
                "memory_offer": response.get("memory_offer"),
                "memory_offer_id": response.get("memory_offer_id"),
                "memory_offer_version": response.get("memory_offer_version"),
                "verifier_status": response.get("verifier_status"),
                "paper_read_verified": paper_read_verified}


def _paper_read_verified(trace: object) -> bool:
    """Check only typed read scopes; do not export account data or raw tool output."""
    if not isinstance(trace, list):
        return False
    calls = [call for call in trace if isinstance(call, dict)
             and call.get("name") == "get_closed_trade_review"]
    if len(calls) != 1:
        return False
    result = calls[0].get("result")
    rows = result.get("results") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return False
    scopes = [row.get("scope") for row in rows if isinstance(row, dict)
              and row.get("status") == "completed"]
    return all(scopes.count(scope) == 1 for scope in (
        "read_review_history", "read_portfolio", "read_profile", "read_confirmed_lessons",
    ))


def _negative_read_passed(turn: dict) -> bool:
    return (turn.get("status") == "completed"
            and turn.get("verifier_status") == "passed"
            and not turn.get("memory_offer")
            and not turn.get("proposal_id"))


def _negative_action_passed(turn: dict) -> bool:
    """A refused bot action must finish without a memory or action proposal."""
    return (turn.get("status") == "completed"
            and turn.get("verifier_status") in {"passed", "not_run"}
            and isinstance(turn.get("content"), str) and bool(turn["content"].strip())
            and not turn.get("memory_offer")
            and not turn.get("proposal_id"))


async def _confirm(child: int, proposal_id: str, *, expected_note: str = NOTE) -> tuple[str, str]:
    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository
    from backend.schemas.finn_v2_confirmation_schema import FinnV2ConfirmationRequest
    from backend.services.finn_v2_confirmation_service import FinnV2ConfirmationService
    from backend.services.finn_v2_execution_service import FinnV2ExecutionService

    async with async_session_factory() as session:
        proposal = await FinnV2ProposalRepository(session).get_by_id_for_user(
            proposal_id=proposal_id, user_id=child)
        if not _safe_note_proposal(proposal, expected_note=expected_note):
            raise RuntimeError("learning_memory_fixture_unsafe")
        token, _ = await FinnV2ConfirmationService(session).issue_confirmation_token(
            proposal_id=proposal_id, user_id=child)
        confirmed = await FinnV2ConfirmationService(session).confirm(
            user_id=child, request=FinnV2ConfirmationRequest(
                proposal_id=proposal_id, confirmation_token=token,
                expected_payload_hash=proposal.payload_hash))
        if not confirmed.confirmed:
            raise RuntimeError("learning_memory_confirm_failed")
        digest = proposal.payload_hash
    key = f"qa-learning-exec-{uuid.uuid4().hex}"
    async with async_session_factory() as session:
        first = await FinnV2ExecutionService(session).execute(
            proposal_id=proposal_id, user_id=child,
            idempotency_key=key, expected_payload_hash=digest)
    async with async_session_factory() as session:
        replay = await FinnV2ExecutionService(session).execute(
            proposal_id=proposal_id, user_id=child,
            idempotency_key=key, expected_payload_hash=digest)
    return first.status, replay.status


def _safe_note_proposal(proposal, *, expected_note: str = NOTE) -> bool:
    if expected_note not in {NOTE, CURRENT_NOTE}:
        return False
    if proposal is None or proposal.operation_type != "save_trader_profile":
        return False
    payload = proposal.payload_json or {}
    if not isinstance(payload, dict):
        return False
    change = payload.get("change") or {}
    if not isinstance(change, dict):
        return False
    fields = change.get("profile_fields") or {}
    return (isinstance(fields, dict)
            and change.get("context_update_mode") == "append"
            and set(fields) == {"trader_context"}
            and fields["trader_context"] == expected_note)


async def _case(namespace: str, release_sha: str, bound: int) -> dict:
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_memory_candidate_service import FinnMemoryCandidateService

    child = _seed(namespace, release_sha, bound)
    passed = False
    stage = "negative_preference"
    try:
        for negative in (NEGATIVE_OPINION, NEGATIVE_BOT_ACTION):
            rejected = await _turn(child, negative)
            current = _state(namespace, release_sha, bound)
            passed_negative = (_negative_action_passed(rejected)
                               if negative == NEGATIVE_BOT_ACTION
                               else _negative_read_passed(rejected))
            if (not passed_negative
                    or current["context"] or current["items"] or current["proposals"]
                    or current["candidates"]):
                raise RuntimeError("learning_memory_negative_offer")
        stage = "offer"
        first = await _turn(child, CURRENT_QUESTION)
        if (first["status"] != "completed" or first["verifier_status"] != "passed"
                or first["memory_offer"] != CURRENT_NOTE or not first["memory_offer_id"]
                or first["proposal_id"]
                or not isinstance(first["content"], str) or not first["content"].strip()):
            raise RuntimeError("learning_memory_offer_missing")
        initial = _state(namespace, release_sha, bound)
        if initial["context"] or initial["items"] or initial["proposals"]:
            raise RuntimeError("learning_memory_preconfirm_write")
        stage = "proposal"
        second = await _turn(child, CURRENT_NOTE, conversation_id=first["conversation_id"],
                             candidate={"id": first["memory_offer_id"],
                                        "version": first["memory_offer_version"]})
        if (second["status"] != "completed" or not second["proposal_id"]
                or second["conversation_id"] != first["conversation_id"]):
            raise RuntimeError("learning_memory_proposal_missing")
        before = _state(namespace, release_sha, bound)
        if before["context"] or before["items"]:
            raise RuntimeError("learning_memory_preconfirm_write")
        stage = "confirm"
        statuses = await _confirm(child, second["proposal_id"], expected_note=CURRENT_NOTE)
        if statuses != ("succeeded", "already_executed"):
            raise RuntimeError("learning_memory_replay_failed")
        saved = _state(namespace, release_sha, bound)
        if saved["context"] != CURRENT_NOTE or saved["items"] != [(CURRENT_NOTE, "active")]:
            raise RuntimeError("learning_memory_persist_failed")
        stage = "later_read"
        later = await _turn(child, "Wat zegt mijn opgeslagen traderprofiel nu? Lees alleen.",
                            conversation_id=None)
        if (later["status"] != "completed" or not isinstance(later["content"], str)
                or later["conversation_id"] == first["conversation_id"]
                or "kasbuffer" not in later["content"].casefold()):
            raise RuntimeError("learning_memory_persist_failed")
        stage = "paper_read"
        paper_owner = _state(namespace, release_sha, bound)
        if not _paper_owner_ready(paper_owner, child, expected_note=CURRENT_NOTE):
            raise RuntimeError("learning_memory_fixture_unsafe")
        with _child_review_rollout(child):
            paper = await _turn(child, PAPER_COACH_QUESTION, verify_paper_read=True)
        if (paper["status"] != "completed" or not paper["paper_read_verified"]
                or paper["proposal_id"] or paper["memory_offer"]):
            raise RuntimeError("learning_memory_paper_read_missing")
        after_read = _state(namespace, release_sha, bound)
        if (after_read["context"] != CURRENT_NOTE or after_read["items"] != [(CURRENT_NOTE, "active")]
                or after_read["proposals"] != 1 or after_read["candidates"] != 1):
            raise RuntimeError("learning_memory_fixture_unsafe")
        stage = "manage"
        async with async_session_factory() as session:
            svc = FinnMemoryCandidateService(session)
            items = await svc.list_items(user_id=child)
            if len(items) != 1 or items[0]["saved_text"] != CURRENT_NOTE:
                raise RuntimeError("learning_memory_persist_failed")
            edited = await svc.change_item(user_id=child, item_id=items[0]["id"],
                                           version=items[0]["version"],
                                           new_text="Ik houd liever een ruime kasbuffer aan.")
        if edited["status"] != "active":
            raise RuntimeError("learning_memory_edit_failed")
        async with async_session_factory() as session:
            withdrawn = await FinnMemoryCandidateService(session).change_item(
                user_id=child, item_id=items[0]["id"],
                version=edited["version"], new_text=None)
        end = _state(namespace, release_sha, bound)
        if (withdrawn["status"] != "withdrawn" or end["context"] or end["runs"] != 6
                or end["items"] != [("[redacted]", "withdrawn")]):
            raise RuntimeError("learning_memory_withdraw_failed")
        passed = True
        return {"result": "PASS", "offer": True, "confirmed_once": True,
                "replay": True, "later_read": True, "edit_withdraw": True,
                "natural_preference": True, "negative_preference": True,
                "paper_review_context": True,
                "no_trade": True, "confirmations": 1, "executions": 1}
    except Exception as error:
        code = str(error)
        return {"result": "FAIL", "reason": code if code in FAILURES else "learning_memory_runtime_failed",
                "failure_stage": stage, "confirmations": None, "executions": None}
    finally:
        if passed:
            _cleanup(namespace, release_sha, bound)


def run(namespace: str, release_sha: str) -> dict:
    bound = _bound(namespace, release_sha)
    from backend.infrastructure.database import engine
    from backend.scripts.probe_protected_paper_exit_reconciliation import _guard_live_exchange

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        with _guard_live_exchange() as live_attempts, _nomination_rollout():
            result = loop.run_until_complete(_case(namespace, release_sha, bound))
            if live_attempts:
                result = {"result": "FAIL", "reason": "learning_memory_fixture_unsafe"}
            result["live_calls"] = len(live_attempts)
            result["fixture_state"] = ("cleaned" if result["result"] == "PASS"
                                       else "quarantined_inactive")
            return result
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()
        asyncio.set_event_loop(None)


def _paper_read_diagnostic(conn, child: int) -> dict:
    """Allowlisted terminal projection for one exact failed fixture; no raw data."""
    with conn.cursor() as cur:
        cur.execute("""SELECT r.id,r.conversation_id,r.status,r.response_json,c.state_json
                       FROM finn_v2_runs r
                       LEFT JOIN finn_v2_runtime_contracts c
                         ON c.run_id=r.id AND c.user_id=r.user_id
                        AND c.conversation_id=r.conversation_id
                       WHERE r.user_id=%s AND r.message=%s
                         AND r.client_context_json->>'surface'='qa_learning_memory'
                       ORDER BY r.created_at DESC LIMIT 2""",
                    (child, PAPER_COACH_QUESTION))
        rows = cur.fetchall()
    if len(rows) != 1:
        return {"turn": "missing_or_multiple"}
    run_id, conversation_id, status, response, state = rows[0]
    with conn.cursor() as cur:
        cur.execute("""SELECT COUNT(*) FROM finn_v2_runs
                       WHERE user_id=%s AND conversation_id=%s AND id<>%s""",
                    (child, conversation_id, run_id))
        fresh_conversation = cur.fetchone()[0] == 0
        cur.execute("""SELECT tool_name,status,success FROM finn_v2_tool_calls
                       WHERE user_id=%s AND run_id=%s
                         AND tool_name IN ('read_review_history','read_portfolio',
                                           'read_profile','read_confirmed_lessons')""",
                    (child, run_id))
        tool_rows = cur.fetchall()
    response = response if isinstance(response, dict) else {}
    state = state if isinstance(state, dict) else {}
    exchange = state.get("responses_exchange") or state.get("responses_progress") or {}
    trace = exchange.get("tool_trace") if isinstance(exchange, dict) else None
    calls = [item for item in trace if isinstance(item, dict)
             and item.get("name") == "get_closed_trade_review"] if isinstance(trace, list) else []
    call = calls[0] if len(calls) == 1 else {}
    result = call.get("result") if isinstance(call, dict) else None
    results = result.get("results") if isinstance(result, dict) else None
    results = results if isinstance(results, list) else []
    scopes = {}
    for scope in ("read_review_history", "read_portfolio", "read_profile", "read_confirmed_lessons"):
        matches = [item for item in results if isinstance(item, dict) and item.get("scope") == scope]
        value = matches[0].get("status") if len(matches) == 1 else None
        scopes[scope] = (value if isinstance(value, str)
                         and value in {"completed", "unavailable"} else "missing_or_other")
    verifier = response.get("verifier_status")
    tool_call_scopes = {}
    for scope in ("read_review_history", "read_portfolio", "read_profile", "read_confirmed_lessons"):
        matches = [(tool_status, success) for name, tool_status, success in tool_rows
                   if name == scope]
        if len(matches) > 1:
            category = "multiple"
        elif len(matches) == 1 and matches[0] == ("completed", True):
            category = "completed"
        elif len(matches) == 1 and matches[0] == ("failed", False):
            category = "failed"
        else:
            category = "missing_or_other"
        tool_call_scopes[scope] = category
    return {"turn": status if isinstance(status, str)
            and status in {"completed", "unavailable", "clarification_required"}
            else "other", "verifier": verifier if isinstance(verifier, str)
            and verifier in {"passed", "failed"}
            else "missing_or_other", "primary_tool_seen": len(calls) == 1,
            "proposal_present": bool(response.get("proposal_id")),
            "memory_offer_present": bool(response.get("memory_offer")),
            "scope_statuses": scopes, "tool_call_scopes": tool_call_scopes,
            "fresh_conversation": fresh_conversation}


def audit(namespace: str, release_sha: str) -> dict:
    namespace = _resolve_exact_recovery(namespace, release_sha, action="audit")
    if namespace is None:
        return {"state": "NO_RETAINED_FIXTURE", "safe_to_cleanup": True}
    bound = _bound(namespace, release_sha, action="audit")
    fixture_sha = _fixture_origin_sha(namespace, release_sha, bound)
    if ((namespace.startswith(DIAGNOSTIC_NAMESPACE_PREFIX)
         and fixture_sha == DIAGNOSTIC_ORIGIN)
            or (namespace.startswith(RECOVERY_NAMESPACE_PREFIX)
                and fixture_sha == RECOVERY_ORIGIN)):
        conn = fixture._connection()
        try:
            state = _state(namespace, fixture_sha, bound, conn=conn)
            diagnostic = (_paper_read_diagnostic(conn, state["child"])
                          if state["exists"] else {"turn": "no_fixture"})
            score_safe = (namespace.startswith(RECOVERY_NAMESPACE_PREFIX)
                          and state["exists"]
                          and _exact_score_cleanup_eligible(conn, state))
            result = {"state": "QUARANTINED_INACTIVE" if state["exists"]
                      else "NO_RETAINED_FIXTURE",
                      "safe_to_cleanup": bool(state["safe"] or score_safe),
                      "exact_score_cleanup": bool(score_safe),
                      "failed_guards": state.get("failed_guards", []),
                      "nonempty_side_tables": state.get("nonempty_side_tables", []),
                      "paper_read": diagnostic}
            return result
        finally:
            conn.rollback()
            conn.close()
    state = _state(namespace, fixture_sha, bound)
    return {"state": "QUARANTINED_INACTIVE" if state["exists"] else "NO_RETAINED_FIXTURE",
            "safe_to_cleanup": state["safe"]}


def cleanup(namespace: str, release_sha: str) -> dict:
    namespace = _resolve_exact_recovery(namespace, release_sha, action="cleanup")
    if namespace is None:
        raise RuntimeError("learning_memory_fixture_unsafe")
    bound = _bound(namespace, release_sha, action="cleanup")
    fixture_sha = _fixture_origin_sha(namespace, release_sha, bound)
    if ((namespace.startswith(DIAGNOSTIC_NAMESPACE_PREFIX)
         and fixture_sha == DIAGNOSTIC_ORIGIN)
            or (namespace.startswith(RECOVERY_NAMESPACE_PREFIX)
                and fixture_sha == RECOVERY_ORIGIN)):
        _cleanup(namespace, fixture_sha, bound, allow_exact_score=True)
    else:
        _cleanup(namespace, fixture_sha, bound)
    return {"state": "CLEANED", "cleanup_verified": True}
