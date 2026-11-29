"""Isolated protected QA probe for FINN's BTC pair choice in setup chat.

Every scenario has its own inactive, uncredentialed child of the bound QA
owner. The durable QA owner's watchlist is read only to check owner scoping;
its rows are neither reported nor changed. No proposal is confirmed and no
trading action is executed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid

from sqlalchemy import text

from backend.scripts import probe_protected_score2_stale_paper as fixture
from backend.scripts.probe_protected_setup_strategy_journey import (
    _snapshot, _terminal_transport_parity,
)


FAILURES = frozenset({
    "pair_journey_not_authorized", "pair_journey_fixture_unsafe",
    "pair_journey_markets_missing", "pair_journey_seed_failed",
    "pair_journey_unique_eur_failed", "pair_journey_euro_amount_failed",
    "pair_journey_explicit_override_failed",
    "pair_journey_ambiguous_failed", "pair_journey_explicit_failed",
    "pair_journey_memory_failed", "pair_journey_owner_scope_failed",
    "pair_journey_transport_failed", "pair_journey_unexpected_write",
    "pair_journey_cleanup_failed", "pair_journey_runtime_failed",
})
RECOVERY_NAMESPACE = re.compile(r"qa-([1-9][0-9]{5,15})-([1-9][0-9]*)-([0-9a-f]{8})-([0-9a-f]{8})\Z")


def _bound_owner(namespace: str, release_sha: str) -> int:
    if (os.getenv("FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
            or not fixture.NAMESPACE_PATTERN.fullmatch(namespace)
            or not re.fullmatch(r"[0-9a-f]{40}", release_sha)
            or namespace.split("-")[3] != release_sha[:8]):
        raise RuntimeError("pair_journey_not_authorized")
    value = os.getenv("FINN_QA_USER_ID", "")
    if not value.isdecimal() or int(value) <= 0:
        raise RuntimeError("pair_journey_not_authorized")
    return int(value)


def _seed_pairs(namespace: str, user_id: int, bound: int, release_sha: str,
                quotes: tuple[str, ...]) -> None:
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR UPDATE", (user_id,))
            owner = cursor.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not False
                    or (owner[2] or {}).get("qa_fixture") != fixture.FIXTURE_MARKER
                    or (owner[2] or {}).get("qa_namespace") != namespace):
                raise RuntimeError("pair_journey_fixture_unsafe")
            cursor.execute("""UPDATE users SET ai_preferences = ai_preferences || %s::jsonb
                              WHERE id=%s AND is_active=FALSE""",
                           (json.dumps({"qa_pair_context_child": True,
                                        "qa_pair_bound_owner": bound,
                                        "qa_pair_release_sha": release_sha,
                                        "qa_pair_quotes": list(quotes)}), user_id))
            if cursor.rowcount != 1:
                raise RuntimeError("pair_journey_fixture_unsafe")
            # Keep the pair-specific recovery marker if a later seed check
            # fails and the inactive child must be quarantined for audit.
            connection.commit()
            cursor.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (user_id,))
            if cursor.fetchone()[0]:
                raise RuntimeError("pair_journey_fixture_unsafe")
            cursor.execute("SELECT COUNT(*) FROM watchlists WHERE user_id=%s", (user_id,))
            if cursor.fetchone()[0]:
                raise RuntimeError("pair_journey_fixture_unsafe")
            for quote in quotes:
                cursor.execute("""SELECT id FROM trading_markets
                                  WHERE asset_symbol='BTC' AND quote_currency=%s
                                    AND venue='BINANCE' AND is_active=TRUE""", (quote,))
                market_rows = cursor.fetchall()
                if len(market_rows) != 1:
                    raise RuntimeError("pair_journey_markets_missing")
                cursor.execute("""INSERT INTO watchlists (user_id,symbol,market_id,created_at)
                                  VALUES (%s,'BTC',%s,NOW())""", (user_id, market_rows[0][0]))
            cursor.execute("""SELECT m.quote_currency FROM watchlists w
                              JOIN trading_markets m ON m.id=w.market_id
                              WHERE w.user_id=%s ORDER BY m.quote_currency""", (user_id,))
            if tuple(row[0] for row in cursor.fetchall()) != tuple(sorted(quotes)):
                raise RuntimeError("pair_journey_seed_failed")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _pair_rows(user_id: int) -> tuple[tuple[str, int | None, str], ...]:
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT w.symbol,w.market_id,m.quote_currency
                              FROM watchlists w LEFT JOIN trading_markets m ON m.id=w.market_id
                              WHERE w.user_id=%s ORDER BY w.symbol,w.market_id""", (user_id,))
            return tuple((str(row[0]), int(row[1]) if row[1] is not None else None,
                          str(row[2] or "")) for row in cursor.fetchall())
    finally:
        connection.close()


