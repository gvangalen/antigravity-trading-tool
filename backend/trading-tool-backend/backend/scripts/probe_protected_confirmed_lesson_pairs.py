"""One-shot, owner-bound QA proof for a confirmed BTC/USDT lesson.

The child and its manual Paper bot are permanently inactive. The synthetic
review has no ledger, order, fill or worker execution; it tests lesson reads,
not the closed-trade projection. A failed child remains disabled for an exact-
namespace audit and cleanup.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import uuid
from contextlib import contextmanager

from backend.scripts import probe_protected_score2_stale_paper as fixture


MARKER = "finn_confirmed_lesson_pair_qa_v1"
LESSON = "QA: bij BTC/USDT wacht ik op mijn eigen bevestiging."
NAMESPACE = re.compile(r"qa-([1-9][0-9]{5,15})-([1-9][0-9]*)-([0-9a-f]{8})-([0-9a-f]{8})\Z")
# This recovery exception is restricted to the one failed run whose fixture
# predates the diagnostic release. The current checkout SHA remains checked by
# the protected runner; only the persisted fixture identity uses this origin.
RECOVERY_FIXTURE_SHA_BY_RUN = {
    ("47200820958", "1"): (
        "cd1932c96527a4fc85ff853613c92443647d43dc",
        "44c680b4eec8efddccb60d46347c89344f4e869a8889f39c0772ba2d198e131c",
    ),
    ("47280150174", "1"): (
        "d1748295bb57c4be4422ac7bc5b608b0f2293f35",
        "b1fde07973b07a360de1a2a43f55eb41018219edb7611f07bbd54f875ab210ef",
    ),
}
FAILURES = frozenset({
    "lesson_pair_not_authorized", "lesson_pair_fixture_unsafe",
    "lesson_pair_market_missing", "lesson_pair_seed_failed",
    "lesson_pair_source_failed", "lesson_pair_usdt_failed",
    "lesson_pair_eur_failed", "lesson_pair_unexpected_action",
    "lesson_pair_transport_failed", "lesson_pair_cleanup_failed",
    "lesson_pair_runtime_failed",
})
TRADE_TABLES = (
    "exchange_keys", "bot_orders", "bot_executions", "bot_decisions",
    "bot_trade_plans", "bot_ledger", "finn_v2_proposals", "finn_v2_executions",
)
# The historical QA-owner FK migration notes these owner-bound tables may
# require explicit child-row cleanup before deleting a temporary user.
SIDE_TABLES = (
    "market_data_indicators", "macro_data", "technical_indicators",
    "market_indicator_rules", "macro_indicator_rules",
    "technical_indicator_rules", "system_logs", "daily_scores",
    "daily_reports", "finn_coach_feed_items", "user_indicator_configs",
)
SEED_STAGES = frozenset({
    "owner", "market", "child", "watchlist", "setup", "strategy",
    "bot", "review", "lesson", "commit",
})


class SeedFailure(RuntimeError):
    def __init__(self, stage: str):
        super().__init__("lesson_pair_seed_failed")
        self.stage = stage if stage in SEED_STAGES else "unknown"


class CleanupFailure(RuntimeError):
    def __init__(self, stage: str, sqlstate: str | None):
        super().__init__("lesson_pair_cleanup_failed")
        self.stage = stage if stage in {
            "target", "owner", "finn_trade_review_lessons", "finn_trade_reviews",
            "bot_configs", "strategies", "setups", "watchlists",
            "finn_coach_feed_items", "daily_scores", "user", "commit",
        } else "unknown"
        self.sqlstate_class = (sqlstate[:2] if isinstance(sqlstate, str)
                               and re.fullmatch(r"[0-9A-Z]{5}", sqlstate)
                               and sqlstate[:2] in {"23", "40", "42", "55"} else "other")


def _fixture_release_sha(namespace: str, current_release_sha: str, *, action: str) -> str:
    match = NAMESPACE.fullmatch(namespace)
    if not match or not re.fullmatch(r"[0-9a-f]{40}", current_release_sha):
        raise RuntimeError("lesson_pair_not_authorized")
    if action not in {"run", "audit", "cleanup"}:
        raise RuntimeError("lesson_pair_not_authorized")
    fixture_sha = current_release_sha
    origin = (RECOVERY_FIXTURE_SHA_BY_RUN.get((match.group(1), match.group(2)))
              if action != "run" else None)
    if origin is not None:
        if hashlib.sha256(namespace.encode("ascii")).hexdigest() != origin[1]:
            raise RuntimeError("lesson_pair_not_authorized")
        fixture_sha = origin[0]
    if match.group(3) != fixture_sha[:8]:
        raise RuntimeError("lesson_pair_not_authorized")
    return fixture_sha


def _authorized(namespace: str, release_sha: str, *, action: str) -> int:
    # This legacy fixture has no opening order, so it cannot prove the
    # historical trading pair required by the current product contract.
    # Keep exact-run audit and cleanup for existing quarantined fixtures.
    if action == "run":
        raise RuntimeError("lesson_pair_journey_retired")
    flag = "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY"
    _fixture_release_sha(namespace, release_sha, action=action)
    bound = os.getenv("FINN_QA_USER_ID", "")
    if (os.getenv(flag) != "1"
            or not bound.isdecimal() or int(bound) <= 0
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
            or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") != (action != "audit")):
        raise RuntimeError("lesson_pair_not_authorized")
    return int(bound)


@contextmanager
def _child_rollout(user_id: int):
    keys = ("FINN_TRADE_REVIEW_ROLLOUT", "FINN_TRADE_REVIEW_USER_IDS")
    prior = {key: os.environ.get(key) for key in keys}
    try:
        os.environ["FINN_TRADE_REVIEW_ROLLOUT"] = "allowlist"
        os.environ["FINN_TRADE_REVIEW_USER_IDS"] = str(user_id)
        yield
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _seed(namespace: str, release_sha: str, bound: int) -> tuple[int, int, int]:
    from backend.utils.auth_utils import hash_password

    conn = fixture._connection()
    stage = "owner"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR UPDATE", (bound,))
            owner = cur.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not True
                    or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("lesson_pair_fixture_unsafe")
            cur.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (bound,))
            if cur.fetchone()[0]:
                raise RuntimeError("lesson_pair_fixture_unsafe")
            markets = {}
            stage = "market"
            for quote in ("EUR", "USDT"):
                cur.execute("""SELECT id FROM trading_markets
                               WHERE asset_symbol='BTC' AND quote_currency=%s
                                 AND venue='BINANCE' AND is_active=TRUE""", (quote,))
                rows = cur.fetchall()
                if len(rows) != 1:
                    raise RuntimeError("lesson_pair_market_missing")
                markets[quote] = int(rows[0][0])
            stage = "child"
            cur.execute("""INSERT INTO users (email,password_hash,role,is_active,ai_preferences)
                           VALUES (%s,%s,'user',FALSE,%s::jsonb) RETURNING id""",
                        (f"lesson-pair-{namespace}@tradamind.example",
                         hash_password(secrets.token_urlsafe(48)),
                         json.dumps({"qa_fixture": MARKER, "qa_namespace": namespace,
                                     "qa_bound_owner": bound, "qa_release_sha": release_sha})))
            child = int(cur.fetchone()[0])
            stage = "watchlist"
            for quote in ("EUR", "USDT"):
                cur.execute("""INSERT INTO watchlists (user_id,symbol,market_id,created_at)
                               VALUES (%s,'BTC',%s,NOW())""", (child, markets[quote]))
            stage = "setup"
            cur.execute("""INSERT INTO setups
                           (user_id,name,symbol,market_id,timeframe,setup_type,dca_frequency,
                            min_benchmark_score,max_benchmark_score,created_at,last_validated)
                           VALUES (%s,%s,'BTC',%s,'1D','dca','daily',0,100,NOW(),NOW()) RETURNING id""",
                        (child, namespace, markets["USDT"]))
            setup_id = int(cur.fetchone()[0])
            stage = "strategy"
            cur.execute("""INSERT INTO strategies
                           (user_id,setup_id,name,symbol,market_id,timeframe,setup_type,
                            execution_mode,base_amount,decision_curve,data,created_at)
                           VALUES (%s,%s,%s,'BTC',%s,'1D','dca','custom',10,
                                   '{}'::jsonb,'{}'::jsonb,NOW()) RETURNING id""",
                        (child, setup_id, namespace, markets["USDT"]))
            strategy_id = int(cur.fetchone()[0])
            stage = "bot"
            cur.execute("""INSERT INTO bot_configs
                           (user_id,strategy_id,market_id,cadence,symbol,name,mode,is_live,
                            is_active,risk_profile,budget_total_eur,budget_daily_limit_eur,
                            budget_min_order_eur,budget_max_order_eur,max_asset_exposure_pct,
                            base_currency,paper_initial_cash_eur,created_at,updated_at)
                           VALUES (%s,%s,%s,'daily','BTC',%s,'manual',FALSE,FALSE,
                                   'balanced',10,10,1,10,100,'EUR',0,NOW(),NOW()) RETURNING id""",
                        (child, strategy_id, markets["USDT"], namespace))
            bot_id = int(cur.fetchone()[0])
            # Review IDs are synthetic and never linked to a trade or ledger row.
            stage = "review"
            cur.execute("""INSERT INTO finn_trade_reviews
                           (user_id,bot_id,symbol,base_currency,execution_environment,opening_ledger_id,
                            closing_ledger_id,entry_at,exit_at,entry_qty,entry_value_eur,
                            exit_value_eur,entry_price_eur,exit_price_eur,pnl_eur_before_fees,
                            fills,input_revision,analysis_status)
                           VALUES (%s,%s,'BTC','BTC','paper',%s,%s,NOW()-INTERVAL '1 day',
                                   NOW(),1,10,10,10,10,0,'[]'::jsonb,1,'ready') RETURNING id""",
                        (child, bot_id, -2 * child, -2 * child - 1))
            review_id = int(cur.fetchone()[0])
            stage = "lesson"
            cur.execute("""INSERT INTO finn_trade_review_lessons
                           (user_id,review_id,lesson_text,status,confirmed_at,evidence_revision,
                            source_message_id)
                           VALUES (%s,%s,%s,'active',NOW(),1,NULL)""",
                        (child, review_id, LESSON))
        stage = "commit"
        conn.commit()
        return child, bot_id, review_id
    except Exception as error:
        conn.rollback()
        if str(error) in {"lesson_pair_fixture_unsafe", "lesson_pair_market_missing"}:
            raise
        raise SeedFailure(stage) from None
    finally:
        conn.close()


def _target(namespace: str, release_sha: str, bound: int, *, conn=None) -> dict:
    owned_connection = conn is None
    conn = conn or fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id,role,is_active,ai_preferences FROM users
                           WHERE ai_preferences->>'qa_namespace'=%s FOR UPDATE""", (namespace,))
            rows = cur.fetchall()
            if len(rows) != 1:
                raise RuntimeError("lesson_pair_fixture_unsafe")
            child, role, active, prefs = rows[0]
            if (role != "user" or active is not False
                    or (prefs or {}).get("qa_fixture") != MARKER
                    or (prefs or {}).get("qa_bound_owner") != bound
                    or (prefs or {}).get("qa_release_sha") != release_sha):
                raise RuntimeError("lesson_pair_fixture_unsafe")
            cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s", (bound,))
            owner = cur.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not True
                    or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("lesson_pair_fixture_unsafe")
            counts = {}
            for table in TRADE_TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                counts[table] = int(cur.fetchone()[0])
            cur.execute("""SELECT s.id,s.name,s.symbol,m.quote_currency
                           FROM setups s JOIN trading_markets m ON m.id=s.market_id
                           WHERE s.user_id=%s""", (child,))
            setups = cur.fetchall()
            cur.execute("""SELECT t.id,t.setup_id,t.name,t.symbol,m.quote_currency
                           FROM strategies t JOIN trading_markets m ON m.id=t.market_id
                           WHERE t.user_id=%s""", (child,))
            strategies = cur.fetchall()
            cur.execute("""SELECT b.id,b.strategy_id,b.name,b.symbol,b.is_active,b.is_live,
                                  b.mode,b.paper_initial_cash_eur,m.quote_currency
                           FROM bot_configs b JOIN trading_markets m ON m.id=b.market_id
                           WHERE b.user_id=%s""", (child,))
            bots = cur.fetchall()
            cur.execute("""SELECT r.id,r.bot_id,r.symbol,r.execution_environment,
                                  r.input_revision,r.opening_ledger_id,r.closing_ledger_id
                           FROM finn_trade_reviews r WHERE r.user_id=%s""", (child,))
            reviews = cur.fetchall()
            cur.execute("""SELECT review_id,lesson_text,status,evidence_revision,
                                  source_message_id FROM finn_trade_review_lessons
                           WHERE user_id=%s""", (child,))
            lessons = cur.fetchall()
            cur.execute("""SELECT m.quote_currency FROM watchlists w
                           JOIN trading_markets m ON m.id=w.market_id
                           WHERE w.user_id=%s AND w.symbol='BTC' ORDER BY m.quote_currency""", (child,))
            watchlist = tuple(row[0] for row in cur.fetchall())
            cur.execute("SELECT COUNT(*) FROM watchlists WHERE user_id=%s", (child,))
            watchlist_count = int(cur.fetchone()[0])
            from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES
            cur.execute("SELECT status FROM finn_v2_runs WHERE user_id=%s", (child,))
            statuses = [row[0] for row in cur.fetchall()]
            safe = (
                not any(counts.values()) and len(setups) == len(strategies) == len(bots) == 1
                and setups[0][1:] == (namespace, "BTC", "USDT")
                and strategies[0][1:] == (setups[0][0], namespace, "BTC", "USDT")
                and bots[0][1:7] == (strategies[0][0], namespace, "BTC", False, False, "manual")
                and float(bots[0][7] or 0) == 0 and bots[0][8] == "USDT"
                and len(reviews) == len(lessons) == 1
                and reviews[0][1:5] == (bots[0][0], "BTC", "paper", 1)
                and reviews[0][5:] == (-2 * child, -2 * child - 1)
                and lessons[0] == (reviews[0][0], LESSON, "active", 1, None)
                and watchlist == ("EUR", "USDT") and watchlist_count == 2
                and len(statuses) <= 2 and all(status in TERMINAL_STATUSES for status in statuses)
            )
            return {"child": int(child), "bot": bots[0][0] if len(bots) == 1 else None,
                    "review": reviews[0][0] if len(reviews) == 1 else None,
                    "safe_to_cleanup": safe, "terminal_turns": len(statuses) <= 2
                    and all(status in TERMINAL_STATUSES for status in statuses),
                    "trade_rows_present": any(counts.values()), "run_count": min(len(statuses), 3)}
    finally:
        if owned_connection:
            conn.rollback()
            conn.close()


