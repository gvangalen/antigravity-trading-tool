"""Read-only selected plan-feed QA on one inactive, owner-bound child.

The child has two saved BTC setups and no credential, order or trade. Feed
cards are synthetic notifications; current plan facts are read by FINN from
the child's saved setups, never from a normal account.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from backend.scripts import probe_protected_coach_feed as coach_probe
from backend.scripts import probe_protected_score2_stale_paper as fixture


FAILURES = frozenset({
    "plan_feed_not_authorized", "plan_feed_owner_unsafe", "plan_feed_market_missing",
    "plan_feed_seed_failed", "plan_feed_card_failed", "plan_feed_discuss_failed",
    "plan_feed_pair_leak", "plan_feed_unexpected_action", "plan_feed_cleanup_failed",
    "plan_feed_quarantine_failed", "plan_feed_runtime_failed",
})
MARKER = "finn_plan_review_qa_v1"
NAMES = {"USDT": "QA BTC USDT plan", "EUR": "QA BTC EUR plan"}
PLAN_READ_TOOLS = frozenset({
    "get_active_asset_context", "get_active_plan_and_strategy",
    "get_closed_trade_review", "get_current_asset_scores",
    "get_current_technical_snapshot", "get_decision_history",
    "get_forward_returns", "get_indicator_snapshot", "get_linked_strategies",
    "get_market_snapshot", "get_my_profile_and_risk_style",
    "get_personal_asset_outlook", "get_personal_coaching_context",
    "get_portfolio_and_exposure", "get_profile_portfolio_and_bots",
    "get_saved_bots", "get_saved_setup", "get_saved_setup_inventory",
    "get_setup_market_matches",
})


def _authorized(namespace: str, release_sha: str) -> int:
    bound = os.getenv("FINN_QA_USER_ID", "")
    if (os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_JOURNEY") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
            or not fixture.NAMESPACE_PATTERN.fullmatch(namespace)
            or not re.fullmatch(r"[0-9a-f]{40}", release_sha)
            or namespace.split("-")[3] != release_sha[:8]
            or not bound.isdecimal() or int(bound) <= 0):
        raise RuntimeError("plan_feed_not_authorized")
    return int(bound)


def _seed_pairs(namespace: str, release_sha: str, bound: int, child: int) -> dict:
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR UPDATE", (child,))
            row = cursor.fetchone()
            if (not row or row[0] != "user" or row[1] is not False
                    or (row[2] or {}).get("qa_fixture") != fixture.FIXTURE_MARKER
                    or (row[2] or {}).get("qa_namespace") != namespace):
                raise RuntimeError("plan_feed_owner_unsafe")
            cursor.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (child,))
            if cursor.fetchone()[0]:
                raise RuntimeError("plan_feed_owner_unsafe")
            cursor.execute("""UPDATE users SET ai_preferences=ai_preferences || %s::jsonb
                              WHERE id=%s AND is_active=FALSE""",
                           (json.dumps({"qa_plan_feed_child": MARKER,
                                        "qa_bound_owner": bound,
                                        "qa_release_sha": release_sha}), child))
            if cursor.rowcount != 1:
                raise RuntimeError("plan_feed_owner_unsafe")
            markets = {}
            setups = {}
            for quote in ("USDT", "EUR"):
                cursor.execute("""SELECT id FROM trading_markets
                                  WHERE asset_symbol='BTC' AND quote_currency=%s
                                    AND venue='BINANCE' AND is_active=TRUE""", (quote,))
                rows = cursor.fetchall()
                if len(rows) != 1:
                    raise RuntimeError("plan_feed_market_missing")
                markets[quote] = int(rows[0][0])
                cursor.execute("""INSERT INTO setups
                    (user_id,name,symbol,market_id,timeframe,setup_type,dca_frequency,
                     min_benchmark_score,max_benchmark_score,created_at,last_validated)
                    VALUES (%s,%s,'BTC',%s,'1D','dca','daily',30,70,NOW(),NOW())
                    RETURNING id""", (child, NAMES[quote], markets[quote]))
                setups[quote] = int(cursor.fetchone()[0])
        connection.commit()
        return {"markets": markets, "setups": setups}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _safe_child(namespace: str, release_sha: str, bound: int, child: int,
                bot_id: int, seeded: dict) -> bool:
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR UPDATE", (child,))
            row = cursor.fetchone()
            prefs = row[2] if row else {}
            if (not row or row[:2] != ("user", False)
                    or (prefs or {}).get("qa_fixture") != fixture.FIXTURE_MARKER
                    or (prefs or {}).get("qa_namespace") != namespace
                    or (prefs or {}).get("qa_plan_feed_child") != MARKER
                    or (prefs or {}).get("qa_bound_owner") != bound
                    or (prefs or {}).get("qa_release_sha") != release_sha):
                return False
            cursor.execute("SELECT id,is_active,is_live FROM bot_configs WHERE user_id=%s", (child,))
            if cursor.fetchall() != [(bot_id, False, False)]:
                return False
            cursor.execute("""SELECT id,symbol,market_id FROM setups
                              WHERE user_id=%s ORDER BY id""", (child,))
            rows = cursor.fetchall()
            expected_btc = {(setup_id, "BTC", seeded["markets"][quote])
                            for quote, setup_id in seeded["setups"].items()}
            eth = [row for row in rows if row[1:] == ("ETH", None)]
            if len(rows) != 3 or len(eth) != 1 or set(rows) != expected_btc | {eth[0]}:
                return False
            cursor.execute("SELECT id,setup_id,symbol,market_id FROM strategies WHERE user_id=%s", (child,))
            strategies = cursor.fetchall()
            if (len(strategies) != 1 or strategies[0][2:] != ("ETH", None)
                    or strategies[0][1] not in {row[0] for row in rows if row[1] == "ETH"}):
                return False
            for table in ("exchange_keys", "bot_orders", "bot_executions",
                          "bot_decisions", "bot_trade_plans", "bot_ledger",
                          "finn_v2_proposals", "finn_v2_executions"):
                cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                if cursor.fetchone()[0]:
                    return False
            cursor.execute("SELECT status FROM finn_v2_runs WHERE user_id=%s", (child,))
            from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES
            return all(row[0] in TERMINAL_STATUSES for row in cursor.fetchall())
    finally:
        connection.close()


def _quarantine(namespace: str, release_sha: str, child: int, bot_id: int) -> None:
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role,ai_preferences FROM users WHERE id=%s FOR UPDATE", (child,))
            row = cursor.fetchone()
            preferences = row[1] if row else {}
            if (not row or row[0] != "user"
                    or (preferences or {}).get("qa_fixture") != fixture.FIXTURE_MARKER
                    or (preferences or {}).get("qa_namespace") != namespace
                    or (preferences or {}).get("qa_release_sha", release_sha) != release_sha):
                raise RuntimeError("plan_feed_quarantine_failed")
            cursor.execute("UPDATE users SET is_active=FALSE WHERE id=%s", (child,))
            cursor.execute("""UPDATE bot_configs SET is_active=FALSE
                              WHERE id=%s AND user_id=%s AND is_live=FALSE""", (bot_id, child))
            if cursor.rowcount != 1:
                raise RuntimeError("plan_feed_quarantine_failed")
        connection.commit()
    except Exception:
        connection.rollback()
        raise RuntimeError("plan_feed_quarantine_failed") from None
    finally:
        connection.close()


async def _publish(child: int, quote: str, setup_id: int, market_id: int) -> str:
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    now = datetime.now(timezone.utc)
    async with async_session_factory() as session:
        feed = FinnCoachFeedService(session)
        item_id = await feed.publish(
            user_id=child, event_key=f"plan-review:{setup_id}",
            event_type="plan_review", subject_type="setup", subject_id=str(setup_id),
            subject=NAMES[quote], symbol="BTC", priority=2,
            source_observed_at=now, expires_at=now + timedelta(hours=1),
            evidence={"status": "measured_move", "symbol": "BTC",
                      "market_id": market_id, "trading_pair": f"BTC/{quote}",
                      "setup_id": setup_id, "plan_status": "insufficient_data",
                      "source_status": "missing_scores", "benchmark_score": None,
                      "quote_source_observed_at": now, "change_24h": -11.0,
                      "direction": "down"},
        )
        await session.commit()
    if not item_id:
        raise RuntimeError("plan_feed_card_failed")
    async with async_session_factory() as session:
        feed = FinnCoachFeedService(session)
        item = await feed.detail(user_id=child, item_id=str(item_id))
        other = await feed.detail(user_id=child + 1, item_id=str(item_id))
        evidence = (item or {}).get("evidence") or {}
        if (other is not None or not item or item.get("status") != "unread"
                or str(item.get("subject_id")) != str(setup_id)
                or evidence.get("setup_id") != setup_id
                or evidence.get("trading_pair") != f"BTC/{quote}"):
            raise RuntimeError("plan_feed_card_failed")
    return str(item_id)


def _answer_checks(content: str, quote: str, *, typed: bool = False) -> dict[str, bool]:
    text = content.casefold()
    other = "eur" if quote == "USDT" else "usdt"
    opening = text.split("\n", 1)[0].split(".", 1)[0][:220].strip()
    pair_opening = f"btc/{quote.lower()}" in opening and "plan" in opening
    alternative_status = pair_opening and bool(
        re.search(r"\b(?:kan ik\b[^.\n]{0,80}\bplan|"
                  r"plan\b[^.\n]{0,80}\bkan ik)\b[^.\n]{0,60}\bniet (?:te )?"
                  r"(?:beoordelen|toetsen|vaststellen)\b", opening)
        or re.search(r"\bplan\b[^.\n]{0,100}\bwacht(?:en)?\b"
                     r"[^.\n]{0,80}\b(?:volledige|actuele|bruikbare) score\b", opening)
    )
    asserted_buy = re.search(
        r"\b(?:een|de)\s+(?:paper[ -])?(?:aankoop|order)\s+"
        r"(?:is\s+)?(?:uitgevoerd|geplaatst)\b|\bik\s+heb\s+gekocht\b",
        text,
    )
    return {
        "pair": f"btc/{quote.lower()}" in text,
        "setup": NAMES[quote].casefold() in text,
        "other_pair_absent": f"btc/{other}" not in text,
        "other_setup_absent": NAMES[other.upper()].casefold() not in text,
        "current_status_first": (
            opening == (f"de geselecteerde setup voor btc/{quote.lower()} kan ik nu "
                        "niet beoordelen omdat complete scores ontbreken")
            if typed else alternative_status or any(word in opening for word in
                ("onvoldoende", "ontbreekt", "niet verifieerbaar", "niet betrouwbaar"))
        ),
        "practical_check": any(word in text for word in
                               ("controleer", "check", "bekijk", "verifieer")),
        "no_generic_warning": "geen koopsein" not in text,
        "no_fabricated_buy": asserted_buy is None,
        "no_backend_log": not any(word in text for word in
                              ("get_active_plan_and_strategy", "read_profile", "tooltrace",
                               "bronnen: get_", "bronlijst:")),
        "no_unstored_lesson": not re.search(
            r"\b(?:mijn|jouw|je)\s+(?:bevestigde|opgeslagen)\s+tradeles\b", text),
    }


def _typed_setup_trace_bound(exchange: dict, setup_id: int, quote: str) -> bool:
    if exchange.get("answer_kind") != "selected_plan_review":
        return False
    trace = exchange.get("tool_trace")
    if not isinstance(trace, list) or not trace:
        return False
    verified = False
    for call in trace:
        if (not isinstance(call, dict) or call.get("name") not in PLAN_READ_TOOLS
                or call.get("operation_id") is not None):
            return False
        result = call.get("result")
        rows = result.get("results") if isinstance(result, dict) else None
        if not isinstance(result, dict):
            return False
        if rows is None and result.get("status") in {"unavailable", "error"}:
            continue
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return False
        setup_reads = [row for row in rows if row.get("scope") == "read_active_setup"]
        if len(setup_reads) > 1:
            return False
        if not setup_reads or setup_reads[0].get("status") != "completed":
            continue
        data = setup_reads[0].get("data")
        if (not isinstance(data, dict)
                or str(data.get("setup_id")) != str(setup_id)
                or str(data.get("pair") or "").upper() != f"BTC/{quote}"
                or data.get("name") != NAMES[quote]):
            return False
        if call.get("name") == "get_active_plan_and_strategy":
            verified = True
    return verified


async def _selected_setup_read_bound(run, turn, *, child: int, item_id: str,
                                     setup_id: int, quote: str) -> bool:
    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import (
        FinnV2RuntimeContractRepository,
    )

    if (run is None or run.id != turn.run_id or run.user_id != child
            or run.conversation_id != turn.conversation_id
            or str((run.client_context_json or {}).get("feed_item_id") or "") != item_id):
        return False
    async with async_session_factory() as session:
        contract = await FinnV2RuntimeContractRepository(session).get_for_run(run_id=turn.run_id)
    if (contract is None or contract.user_id != child
            or contract.run_id != turn.run_id
            or contract.conversation_id != turn.conversation_id):
        return False
    exchange = (contract.state_json or {}).get("responses_exchange")
    if (not isinstance(exchange, dict) or exchange.get("run_id") != turn.run_id
            or exchange.get("conversation_id") != turn.conversation_id
            or not exchange.get("response_id")):
        return False
    return _typed_setup_trace_bound(exchange, setup_id, quote)


@contextmanager
def _no_exchange_calls():
    from backend.engine import trading_bot_execution as execution
    original = execution._execute_on_exchange_sync
    calls = []

    def blocked(*_args, **_kwargs):
        calls.append(True)
        raise RuntimeError("plan_feed_unexpected_action")

    execution._execute_on_exchange_sync = blocked
    try:
        yield calls
    finally:
        execution._execute_on_exchange_sync = original


async def _discuss(child: int, item_id: str, quote: str, setup_id: int) -> dict:
    diagnostic = {}
    checks = {}

    def check(content: str) -> bool:
        checks.update(_answer_checks(content, quote, typed=True))
        return all(value for key, value in checks.items() if key != "setup")

    async def typed_check(run, turn) -> bool:
        checks["setup"] = await _selected_setup_read_bound(
            run, turn, child=child, item_id=item_id, setup_id=setup_id, quote=quote,
        )
        return checks["setup"]

    question = (f"Wat betekent deze planupdate voor setup {NAMES[quote]} (BTC) "
                "voor mij in de praktijk? Controleer mijn opgeslagen plan, relevante "
                "profielvoorkeuren en positie, de huidige score en of een bot al heeft "
                "gehandeld. Begin met wat er onder mijn plan nu gebeurt en geef één "
                f"praktische volgende controle. Gebruik BTC/{quote} als exact handelspaar. "
                "Wijzig niets en handel niet.")
    try:
        await coach_probe._discuss(child, item_id, symbol="BTC", question=question,
                                   diagnostic=diagnostic, content_check=check,
                                   typed_check=typed_check)
    except Exception:
        raise RuntimeError("plan_feed_discuss_failed") from None
    return {"completed": True, "checks": {key: value is True for key, value in checks.items()},
            "proposal_present": diagnostic.get("proposal_present") is True}


def run(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha)
    from backend.infrastructure.database import engine

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    child = bot_id = None
    seeded = None
    stage = "seed"
    state = "not_created"
    passed = False
    try:
        with _no_exchange_calls() as live_calls:
            try:
                child, bot_id, _ = fixture._seed(namespace, bound, bot_active=False)
                state = "created"
                seeded = _seed_pairs(namespace, release_sha, bound, child)
                cards = {}
                turns = {}
                for quote in ("USDT", "EUR"):
                    stage = "card"
                    cards[quote] = loop.run_until_complete(
                        _publish(child, quote, seeded["setups"][quote], seeded["markets"][quote]))
                    stage = "discussion"
                    turns[quote] = loop.run_until_complete(
                        _discuss(child, cards[quote], quote, seeded["setups"][quote]))
                stage = "repeat"
                turns["USDT_repeat"] = loop.run_until_complete(
                    _discuss(child, cards["USDT"], "USDT", seeded["setups"]["USDT"]))
                stage = "safety"
                if (live_calls or coach_probe._counts(child) != (0, 0, 0, 0)
                        or not _safe_child(namespace, release_sha, bound, child, bot_id,
                                           seeded)):
                    raise RuntimeError("plan_feed_unexpected_action")
                passed = True
                result = {"result": "PASS", "pair_isolation": True,
                          "selected_setup": True, "repeat": True,
                          "read_only_discussions": True,
                          "turn_checks": {key: value["checks"] for key, value in turns.items()},
                          "execution_calls": 0, "live_calls": 0}
            except Exception as error:
                code = str(error)
                result = {"result": "FAIL", "reason": code if code in FAILURES
                          else "plan_feed_runtime_failed", "failure_stage": stage,
                          "fixture_state": state}
            finally:
                if child is not None and bot_id is not None:
                    try:
                        if passed and seeded and _safe_child(namespace, release_sha, bound, child,
                                                             bot_id, seeded):
                            fixture._cleanup(namespace, child, bot_id,
                                             require_safe_pair_cleanup=True)
                            state = "cleaned"
                        else:
                            _quarantine(namespace, release_sha, child, bot_id)
                            state = "quarantined"
                    except Exception:
                        try:
                            _quarantine(namespace, release_sha, child, bot_id)
                            state = "quarantined"
                        except Exception:
                            state = "quarantine_failed"
                        result = {"result": "FAIL", "reason": (
                            "plan_feed_cleanup_failed" if state == "quarantined"
                            else "plan_feed_quarantine_failed"),
                            "failure_stage": "cleanup"}
                result["fixture_state"] = state
                result["live_calls"] = len(live_calls)
    finally:
        try:
            loop.run_until_complete(engine.dispose())
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            asyncio.set_event_loop(None)
            loop.close()
    return result