async def _turn(user_id: int, message: str, conversation_id: str | None = None) -> dict:
    from backend.celery_task.finn_v2_task import _process_finn_v2_run
    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.repositories.finn_v2_proposal_repository import FinnV2ProposalRepository
    from backend.schemas.finn_v2_schema import AgentRunRequest
    from backend.services.finn_v2_gateway_service import FinnV2GatewayService

    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        run = await gateway.create_run(
            user_id=user_id,
            request=AgentRunRequest(
                message=message, conversation_id=conversation_id, transport="chat",
                workspace_hints={"symbol": "BTC"},
                client_context={"surface": "qa_pair_context_journey"},
            ),
            request_path="/api/assistant/chat",
            request_id=f"qa-pair-{uuid.uuid4().hex}",
        )
        run_id = run.id
        await session.commit()
    await asyncio.wait_for(
        _process_finn_v2_run(run_id=run_id, owner=f"qa-pair:{uuid.uuid4().hex}"),
        timeout=90,
    )
    async with async_session_factory() as session:
        gateway = FinnV2GatewayService(session)
        saved = await gateway.get_run(run_id=run_id, user_id=user_id)
        envelope = await gateway.run_service.envelope_from_run(saved)
        projection_row = await session.execute(text("""SELECT terminal_projection_json
            FROM finn_v2_runtime_contracts WHERE run_id=:run_id"""), {"run_id": run_id})
        projection = dict(projection_row.scalar_one_or_none() or {})
        response = envelope.response
        proposal_id = response.proposal_id if response else None
        proposal = (await FinnV2ProposalRepository(session).get_by_id_for_user(
            proposal_id=proposal_id, user_id=user_id,
        )) if proposal_id else None
        payload = dict(proposal.payload_json or {}) if proposal else {}
        fields = dict((payload.get("change") or {}).get("setup_fields") or {})
        return {
            "status": envelope.status,
            "run_id": run_id,
            "conversation_id": saved.conversation_id,
            "proposal": bool(proposal),
            "proposal_operation": proposal.operation_type if proposal else None,
            "quote": fields.get("quote_currency"),
            "supplied_quote": (projection.get("supplied_inputs") or {}).get("quote_currency"),
            "missing": tuple(projection.get("missing_inputs") or ()),
            "dispatch_count": projection.get("dispatch_count"),
            "attempt_count": projection.get("attempt_count"),
        }


async def _owner_scope(other_user_id: int, run_id: str) -> bool:
    from fastapi import HTTPException
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_v2_gateway_service import FinnV2GatewayService

    async with async_session_factory() as session:
        try:
            await FinnV2GatewayService(session).get_run(run_id=run_id, user_id=other_user_id)
        except HTTPException as error:
            return error.status_code == 404
    return False


async def _watchlist_source(user_id: int, bound: int, quotes: tuple[str, ...]) -> bool:
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_v2_tool_adapters.watchlist_tool_adapter import WatchlistToolAdapter

    async with async_session_factory() as session:
        adapter = WatchlistToolAdapter(session)
        child = await adapter.execute(user_id=user_id)
        parent = await adapter.execute(user_id=bound)
    symbols = child.get("data", {}).get("symbols") or []
    actual = tuple(sorted(
        str(item.get("quote_currency") or "") for item in symbols
        if item.get("symbol") == "BTC"
    ))
    return (child.get("entity_id") == str(user_id)
            and parent.get("entity_id") == str(bound)
            and child.get("resolution_source") == "user_watchlist"
            and actual == tuple(sorted(quotes)))