def _cleanup(namespace: str, release_sha: str, bound: int) -> None:
    conn = fixture._connection()
    stage = "target"
    try:
        target = _target(namespace, release_sha, bound, conn=conn)
        if not target["safe_to_cleanup"]:
            raise RuntimeError("lesson_pair_fixture_unsafe")
        with conn.cursor() as cur:
            stage = "owner"
            cur.execute("""SELECT id FROM users WHERE id=%s AND is_active=FALSE
                           AND ai_preferences->>'qa_namespace'=%s FOR UPDATE""",
                        (target["child"], namespace))
            if cur.fetchone() != (target["child"],):
                raise RuntimeError("lesson_pair_fixture_unsafe")
            for table in ("finn_coach_feed_items", "daily_scores",
                          "finn_trade_review_lessons", "finn_trade_reviews",
                          "bot_configs", "strategies", "setups", "watchlists"):
                stage = table
                cur.execute(f"DELETE FROM {table} WHERE user_id=%s", (target["child"],))
            stage = "user"
            cur.execute("DELETE FROM users WHERE id=%s AND is_active=FALSE", (target["child"],))
            if cur.rowcount != 1:
                raise RuntimeError("lesson_pair_cleanup_failed")
        stage = "commit"
        conn.commit()
    except Exception as error:
        conn.rollback()
        raise CleanupFailure(stage, getattr(error, "sqlstate", None) or
                             getattr(error, "pgcode", None)) from None
    finally:
        conn.close()