def _assert_safe(user_id: int, baseline: dict,
                 expected_rows: tuple[tuple[str, int | None, str], ...]) -> None:
    current = _snapshot(user_id)
    if (current["btc_watchlist"] != len(expected_rows)
            or _pair_rows(user_id) != expected_rows
            or any(current[key] != baseline[key] for key in (
                "setups", "strategies", "bot_configs", "bot_orders",
                "bot_executions", "exchange_keys", "active_or_live_bots"))):
        raise RuntimeError("pair_journey_unexpected_write")


async def _scenario(namespace: str, bound: int, release_sha: str,
                    case: str, quotes: tuple[str, ...],
                    trace: dict) -> dict:
    child_namespace = namespace[:-8] + uuid.uuid4().hex[:8]
    user_id = bot_id = None
    passed = False
    trace["fixture_state"] = "not_created"
    trace["fixture_namespace"] = child_namespace
    try:
        user_id, bot_id, _ = fixture._seed(child_namespace, bound, bot_active=False)
        trace["fixture_state"] = "seeded"
        _seed_pairs(child_namespace, user_id, bound, release_sha, quotes)
        baseline = _snapshot(user_id)
        baseline_rows = _pair_rows(user_id)
        if (baseline["btc_watchlist"] != len(quotes)
                or tuple(sorted(row[2] for row in baseline_rows)) != tuple(sorted(quotes))
                or baseline["bot_orders"] or baseline["bot_executions"]
                or baseline["exchange_keys"] or baseline["active_or_live_bots"]):
            raise RuntimeError("pair_journey_fixture_unsafe")
        if not await _watchlist_source(user_id, bound, quotes):
            raise RuntimeError("pair_journey_owner_scope_failed")
        message = ("Maak een BTC DCA-setup op 1D, wekelijks maandag, "
                   "vast 100 euro per keer, met de naam QA BTC test.")
        if case == "usdt_euro_amount":
            message = ("Maak een BTC DCA-setup op 1D, wekelijks maandag, "
                       "ik leg €200 per week in euro in, met de naam QA BTC test.")
        elif case == "explicit_override":
            message = ("Maak een BTC/EUR DCA-setup op 1D, wekelijks maandag, "
                       "vast 100 euro per keer, met de naam QA BTC test.")
        first = await _turn(user_id, message)
        if first["dispatch_count"] != 1 or first["attempt_count"] != 1:
            raise RuntimeError("pair_journey_runtime_failed")
        if not await _terminal_transport_parity(user_id, first["run_id"]):
            raise RuntimeError("pair_journey_transport_failed")
        if not await _owner_scope(bound, first["run_id"]):
            raise RuntimeError("pair_journey_owner_scope_failed")
        if case in {"unique_eur", "usdt_euro_amount", "explicit_override"}:
            expected = "USDT" if case == "usdt_euro_amount" else "EUR"
            if (first["status"] != "completed" or not first["proposal"]
                    or first["proposal_operation"] != "create_setup" or first["quote"] != expected):
                raise RuntimeError({
                    "unique_eur": "pair_journey_unique_eur_failed",
                    "usdt_euro_amount": "pair_journey_euro_amount_failed",
                    "explicit_override": "pair_journey_explicit_override_failed",
                }[case])
            result = {"result": "PASS", "pair": expected, "proposal": True,
                      "transport_parity": True, "owner_scope": True,
                      "watchlist_source_verified": True}
        else:
            if (first["proposal"] or "quote_currency" not in first["missing"]):
                raise RuntimeError("pair_journey_ambiguous_failed")
            chosen = await _turn(user_id, "De eurovariant graag.", first["conversation_id"])
            if (chosen["status"] != "completed" or not chosen["proposal"]
                    or chosen["proposal_operation"] != "create_setup" or chosen["quote"] != "EUR"):
                raise RuntimeError("pair_journey_explicit_failed")
            if not await _terminal_transport_parity(user_id, chosen["run_id"]):
                raise RuntimeError("pair_journey_transport_failed")
            later = await _turn(user_id,
                "Maak nog een BTC DCA-setup op 1D, wekelijks maandag, "
                "vast 100 euro per keer, met de naam QA BTC vervolg.",
                first["conversation_id"])
            if (later["status"] != "completed" or not later["proposal"]
                    or later["proposal_operation"] != "create_setup" or later["quote"] != "EUR"):
                raise RuntimeError("pair_journey_memory_failed")
            if not await _terminal_transport_parity(user_id, later["run_id"]):
                raise RuntimeError("pair_journey_transport_failed")
            result = {"result": "PASS", "ambiguous_clarification": True,
                      "explicit_pair": "EUR", "later_pair": "EUR",
                      "transport_parity": True, "owner_scope": True,
                      "watchlist_source_verified": True}
        _assert_safe(user_id, baseline, baseline_rows)
        passed = True
        return result
    finally:
        if user_id is not None and bot_id is not None:
            try:
                if passed:
                    fixture._cleanup(child_namespace, user_id, bot_id,
                                     require_safe_pair_cleanup=True)
                    trace["fixture_state"] = "cleaned"
                else:
                    fixture._quarantine(child_namespace, user_id, bot_id)
                    trace["fixture_state"] = "quarantined"
            except Exception:
                trace["fixture_state"] = "cleanup_failed"
                raise RuntimeError("pair_journey_cleanup_failed") from None


def run(namespace: str, release_sha: str) -> dict:
    bound = _bound_owner(namespace, release_sha)
    from backend.infrastructure.database import engine
    from backend.scripts.probe_protected_paper_exit_reconciliation import _guard_live_exchange

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    cases = []
    try:
        with _guard_live_exchange() as live_attempts:
            for name, quotes in (
                ("unique_eur", ("EUR",)),
                ("usdt_euro_amount", ("USDT",)),
                ("explicit_override", ("USDT",)),
                ("ambiguous_memory", ("EUR", "USDT")),
            ):
                trace = {}
                try:
                    result = loop.run_until_complete(_scenario(
                        namespace, bound, release_sha, name, quotes, trace))
                except Exception as error:
                    reason = str(error)
                    result = {"result": "FAIL", "reason": reason if reason in FAILURES
                              else "pair_journey_runtime_failed"}
                cases.append({"case": name, **result,
                              "fixture_state": trace.get("fixture_state", "unknown"),
                              **({"fixture_namespace": trace["fixture_namespace"]}
                                 if trace.get("fixture_state") != "cleaned"
                                 and trace.get("fixture_namespace") else {})})
            if live_attempts:
                cases.append({"case": "live_safety", "result": "FAIL",
                              "reason": "pair_journey_unexpected_write"})
            return {"result": "PASS" if all(item["result"] == "PASS" for item in cases)
                    else "FAIL", "cases": cases, "live_calls": len(live_attempts),
                    "fixture_executions": 0, "fixture_confirmations": 0}
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()
        asyncio.set_event_loop(None)