def _quarantine(namespace: str, child: int) -> None:
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE users SET is_active=FALSE,
                           ai_preferences=ai_preferences || '{"qa_lesson_quarantined":true}'::jsonb
                           WHERE id=%s AND ai_preferences->>'qa_namespace'=%s
                             AND ai_preferences->>'qa_fixture'=%s""", (child, namespace, MARKER))
            if cur.rowcount != 1:
                raise RuntimeError("lesson_pair_fixture_unsafe")
            cur.execute("UPDATE bot_configs SET is_active=FALSE WHERE user_id=%s", (child,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise RuntimeError("lesson_pair_cleanup_failed") from None
    finally:
        conn.close()


async def _turn(child: int, pair: str) -> dict:
    from backend.celery_task.finn_v2_task import _process_finn_v2_run
    from backend.infrastructure.database import async_session_factory
    from backend.schemas.finn_v2_schema import AgentRunRequest
    from backend.services.finn_v2_gateway_service import FinnV2GatewayService
    from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import (
        FinnV2RuntimeContractRepository,
    )

    message = (f"Wat vind je van {pair} op dit moment? Zijn er bevestigde actieve "
               f"tradelessen over {pair}? Lees alleen.")
    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        run = await gateway.create_run(
            user_id=child, request=AgentRunRequest(
                message=message, transport="chat",
                workspace_hints={"symbol": "BTC", "quote_currency": pair.split("/")[1]},
                client_context={"surface": "qa_confirmed_lesson_pairs"},
            ), request_path="/api/assistant/chat", request_id=f"qa-lesson-{uuid.uuid4().hex}",
        )
        run_id = run.id
        await session.commit()
    await asyncio.wait_for(
        _process_finn_v2_run(run_id=run_id, owner=f"qa-lesson:{uuid.uuid4().hex}"), timeout=90,
    )
    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        saved = await gateway.get_run(run_id=run_id, user_id=child)
        envelope = await gateway.run_service.envelope_from_run(saved)
        contract = await FinnV2RuntimeContractRepository(session).get_for_run(run_id=run_id)
        state = (contract.state_json or {}) if contract and contract.user_id == child else {}
        exchange = state.get("responses_exchange") or state.get("responses_progress") or {}
        trace = exchange.get("tool_trace") or []
        personal = next((item for item in reversed(trace) if isinstance(item, dict)
                         and item.get("name") == "get_personal_asset_outlook"), None)
        results = ((personal or {}).get("result") or {}).get("results") or []
        lessons = [item for item in results if isinstance(item, dict)
                   and item.get("scope") == "read_confirmed_lessons"]
        response = envelope.response
        return {"status": envelope.status, "text": response.content if response else "",
                "proposal": bool(response and (response.proposal_id or response.confirmation_required)),
                "execute_allowed": bool(envelope.policy and envelope.policy.execute_allowed),
                "personal_tool_seen": personal is not None,
                "personal_scope": ((personal or {}).get("result") or {}).get("personal_asset_scope"),
                "lesson_rows": lessons, "run_id": run_id}


def _turn_diagnostic(turn: dict, pair: str) -> dict:
    """Project only fixed categories; never return a lesson, answer, or identifier."""
    rows = turn.get("lesson_rows") or []
    lessons = ((rows[0].get("data") or {}).get("lessons") or []) if len(rows) == 1 else []
    scope = turn.get("personal_scope") or {}
    status = turn.get("status")
    read_status = rows[0].get("status") if len(rows) == 1 else None
    text = turn.get("text") or ""
    return {
        "terminal_status": status if status in {"completed", "clarification_required", "unavailable", "failed"} else "other",
        "personal_tool_seen": bool(turn.get("personal_tool_seen")),
        "exact_pair_scope": (scope.get("asset") == "BTC" and scope.get("pair") == pair
                             and scope.get("market_scope") == "exact"),
        "lesson_read_status": read_status if read_status in {"completed", "unavailable", "failed"} else "missing_or_other",
        "lesson_read_count": "one" if len(rows) == 1 else ("none" if not rows else "many"),
        "lesson_count": "one" if len(lessons) == 1 else ("none" if not lessons else "many"),
        "lesson_in_answer": LESSON in text,
        "eur_absence_in_answer": "geen tradeles die ik aan BTC/EUR kan koppelen" in text,
        "proposal_present": bool(turn.get("proposal")),
        "execute_allowed": bool(turn.get("execute_allowed")),
    }


def run(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha, action="run")
    from backend.infrastructure.database import engine
    from backend.scripts.probe_protected_paper_exit_reconciliation import _guard_live_exchange

    child = None
    passed = False
    fixture_state = "not_created"
    failure = None
    failure_stage = None
    checks = {}
    diagnostics = {}
    live_calls = []
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        with _guard_live_exchange() as captured_live_calls:
            live_calls = captured_live_calls
            child, _, review = _seed(namespace, release_sha, bound)
            fixture_state = "seeded"
            if not _target(namespace, release_sha, bound)["safe_to_cleanup"]:
                raise RuntimeError("lesson_pair_seed_failed")
            with _child_rollout(child):
                usdt = loop.run_until_complete(_turn(child, "BTC/USDT"))
                diagnostics["BTC/USDT"] = _turn_diagnostic(usdt, "BTC/USDT")
                eur = loop.run_until_complete(_turn(child, "BTC/EUR"))
                diagnostics["BTC/EUR"] = _turn_diagnostic(eur, "BTC/EUR")
            def source_ok(turn: dict, pair: str) -> bool:
                rows = turn["lesson_rows"]
                data = rows[0].get("data") if len(rows) == 1 else {}
                lessons = (data or {}).get("lessons") or []
                scope = turn["personal_scope"] or {}
                return (scope.get("asset") == "BTC" and scope.get("pair") == pair
                        and scope.get("market_scope") == "exact"
                        and len(rows) == 1 and rows[0].get("status") == "completed"
                        and len(lessons) == 1 and lessons[0].get("review_id") == review
                        and lessons[0].get("symbol") == "BTC"
                        and (lessons[0].get("confirmed_lesson") or {}).get("lesson_text") == LESSON)
            checks = {
                "owner_bound_source": source_ok(usdt, "BTC/USDT") and source_ok(eur, "BTC/EUR"),
                "usdt_lesson_shown": usdt["status"] == "completed" and LESSON in usdt["text"],
                "eur_pair_isolated": eur["status"] == "completed" and LESSON not in eur["text"]
                and "geen tradeles die ik aan BTC/EUR kan koppelen" in eur["text"],
                "no_action": not (usdt["proposal"] or eur["proposal"]
                                  or usdt["execute_allowed"] or eur["execute_allowed"]),
                "no_trade_rows": not _target(namespace, release_sha, bound)["trade_rows_present"]
                and not live_calls,
            }
            if not checks["owner_bound_source"]:
                raise RuntimeError("lesson_pair_source_failed")
            if not checks["usdt_lesson_shown"]:
                raise RuntimeError("lesson_pair_usdt_failed")
            if not checks["eur_pair_isolated"]:
                raise RuntimeError("lesson_pair_eur_failed")
            if not checks["no_action"] or not checks["no_trade_rows"]:
                raise RuntimeError("lesson_pair_unexpected_action")
            passed = True
    except Exception as error:
        failure = str(error) if str(error) in FAILURES else "lesson_pair_runtime_failed"
        if isinstance(error, SeedFailure):
            failure_stage = error.stage
            fixture_state = "seed_unverified"
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()
        asyncio.set_event_loop(None)
        if child is not None:
            try:
                if passed:
                    _cleanup(namespace, release_sha, bound)
                    fixture_state = "cleaned"
                else:
                    _quarantine(namespace, child)
                    fixture_state = "quarantined"
            except Exception:
                failure = "lesson_pair_cleanup_failed"
                fixture_state = "cleanup_failed"
                passed = False
    return {"result": "PASS" if passed else "FAIL", "checks": checks,
            "turn_diagnostics": diagnostics,
            "reason": failure, "failure_stage": failure_stage, "fixture_state": fixture_state,
            "recovery_namespace": namespace if fixture_state != "cleaned" else None,
            "live_calls": len(live_calls), "fixture_executions": 0, "fixture_confirmations": 0}


def _audit_lesson_read_reasons(child: int) -> list[str]:
    """Owner-bound, read-only projection of the two retained run trace reasons."""
    allowed = {"trade_review_disabled", "tool_timeout", "tool_internal_error",
               "tool_feature_disabled", "tool_readonly_violation",
               "tool_run_invalid_state", "tool_run_not_owned"}
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT c.state_json FROM finn_v2_runs r
                           JOIN finn_v2_runtime_contracts c
                             ON c.run_id=r.id AND c.user_id=r.user_id
                           WHERE r.user_id=%s AND c.user_id=%s
                             AND r.client_context_json->>'surface'='qa_confirmed_lesson_pairs'
                           ORDER BY r.created_at,r.id LIMIT 3""", (child, child))
            rows = cur.fetchall()
        if len(rows) != 2:
            return ["run_count_mismatch"]
        reasons = []
        for (state,) in rows:
            exchange = ((state or {}).get("responses_exchange") or
                        (state or {}).get("responses_progress") or {})
            trace = exchange.get("tool_trace") or []
            personal = next((item for item in reversed(trace) if isinstance(item, dict)
                             and item.get("name") == "get_personal_asset_outlook"), None)
            results = ((personal or {}).get("result") or {}).get("results") or []
            lesson = next((item for item in results if isinstance(item, dict)
                           and item.get("scope") == "read_confirmed_lessons"), None)
            reason = lesson.get("reason") if lesson else None
            reasons.append(reason if isinstance(reason, str) and reason in allowed
                           else "missing_or_other")
        return reasons
    finally:
        conn.rollback()
        conn.close()