def _recovery_target(namespace: str, release_sha: str) -> dict:
    match = RECOVERY_NAMESPACE.fullmatch(namespace)
    if (not match or not re.fullmatch(r"[0-9a-f]{40}", release_sha)
            or match.group(3) != release_sha[:8]):
        raise RuntimeError("pair_journey_not_authorized")
    bound = os.getenv("FINN_QA_USER_ID", "")
    if not bound.isdecimal() or int(bound) <= 0:
        raise RuntimeError("pair_journey_not_authorized")
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT id,role,is_active,ai_preferences FROM users
                              WHERE ai_preferences->>'qa_namespace'=%s""", (namespace,))
            rows = cursor.fetchall()
            if len(rows) != 1:
                raise RuntimeError("pair_journey_fixture_unsafe")
            user_id, role, active, preferences = rows[0]
            if (role != "user" or active is not False
                    or (preferences or {}).get("qa_fixture") != fixture.FIXTURE_MARKER
                    or (preferences or {}).get("qa_pair_context_child") is not True
                    or (preferences or {}).get("qa_pair_bound_owner") != int(bound)
                    or (preferences or {}).get("qa_pair_release_sha") != release_sha):
                raise RuntimeError("pair_journey_fixture_unsafe")
            cursor.execute("""SELECT role,is_active,ai_preferences FROM users
                              WHERE id=%s""", (int(bound),))
            owner = cursor.fetchone()
            if (not owner or owner[0] != "user" or owner[1] is not True
                    or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("pair_journey_not_authorized")
            cursor.execute("""SELECT id,is_active,is_live FROM bot_configs WHERE user_id=%s""", (user_id,))
            bots = cursor.fetchall()
            counts = {}
            for table in ("setups", "strategies", "exchange_keys", "bot_orders",
                          "bot_executions", "bot_decisions", "bot_trade_plans",
                          "bot_ledger", "finn_v2_executions"):
                cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (user_id,))
                counts[table] = int(cursor.fetchone()[0])
            expected = tuple(sorted((preferences or {}).get("qa_pair_quotes") or ()))
            actual_rows = _pair_rows(user_id)
            actual = tuple(sorted((row[0], row[2]) for row in actual_rows))
            expected_pairs = tuple(sorted(("BTC", quote) for quote in expected))
            cursor.execute("""SELECT COUNT(*) FROM watchlists w JOIN trading_markets m
                              ON m.id=w.market_id WHERE w.user_id=%s AND w.symbol='BTC'
                              AND m.venue='BINANCE' AND m.is_active=TRUE""", (user_id,))
            market_scope_ok = int(cursor.fetchone()[0]) == len(actual_rows)
            from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES
            cursor.execute("SELECT status FROM finn_v2_runs WHERE user_id=%s", (user_id,))
            all_runs_terminal = all(row[0] in TERMINAL_STATUSES for row in cursor.fetchall())
            safe = (len(bots) == 1 and bots[0][1:] == (False, False)
                    and counts["setups"] == 1 and counts["strategies"] == 1
                    and all(counts[key] == 0 for key in (
                        "exchange_keys", "bot_orders", "bot_executions",
                        "bot_decisions", "bot_trade_plans", "bot_ledger",
                        "finn_v2_executions"))
                    and expected in {("EUR",), ("USDT",), ("EUR", "USDT")}
                    and actual in {(), expected_pairs}
                    and market_scope_ok and all_runs_terminal)
            return {"user_id": int(user_id), "bot_id": bots[0][0] if len(bots) == 1 else None,
                    "safe_to_cleanup": safe, "run_id": match.group(1),
                    "attempt": match.group(2),
                    "watchlist_pairs_match": actual == expected_pairs,
                    "market_scope_ok": market_scope_ok,
                    "all_runs_terminal": all_runs_terminal,
                    "run_count": _count_pair_runs(cursor, int(user_id)),
                    "trade_rows_present": any(counts[key] for key in (
                        "bot_orders", "bot_executions", "bot_decisions",
                        "bot_trade_plans", "bot_ledger", "finn_v2_executions"))}
    finally:
        connection.close()


def _count_pair_runs(cursor, user_id: int) -> int:
    cursor.execute("""SELECT COUNT(*) FROM finn_v2_runs WHERE user_id=%s
                      AND client_context_json->>'surface'='qa_pair_context_journey'""", (user_id,))
    return min(int(cursor.fetchone()[0]), 10)


def audit_fixture(namespace: str, release_sha: str) -> dict:
    if (os.getenv("FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
        raise RuntimeError("pair_journey_not_authorized")
    target = _recovery_target(namespace, release_sha)
    return {key: target[key] for key in (
        "safe_to_cleanup", "run_id", "attempt", "watchlist_pairs_match",
        "market_scope_ok", "all_runs_terminal", "run_count", "trade_rows_present")}


def cleanup_fixture(namespace: str, release_sha: str) -> dict:
    if (os.getenv("FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
        raise RuntimeError("pair_journey_not_authorized")
    target = _recovery_target(namespace, release_sha)
    if not target["safe_to_cleanup"]:
        raise RuntimeError("pair_journey_fixture_unsafe")
    fixture._cleanup(namespace, target["user_id"], target["bot_id"],
                     require_safe_pair_cleanup=True)
    connection = fixture._connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM users WHERE id=%s", (target["user_id"],))
            if cursor.fetchone()[0]:
                raise RuntimeError("pair_journey_cleanup_failed")
    finally:
        connection.close()
    return {"result": "PASS", "fixture_state": "cleaned",
            "run_id": target["run_id"], "attempt": target["attempt"]}