def _audit_child_side_tables(child: int) -> list[str]:
    """Return only fixed table categories with owner-bound rows; no row values."""
    conn = fixture._connection()
    try:
        present = []
        with conn.cursor() as cur:
            for table in SIDE_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    continue
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                if int(cur.fetchone()[0]) > 0:
                    present.append(table)
        return present
    finally:
        conn.rollback()
        conn.close()


def audit_fixture(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha, action="audit")
    fixture_sha = _fixture_release_sha(namespace, release_sha, action="audit")
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s", (bound,))
            owner = cur.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not True
                    or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("lesson_pair_fixture_unsafe")
            cur.execute("""SELECT COUNT(*) FROM users
                           WHERE ai_preferences->>'qa_namespace'=%s
                              OR email=%s""", (namespace, f"lesson-pair-{namespace}@tradamind.example"))
            if cur.fetchone()[0] == 0:
                return {"fixture_state": "NO_RETAINED_FIXTURE", "safe_to_cleanup": False,
                        "terminal_turns": None, "trade_rows_present": False, "run_count": 0}
    finally:
        conn.rollback()
        conn.close()
    target = _target(namespace, fixture_sha, bound)
    state = "QUARANTINED_INACTIVE" if target["safe_to_cleanup"] else "RETAINED_UNVERIFIED"
    result = {"fixture_state": state, **{key: target[key] for key in (
        "safe_to_cleanup", "terminal_turns", "trade_rows_present", "run_count",
    )}}
    if target["safe_to_cleanup"]:
        result["lesson_read_reasons"] = _audit_lesson_read_reasons(target["child"])
        result["present_side_tables"] = _audit_child_side_tables(target["child"])
    return result


def cleanup_fixture(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha, action="cleanup")
    fixture_sha = _fixture_release_sha(namespace, release_sha, action="cleanup")
    try:
        _cleanup(namespace, fixture_sha, bound)
    except CleanupFailure as error:
        return {"result": "FAIL", "fixture_state": "CLEANUP_UNVERIFIED",
                "cleanup_stage": error.stage, "sqlstate_class": error.sqlstate_class}
    return {"result": "PASS", "fixture_state": "cleaned"}
