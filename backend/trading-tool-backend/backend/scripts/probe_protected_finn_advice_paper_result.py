"""QA-only exact Paper advice→choice→fill→closed review contract.

This profile intentionally has no worker or Live call. A permanently inactive
owner can hold one temporarily active *manual*, non-Live bot for the direct
Paper order service. Every failure deactivates the bot before returning.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from backend.scripts import probe_protected_score2_stale_paper as fixture


MARKER = "finn_advice_paper_result_qa_v1"
PAIR = "BTC/EUR"
NOTE = "Ik controleer na een gesloten Paper-trade mijn plan opnieuw."
EXACT_BUY_FAILURE_PREFIX = "qa-47519404561-1-8e148aee-"
EXACT_BUY_FAILURE_NAMESPACE = EXACT_BUY_FAILURE_PREFIX + "d44e1da7"
NAMESPACE = re.compile(r"qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}\Z")
ALLOWED_ERRORS = frozenset({
    "advice_paper_not_authorized", "advice_paper_fixture_unsafe",
    "advice_paper_market_unavailable", "advice_paper_quote_unavailable",
    "advice_paper_coach_unavailable", "advice_paper_capture_missing",
    "advice_paper_choice_failed", "advice_paper_preview_failed",
    "advice_paper_buy_failed", "advice_paper_sell_failed",
    "advice_paper_review_failed", "advice_paper_analysis_failed", "advice_paper_lesson_failed",
    "advice_paper_pair_isolation_failed",
    "advice_paper_cleanup_failed", "advice_paper_runtime_failed",
})
ZERO_TABLES = (
    "exchange_keys", "finn_v2_proposals", "finn_v2_executions",
    "finn_memory_candidates", "finn_memory_items",
)
CHILD_TABLES = (
    "finn_trade_ai_call_attempts", "finn_weekly_trade_reflections",
    "finn_trade_review_lessons", "finn_trade_review_messages",
    "finn_trade_review_screenshots", "finn_trade_reviews",
    "finn_trade_review_dirty_users", "finn_trade_review_projection_status",
    "finn_trade_review_baselines", "finn_trade_order_context",
    "finn_advice_trade_links", "finn_advice_decisions",
    "bot_trade_plans", "bot_executions", "bot_ledger", "bot_orders",
    "bot_decisions", "bot_paper_assessments", "bot_portfolio_snapshots",
    "portfolio_balance_snapshots", "bot_portfolios", "bot_configs",
    "strategies", "setups", "watchlists", "daily_scores", "daily_reports",
    "finn_coach_feed_items", "user_indicator_configs", "system_logs",
)
SIDE_TABLES = (
    "market_data_indicators", "macro_data", "technical_indicators",
    "market_indicator_rules", "macro_indicator_rules",
    "technical_indicator_rules",
)


def _bound(namespace: str, current_sha: str, *, action: str) -> int:
    flags = {"run": ("FINN_QA_ALLOW_ADVICE_PAPER_RESULT", True, True),
             "audit": ("FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY", False, False),
             "cleanup": ("FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY", True, False)}
    if action not in flags:
        raise RuntimeError("advice_paper_not_authorized")
    name, actions, execution = flags[action]
    owner = os.getenv("FINN_QA_USER_ID", "")
    if (os.getenv(name) != "1" or not owner.isdecimal() or int(owner) <= 0
            or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") != actions
            or (os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1") != execution
            or not NAMESPACE.fullmatch(namespace)
            or not re.fullmatch(r"[0-9a-f]{40}", current_sha)
            or (action == "run" and namespace.split("-")[3] != current_sha[:8])):
        raise RuntimeError("advice_paper_not_authorized")
    return int(owner)


def _email(namespace: str) -> str:
    return f"advice-paper-{namespace}@tradamind.example"


def _fresh_eur_quote(quote: dict, *, now: datetime | None = None) -> bool:
    raw_moment = quote.get("source_observed_at")
    try:
        moment = (datetime.fromisoformat(raw_moment.replace("Z", "+00:00"))
                  if isinstance(raw_moment, str) else raw_moment)
        if isinstance(moment, datetime) and moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        price = float(quote["price_eur"])
        age = (now or datetime.now(timezone.utc)) - moment
    except (TypeError, ValueError, KeyError):
        return False
    return (quote.get("quote_currency") == "EUR" and math.isfinite(price) and price > 0
            and timedelta(0) <= age <= timedelta(minutes=30))


def _choice_chronology_valid(completed_at: object, decided_at: object,
                             ordered_at: object, status: object,
                             *, now: datetime | None = None) -> bool:
    """Compare QA timestamps as UTC; legacy Paper order timestamps may be naive UTC.

    This only verifies the isolated fixture's chronology. It does not change the
    product's advice-link or order authorization rules. Unknown shapes fail closed.
    """
    if status != "completed":
        return False
    moments = (completed_at, decided_at, ordered_at)
    if not all(isinstance(value, datetime) for value in moments):
        return False
    completed, decided, ordered = (
        value.replace(tzinfo=timezone.utc) if value.tzinfo is None
        else value.astimezone(timezone.utc) for value in moments
    )
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return False
    current = current.astimezone(timezone.utc)
    return (completed < decided <= ordered
            and current - timedelta(days=30) <= decided <= current)


def _reviews_match_ledger_ids(reviews: list, ledger: list, side_by_order: dict) -> bool:
    buy_ledger_ids = {row[6] for row in ledger[1:]
                      if side_by_order.get(row[5]) == "buy"}
    sell_ledger_ids = {row[6] for row in ledger[1:]
                       if side_by_order.get(row[5]) == "sell"}
    return all(review[4] in buy_ledger_ids and review[5] in sell_ledger_ids
               and review[4] != review[5] for review in reviews)


def _exact_null_ledger_market_lineage(namespace: str, bots: list, orders: list,
                                      ledger: list, decisions: list, links: list) -> bool:
    """Allow the one old QA buy's NULL ledger market only through exact linked rows.

    All input rows are selected by the locked child user_id in _snapshot. The
    normal production Paper insert does not fill bot_ledger.market_id, so the
    market must instead be proved by the owner-bound order and advice link.
    This exception is limited to the failed protected run and its single buy.
    """
    if (namespace != EXACT_BUY_FAILURE_NAMESPACE
            or not NAMESPACE.fullmatch(namespace)
            or len(bots) != 1 or len(orders) != 1 or len(ledger) != 2
            or len(decisions) != 1 or len(links) != 1):
        return False
    bot, order, execution = bots[0], orders[0], ledger[1]
    return (execution[1] is None
            and execution[0] == bot[0]
            and execution[2] == "execute"
            and execution[5] == order[0]
            and order[1:3] == (bot[0], bot[1])
            and order[3:] == ("buy", "filled", "paper")
            and decisions[0][1:3] == (bot[1], "consider")
            and links[0] == (decisions[0][0], order[0], bot[1]))


def _snapshot_audit_categories(*, counts: dict, bots: list, setups: list,
                               strategies: list, orders: list, ledger: list,
                               portfolio: list, decisions: list, links: list,
                               reviews: list, market: tuple | None,
                               runs: list, namespace: str) -> list[str]:
    """Fixed, value-free categories for one quarantined QA child."""
    from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES

    if len(bots) != 1:
        return ["bot_scope"]
    bot = bots[0]
    order_ids = {row[0] for row in orders}
    buy_ids = {row[0] for row in orders if row[3] == "buy"}
    side_by_order = {row[0]: row[3] for row in orders}
    exact_null_market = _exact_null_ledger_market_lineage(
        namespace, bots, orders, ledger, decisions, links)
    checks = {
        "unexpected_rows": not any(counts.get(table, 0) for table in ZERO_TABLES + SIDE_TABLES),
        "row_cap": all(counts.get(table, 0) <= 8 for table in CHILD_TABLES),
        "bot_scope": (bot[2:5] == ("manual", False, False)
                      and float(bot[5] or 0) == 10 and float(bot[6] or 0) == 0),
        "market_scope": market == (bot[1],),
        "plan_scope": (len(setups) == len(strategies) == 1
                       and setups[0][1:] == (bot[1], namespace, "BTC")
                       and strategies[0][1:] == (setups[0][0], bot[1], namespace, "BTC")),
        "order_scope": (len(orders) <= 2
                        and all(row[1:3] == (bot[0], bot[1])
                                and row[4:] == ("filled", "paper") for row in orders)
                        and len({row[3] for row in orders}) == len(orders)
                        and all(row[3] in {"buy", "sell"} for row in orders)
                        and (not any(row[3] == "sell" for row in orders)
                             or len(buy_ids) == 1)),
        "funding_ledger": (bool(ledger) and len(ledger) <= 3
                           and len(ledger) == len(orders) + 1
                           and ledger[0][:3] == (bot[0], bot[1], "paper_initial_funding")
                           and float(ledger[0][3] or 0) == 10
                           and float(ledger[0][4] or 0) == 0
                           and ledger[0][5] is None),
        "execution_ledger": (
            all(row[0] == bot[0]
                and (row[1] == bot[1] or (row[1] is None and exact_null_market))
                and row[2] == "execute"
                and row[5] in order_ids
                and 0 < abs(float(row[3] or 0)) <= 10
                and 0 < abs(float(row[4] or 0)) <= 0.001
                and ((side_by_order[row[5]] == "buy" and float(row[3]) < 0
                      and float(row[4]) > 0)
                     or (side_by_order[row[5]] == "sell" and float(row[3]) > 0
                         and float(row[4]) < 0)) for row in ledger[1:])
            and {row[5] for row in ledger[1:]} == order_ids),
        "execution_rows": (counts.get("bot_executions", 0) == len(orders)
                           and counts.get("finn_trade_order_context", 0) <= len(orders)),
        "portfolio_scope": (
            len(portfolio) == 1 and portfolio[0][:2] == (bot[0], "BTC")
            and 0 <= float(portfolio[0][2] or 0) <= 20
            and 0 <= float(portfolio[0][3] or 0) <= 0.001
            and abs(float(portfolio[0][2] or 0)
                    - sum(float(row[3] or 0) for row in ledger)) <= 0.02
            and abs(float(portfolio[0][3] or 0)
                    - sum(float(row[4] or 0) for row in ledger)) <= 1e-8),
        "decision_link": (
            len(decisions) <= 1 and len(links) <= 1
            and all(row[1:3] == (bot[1], "consider")
                    and row[3] in {run[0] for run in runs} for row in decisions)
            and len(links) == len(buy_ids)
            and all(decisions and row[0] == decisions[0][0]
                    and row[1] in buy_ids and row[2] == bot[1] for row in links)),
        "review_scope": (len(reviews) <= 1
                         and all(row[1:4] == (bot[0], "BTC", "paper") for row in reviews)
                         and _reviews_match_ledger_ids(reviews, ledger, side_by_order)),
        "run_scope": (len(runs) <= 2
                      and all(row[1] in TERMINAL_STATUSES for row in runs)),
    }
    return [name for name, passed in checks.items() if not passed]


@contextmanager
def _guard_manual_exchange(attempts: list):
    """Block the direct BotService exchange path in this isolated QA process."""
    from backend.services.exchange_service import ExchangeService

    original_client = ExchangeService.__dict__["get_client"]
    original_order = ExchangeService.__dict__["create_order"]

    async def blocked(*_args, **_kwargs):
        attempts.append(True)
        raise RuntimeError("advice_paper_fixture_unsafe")

    ExchangeService.get_client = staticmethod(blocked)
    ExchangeService.create_order = staticmethod(blocked)
    try:
        yield
    finally:
        ExchangeService.get_client = original_client
        ExchangeService.create_order = original_order


def _source() -> int:
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id FROM trading_markets WHERE asset_symbol='BTC'
                           AND quote_currency='EUR' AND venue='BINANCE'
                           AND is_active=TRUE""")
            rows = cur.fetchall()
        if len(rows) != 1:
            raise RuntimeError("advice_paper_market_unavailable")
        return int(rows[0][0])
    finally:
        conn.rollback()
        conn.close()


def _seed(namespace: str, origin_sha: str, bound: int, market_id: int) -> tuple[int, int]:
    from backend.utils.auth_utils import hash_password

    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s FOR SHARE", (bound,))
            parent = cur.fetchone()
            if (not parent or parent[0] != "user" or parent[1] is not True
                    or (parent[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (bound,))
            if cur.fetchone()[0]:
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("""SELECT id FROM trading_markets WHERE id=%s AND asset_symbol='BTC'
                           AND quote_currency='EUR' AND venue='BINANCE' AND is_active=TRUE""",
                        (market_id,))
            if cur.fetchone() != (market_id,):
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("""INSERT INTO users (email,password_hash,role,is_active,ai_preferences)
                           VALUES (%s,%s,'user',FALSE,%s::jsonb) RETURNING id""",
                        (_email(namespace), hash_password(secrets.token_urlsafe(48)),
                         json.dumps({"qa_fixture": MARKER, "qa_namespace": namespace,
                                     "qa_bound_owner": bound, "qa_release_sha": origin_sha})))
            child = int(cur.fetchone()[0])
            cur.execute("""INSERT INTO setups
                           (user_id,name,symbol,market_id,timeframe,setup_type,
                            created_at,last_validated)
                           VALUES (%s,%s,'BTC',%s,'1D','trade',NOW(),NOW()) RETURNING id""",
                        (child, namespace, market_id))
            setup_id = int(cur.fetchone()[0])
            cur.execute("""INSERT INTO strategies
                           (user_id,setup_id,name,symbol,market_id,timeframe,setup_type,
                            execution_mode,base_amount,data,created_at)
                           VALUES (%s,%s,%s,'BTC',%s,'1D','trade','fixed',5,
                                   '{"price_currency":"EUR","price_currency_confirmed":true}'::jsonb,
                                   NOW()) RETURNING id""",
                        (child, setup_id, namespace, market_id))
            strategy_id = int(cur.fetchone()[0])
            cur.execute("""INSERT INTO bot_configs
                           (user_id,strategy_id,market_id,cadence,symbol,name,mode,is_live,
                            is_active,risk_profile,budget_total_eur,budget_daily_limit_eur,
                            budget_min_order_eur,budget_max_order_eur,max_asset_exposure_pct,
                            base_currency,paper_initial_cash_eur,created_at,updated_at)
                           VALUES (%s,%s,%s,'daily','BTC',%s,'manual',FALSE,TRUE,
                                   'balanced',10,10,1,10,100,'EUR',0,NOW(),NOW()) RETURNING id""",
                        (child, strategy_id, market_id, namespace))
            bot = int(cur.fetchone()[0])
            cur.execute("""INSERT INTO bot_ledger
                           (user_id,bot_id,market_id,entry_type,symbol,cash_delta_eur,
                            qty_delta,note,meta,ts)
                           VALUES (%s,%s,%s,'paper_initial_funding','BTC',10,0,
                                   'Protected QA virtual cash','{"source":"protected_qa"}'::jsonb,
                                   NOW())""", (child, bot, market_id))
            cur.execute("""INSERT INTO bot_portfolios
                           (bot_id,user_id,symbol,cash_eur,position_qty,
                            invested_eur,avg_entry,realized_pnl_eur)
                           VALUES (%s,%s,'BTC',10,0,0,0,0)""",
                        (bot, child))
        conn.commit()
        return child, bot
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _deactivate(namespace: str, origin_sha: str, bound: int,
                child: int, bot: int) -> None:
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT email,role,is_active,ai_preferences FROM users
                           WHERE id=%s FOR UPDATE""", (child,))
            row = cur.fetchone()
            if (not row or row[0] != _email(namespace) or row[1] != "user"
                    or row[2] is not False
                    or (row[3] or {}).get("qa_fixture") != MARKER
                    or (row[3] or {}).get("qa_namespace") != namespace
                    or (row[3] or {}).get("qa_release_sha") != origin_sha
                    or (row[3] or {}).get("qa_bound_owner") != bound):
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("""SELECT is_live FROM bot_configs
                           WHERE id=%s AND user_id=%s FOR UPDATE""", (bot, child))
            bot_row = cur.fetchone()
            if not bot_row or bot_row[0] is not False:
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("""UPDATE bot_configs SET is_active=FALSE
                           WHERE id=%s AND user_id=%s""", (bot, child))
            if cur.rowcount != 1:
                raise RuntimeError("advice_paper_fixture_unsafe")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _worker_invisible(child: int) -> bool:
    from backend.engine.trading_bot_execution import _get_active_bots

    conn = fixture._connection()
    try:
        return _get_active_bots(conn, child) == []
    finally:
        conn.rollback()
        conn.close()


async def _coach(child: int) -> tuple[str, str, dict]:
    from backend.celery_task.finn_v2_task import _process_finn_v2_run
    from backend.infrastructure.database import async_session_factory
    from backend.schemas.finn_v2_schema import AgentRunRequest
    from backend.services.finn_v2_gateway_service import FinnV2GatewayService
    from sqlalchemy import text

    async with async_session_factory() as session:
        run = await FinnV2GatewayService(session).create_run(
            user_id=child, request=AgentRunRequest(
                message="Wat vind je van mijn BTC/EUR Paper-setup? Geef één controlepunt; lees alleen.",
                transport="chat", workspace_hints={"symbol": "BTC", "market_id": None},
                client_context={"surface": "qa_advice_paper_result"}),
            request_path="/api/assistant/chat", request_id=f"qa-advice-{uuid.uuid4().hex}")
        await session.commit()
        run_id = run.id
    await asyncio.wait_for(_process_finn_v2_run(
        run_id=run_id, owner=f"qa-advice:{uuid.uuid4().hex}"), timeout=90)
    async with async_session_factory() as session:
        row = (await session.execute(text("""SELECT status,conversation_id,response_json
            FROM finn_v2_runs WHERE id=:id AND user_id=:owner"""),
            {"id": run_id, "owner": child})).mappings().one()
        return run_id, row["status"], dict(row["response_json"] or {})


async def _choice(child: int, run_id: str, market_id: int) -> str:
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_advice_learning_service import FinnAdviceLearningService

    key = f"qa-advice-{uuid.uuid4().hex}"
    async with async_session_factory() as session:
        result = await FinnAdviceLearningService(session).record_decision(
            user_id=child, source_run_id=run_id, market_id=market_id,
            choice="consider", idempotency_key=key)
        if result.get("already_recorded") or result.get("trading_pair") != PAIR:
            raise RuntimeError("advice_paper_choice_failed")
        decision = result["id"]
    async with async_session_factory() as session:
        replay = await FinnAdviceLearningService(session).record_decision(
            user_id=child, source_run_id=run_id, market_id=market_id,
            choice="consider", idempotency_key=key)
    if (replay.get("id") != decision or replay.get("already_recorded") is not True):
        raise RuntimeError("advice_paper_choice_failed")
    return decision


async def _paper_order(child: int, bot: int, market_id: int, *, side: str,
                       quantity: float, amount: float, advice_id: str | None = None) -> dict:
    from backend.infrastructure.database import async_session_factory
    from backend.schemas.bot_schema import BotManualOrderSchema
    from backend.services.bot_service import BotService

    key = f"qa-paper-{uuid.uuid4().hex}"
    async with async_session_factory() as session:
        service = BotService(session)
        quote = await service.get_paper_price_eur(child, bot)
        if not _fresh_eur_quote(quote):
            raise RuntimeError("advice_paper_quote_unavailable")
        price = float(quote["price_eur"])
        payload = BotManualOrderSchema(
            bot_id=bot, symbol="BTC", side=side, quantity=quantity,
            price=price, price_currency="EUR", value_eur=amount,
            idempotency_key=key, advice_decision_id=advice_id)
        preview = await service.preview_manual_order(payload, child)
        if (preview.get("ok") is not True or preview.get("blocked")
                or preview.get("is_live") is not False
                or (preview.get("draft") or {}).get("paper_or_live") != "paper"
                or preview.get("price_currency") != "EUR"
                or not preview.get("paper_preview_token")
                or float(preview.get("gross_eur") or 0) > 10):
            raise RuntimeError("advice_paper_preview_failed")
        payload.quantity = float(preview["quantity"])
        payload.price = float(preview["price"])
        payload.value_eur = float(preview["gross_eur"])
        payload.paper_preview_token = preview["paper_preview_token"]
        current_bot = await service.repository.get_bot_config(child, bot)
        if (not current_bot or current_bot.get("is_live") is not False
                or current_bot.get("mode") != "manual"
                or current_bot.get("is_active") is not True
                or current_bot.get("market_id") != market_id):
            raise RuntimeError("advice_paper_fixture_unsafe")
        result = await service.create_manual_order(payload, child)
        if (result.get("status") != "filled" or result.get("duplicate")
                or result.get("mode") != "manual"):
            raise RuntimeError("advice_paper_buy_failed" if side == "buy"
                               else "advice_paper_sell_failed")
        return result


async def _position(child: int, bot: int) -> float:
    from backend.infrastructure.database import async_session_factory
    from sqlalchemy import text
    async with async_session_factory() as session:
        row = (await session.execute(text("""SELECT position_qty FROM bot_portfolios
            WHERE user_id=:child AND bot_id=:bot AND symbol='BTC'"""),
            {"child": child, "bot": bot})).first()
        return float(row[0]) if row else 0.0


def _verify_buy(child: int, bot: int, market_id: int,
                decision: str, order_id: int) -> None:
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT o.side,o.status,o.execution_environment,o.market_id,
                                  COUNT(DISTINCT e.id),COUNT(DISTINCT l.id),COUNT(DISTINCT x.decision_id)
                           FROM bot_orders o
                           LEFT JOIN bot_executions e ON e.bot_order_id=o.id AND e.user_id=o.user_id
                           LEFT JOIN bot_ledger l ON l.order_id=o.id AND l.user_id=o.user_id
                           LEFT JOIN finn_advice_trade_links x ON x.order_id=o.id AND x.user_id=o.user_id
                           WHERE o.id=%s AND o.user_id=%s AND o.bot_id=%s
                           GROUP BY o.side,o.status,o.execution_environment,o.market_id""",
                        (order_id, child, bot))
            row = cur.fetchone()
            cur.execute("""SELECT decision_id,market_id FROM finn_advice_trade_links
                           WHERE user_id=%s AND order_id=%s""", (child, order_id))
            links = cur.fetchall()
            cur.execute("""SELECT d.market_id,d.choice,d.decided_at,r.completed_at,
                                  r.status,o.created_at
                           FROM finn_advice_decisions d
                           JOIN finn_v2_runs r ON r.id=d.source_run_id AND r.user_id=d.user_id
                           JOIN bot_orders o ON o.id=%s AND o.user_id=d.user_id
                           WHERE d.id=%s AND d.user_id=%s""", (order_id, decision, child))
            choice = cur.fetchone()
            clocks_valid = bool(choice and choice[0:2] == (market_id, "consider")
                                and _choice_chronology_valid(
                                    choice[3], choice[2], choice[5], choice[4]))
            if (row != ("buy", "filled", "paper", market_id, 1, 1, 1)
                    or links != [(decision, market_id)] or not clocks_valid):
                raise RuntimeError("advice_paper_buy_failed")
    finally:
        conn.rollback()
        conn.close()


def _edited_analysis_lesson(result: dict) -> str:
    """Use only a cited, provider-generated suggestion; simulate a visible edit."""
    analysis = result.get("analysis") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("status") != "ready" or not isinstance(analysis, dict):
        raise RuntimeError("advice_paper_analysis_failed")
    observations = analysis.get("observations")
    suggestion = analysis.get("suggested_lesson")
    if (analysis.get("analysis_source") != "ai_generated"
            or not isinstance(observations, list)
            or not any(isinstance(row, dict)
                       and isinstance(row.get("evidence_ids"), list)
                       and "finn_advice:choice" in row["evidence_ids"]
                       for row in observations)
            or not isinstance(suggestion, str)
            or not suggestion.strip()
            or len(suggestion) > 350):
        raise RuntimeError("advice_paper_analysis_failed")
    edited = "Mijn eigen controle: " + suggestion.strip()[:320]
    if edited == suggestion.strip() or len(edited) > 500:
        raise RuntimeError("advice_paper_analysis_failed")
    return edited


async def _review(child: int, decision: str) -> str:
    from backend.scripts.probe_protected_closed_paper_review import _process_review_for_fixture
    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_closed_trade_reflection_service import FinnClosedTradeReflectionService
    from backend.services.finn_trade_review_service import FinnTradeReviewService
    from backend.services.finn_trade_analysis_service import FinnTradeAnalysisService

    await asyncio.to_thread(_process_review_for_fixture, child)
    async with async_session_factory() as session:
        listing = await FinnTradeReviewService(session).list_reviews(child, limit=10)
        items = listing.get("items") or []
        if len(items) != 1:
            raise RuntimeError("advice_paper_review_failed")
        review_id = int(items[0]["id"])
        detail = await FinnClosedTradeReflectionService(session).review(child, review_id)
        advice = ((detail.get("review") or {}).get("finn_advice_outcome") or {})
        if (detail.get("status") != "ready"
                or advice.get("decision_id") != decision
                or advice.get("choice") != "consider"
                or advice.get("trading_pair") != PAIR):
            raise RuntimeError("advice_paper_review_failed")
        analysis_service = FinnTradeAnalysisService(session)
        first = await analysis_service.analyze(child, review_id)
        edited = _edited_analysis_lesson(first)
        cached = await analysis_service.analyze(child, review_id)
        verified = await FinnTradeReviewService(session).get_review(child, review_id)
        if (not isinstance(cached, dict) or cached.get("status") != "ready"
                or cached.get("analysis") != first.get("analysis")
                or not verified.get("analysis_model")):
            raise RuntimeError("advice_paper_analysis_failed")
        await FinnTradeReviewService(session).set_lesson(child, review_id, edited)
        reread = await FinnTradeReviewService(session).get_review(child, review_id)
        lesson = reread.get("lesson") or {}
        if lesson.get("status") != "active" or lesson.get("lesson_text") != edited:
            raise RuntimeError("advice_paper_lesson_failed")
        return edited


def _snapshot(namespace: str, origin_sha: str, bound: int, *, conn=None,
              diagnose: bool = False) -> dict:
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
                raise RuntimeError("advice_paper_fixture_unsafe")
            child, email, role, active, prefs = rows[0]
            if (email != _email(namespace) or role != "user" or active is not False
                    or (prefs or {}).get("qa_fixture") != MARKER
                    or (prefs or {}).get("qa_namespace") != namespace
                    or (prefs or {}).get("qa_bound_owner") != bound
                    or (prefs or {}).get("qa_release_sha") != origin_sha):
                raise RuntimeError("advice_paper_fixture_unsafe")
            counts = {}
            for table in ZERO_TABLES + CHILD_TABLES + SIDE_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
                    counts[table] = int(cur.fetchone()[0])
            cur.execute("""SELECT id,market_id,mode,is_live,is_active,budget_total_eur,
                                  paper_initial_cash_eur
                           FROM bot_configs WHERE user_id=%s""", (child,))
            bots = cur.fetchall()
            cur.execute("SELECT id,market_id,name,symbol FROM setups WHERE user_id=%s", (child,))
            setups = cur.fetchall()
            cur.execute("""SELECT id,setup_id,market_id,name,symbol
                           FROM strategies WHERE user_id=%s""", (child,))
            strategies = cur.fetchall()
            cur.execute("""SELECT id,bot_id,market_id,side,status,execution_environment
                           FROM bot_orders WHERE user_id=%s ORDER BY id""", (child,))
            orders = cur.fetchall()
            cur.execute("""SELECT bot_id,market_id,entry_type,cash_delta_eur,qty_delta,order_id,id
                           FROM bot_ledger WHERE user_id=%s ORDER BY id""", (child,))
            ledger = cur.fetchall()
            cur.execute("""SELECT bot_id,symbol,cash_eur,position_qty
                           FROM bot_portfolios WHERE user_id=%s""", (child,))
            portfolio = cur.fetchall()
            cur.execute("""SELECT id,market_id,choice,source_run_id
                           FROM finn_advice_decisions WHERE user_id=%s""", (child,))
            decisions = cur.fetchall()
            cur.execute("""SELECT decision_id,order_id,market_id
                           FROM finn_advice_trade_links WHERE user_id=%s""", (child,))
            links = cur.fetchall()
            cur.execute("""SELECT id,bot_id,symbol,execution_environment,
                                  opening_ledger_id,closing_ledger_id
                           FROM finn_trade_reviews WHERE user_id=%s""", (child,))
            reviews = cur.fetchall()
            cur.execute("""SELECT id FROM trading_markets WHERE id=%s AND asset_symbol='BTC'
                           AND quote_currency='EUR' AND venue='BINANCE'""",
                        (bots[0][1] if len(bots) == 1 else -1,))
            market = cur.fetchone()
            cur.execute("SELECT id,status FROM finn_v2_runs WHERE user_id=%s", (child,))
            runs = cur.fetchall()
            from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES
            order_ids = {o[0] for o in orders}
            buy_ids = {o[0] for o in orders if o[3] == "buy"}
            side_by_order = {o[0]: o[3] for o in orders}
            exact_null_market = _exact_null_ledger_market_lineage(
                namespace, bots, orders, ledger, decisions, links)
            safe = (not any(counts.get(table, 0) for table in ZERO_TABLES + SIDE_TABLES)
                    and all(counts.get(table, 0) <= 8 for table in CHILD_TABLES)
                    and len(bots) == 1 and bots[0][2:5] == ("manual", False, False)
                    and float(bots[0][5] or 0) == 10
                    and float(bots[0][6] or 0) == 0
                    and market == (bots[0][1],)
                    and len(setups) == len(strategies) == 1
                    and setups[0][1:] == (bots[0][1], namespace, "BTC")
                    and strategies[0][1:] == (setups[0][0], bots[0][1], namespace, "BTC")
                    and len(orders) <= 2
                    and all(o[1:3] == (bots[0][0], bots[0][1])
                            and o[4:] == ("filled", "paper")
                            for o in orders)
                    and len({o[3] for o in orders}) == len(orders)
                    and all(o[3] in {"buy", "sell"} for o in orders)
                    and (not any(o[3] == "sell" for o in orders) or len(buy_ids) == 1)
                    and len(ledger) <= 3
                    and len(ledger) == len(orders) + 1
                    and ledger[0][:3] == (bots[0][0], bots[0][1], "paper_initial_funding")
                    and float(ledger[0][3] or 0) == 10
                    and float(ledger[0][4] or 0) == 0 and ledger[0][5] is None
                    and all(l[0] == bots[0][0]
                            and (l[1] == bots[0][1]
                                 or (l[1] is None and exact_null_market))
                            and l[2] == "execute" and l[5] in order_ids
                            and 0 < abs(float(l[3] or 0)) <= 10
                            and 0 < abs(float(l[4] or 0)) <= 0.001
                            and ((side_by_order[l[5]] == "buy"
                                  and float(l[3]) < 0 and float(l[4]) > 0)
                                 or (side_by_order[l[5]] == "sell"
                                     and float(l[3]) > 0 and float(l[4]) < 0))
                            for l in ledger[1:])
                    and {l[5] for l in ledger[1:]} == order_ids
                    and counts.get("bot_executions", 0) == len(orders)
                    and counts.get("finn_trade_order_context", 0) <= len(orders)
                    and len(portfolio) == 1
                    and portfolio[0][:2] == (bots[0][0], "BTC")
                    and 0 <= float(portfolio[0][2] or 0) <= 20
                    and 0 <= float(portfolio[0][3] or 0) <= 0.001
                    and abs(float(portfolio[0][2] or 0)
                            - sum(float(l[3] or 0) for l in ledger)) <= 0.02
                    and abs(float(portfolio[0][3] or 0)
                            - sum(float(l[4] or 0) for l in ledger)) <= 1e-8
                    and len(decisions) <= 1 and len(links) <= 1
                    and all(d[1:3] == (bots[0][1], "consider")
                            and d[3] in {r[0] for r in runs} for d in decisions)
                    and len(links) == len(buy_ids)
                    and all(decisions and l[0] == decisions[0][0]
                            and l[1] in buy_ids
                            and l[2] == bots[0][1] for l in links)
                    and len(reviews) <= 1
                    and all(r[1:4] == (bots[0][0], "BTC", "paper")
                            for r in reviews)
                    and _reviews_match_ledger_ids(reviews, ledger, side_by_order)
                    and len(runs) <= 2
                    and all(r[1] in TERMINAL_STATUSES for r in runs))
            audit_categories = None
            buy_observation = None
            if diagnose and namespace.startswith(EXACT_BUY_FAILURE_PREFIX):
                try:
                    audit_categories = _snapshot_audit_categories(
                        counts=counts, bots=bots, setups=setups, strategies=strategies,
                        orders=orders, ledger=ledger, portfolio=portfolio,
                        decisions=decisions, links=links, reviews=reviews,
                        market=market, runs=runs, namespace=namespace)
                except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError):
                    audit_categories = ["unclassified_guard"]
                if not safe and not audit_categories:
                    audit_categories = ["unclassified_guard"]
                if len(orders) == 1 and len(bots) == 1:
                    order = orders[0]
                    cur.execute("""SELECT COUNT(DISTINCT e.id),COUNT(DISTINCT l.id),
                                          COUNT(DISTINCT x.decision_id)
                                   FROM bot_orders o
                                   LEFT JOIN bot_executions e ON e.bot_order_id=o.id
                                     AND e.user_id=o.user_id
                                   LEFT JOIN bot_ledger l ON l.order_id=o.id
                                     AND l.user_id=o.user_id
                                   LEFT JOIN finn_advice_trade_links x ON x.order_id=o.id
                                     AND x.user_id=o.user_id
                                   WHERE o.id=%s AND o.user_id=%s AND o.bot_id=%s""",
                                (order[0], child, bots[0][0]))
                    linked = cur.fetchone()
                    cur.execute("""SELECT d.market_id,d.choice,d.decided_at,
                                          r.completed_at,r.status,o.created_at
                                   FROM finn_advice_decisions d
                                   JOIN finn_v2_runs r ON r.id=d.source_run_id
                                     AND r.user_id=d.user_id
                                   JOIN bot_orders o ON o.id=%s AND o.user_id=d.user_id
                                   WHERE d.user_id=%s""", (order[0], child))
                    choices = cur.fetchall()
                    chronology = bool(
                        len(choices) == 1 and choices[0][0:2] == (bots[0][1], "consider")
                        and _choice_chronology_valid(
                            choices[0][3], choices[0][2], choices[0][5], choices[0][4]))
                    buy_observation = {
                        "order_side": order[3] if order[3] in {"buy", "sell"} else "other",
                        "order_status": order[4] if order[4] in {"filled", "sending", "failed"} else "other",
                        "environment": order[5] if order[5] in {"paper", "live"} else "other",
                        "market_match": order[2] == bots[0][1],
                        "linked_execution_ledger_decision": linked == (1, 1, 1),
                        "choice_chronology": chronology,
                        "execution_market_state": (
                            "exact" if len(ledger) == 2 and ledger[1][1] == bots[0][1]
                            else "legacy_null_exact_link" if exact_null_market
                            else "null_unverified" if len(ledger) == 2
                            and ledger[1][1] is None else "other"),
                    }
            return {"exists": True, "safe": safe, "child": child,
                    "bot": bots[0][0] if len(bots) == 1 else None,
                    "orders": len(orders), "audit_categories": audit_categories,
                    "buy_observation": buy_observation}
    finally:
        if owned:
            conn.rollback()
            conn.close()


def _origin(namespace: str, current_sha: str, bound: int) -> str:
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT email,role,is_active,ai_preferences FROM users
                           WHERE ai_preferences->>'qa_namespace'=%s OR email=%s""",
                        (namespace, _email(namespace)))
            rows = cur.fetchall()
        if not rows:
            return current_sha
        if len(rows) != 1:
            raise RuntimeError("advice_paper_fixture_unsafe")
        email, role, active, prefs = rows[0]
        origin = (prefs or {}).get("qa_release_sha")
        if (email != _email(namespace) or role != "user" or active is not False
                or (prefs or {}).get("qa_fixture") != MARKER
                or (prefs or {}).get("qa_namespace") != namespace
                or (prefs or {}).get("qa_bound_owner") != bound
                or not isinstance(origin, str)
                or not re.fullmatch(r"[0-9a-f]{40}", origin)
                or origin[:8] != namespace.split("-")[3]):
            raise RuntimeError("advice_paper_fixture_unsafe")
        return origin
    finally:
        conn.rollback()
        conn.close()


def _cleanup(namespace: str, origin_sha: str, bound: int) -> None:
    conn = fixture._connection()
    try:
        state = _snapshot(namespace, origin_sha, bound, conn=conn)
        if not state["exists"] or not state["safe"]:
            raise RuntimeError("advice_paper_fixture_unsafe")
        with conn.cursor() as cur:
            cur.execute("""SELECT id,role,is_active,ai_preferences FROM users
                           WHERE id=%s FOR UPDATE""", (state["child"],))
            row = cur.fetchone()
            if (not row or row[1] != "user" or row[2] is not False
                    or (row[3] or {}).get("qa_fixture") != MARKER
                    or (row[3] or {}).get("qa_namespace") != namespace
                    or (row[3] or {}).get("qa_release_sha") != origin_sha
                    or (row[3] or {}).get("qa_bound_owner") != bound):
                raise RuntimeError("advice_paper_fixture_unsafe")
            cur.execute("""SELECT id,is_live,is_active FROM bot_configs
                           WHERE user_id=%s FOR UPDATE""", (state["child"],))
            if cur.fetchall() != [(state["bot"], False, False)]:
                raise RuntimeError("advice_paper_fixture_unsafe")
            for table in ZERO_TABLES + SIDE_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (state["child"],))
                    if cur.fetchone()[0]:
                        raise RuntimeError("advice_paper_fixture_unsafe")
            for table in CHILD_TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"DELETE FROM {table} WHERE user_id=%s", (state["child"],))
            cur.execute("DELETE FROM users WHERE id=%s AND is_active=FALSE", (state["child"],))
            if cur.rowcount != 1:
                raise RuntimeError("advice_paper_fixture_unsafe")
        conn.commit()
    except Exception:
        conn.rollback()
        raise RuntimeError("advice_paper_cleanup_failed") from None
    finally:
        conn.close()
    if _snapshot(namespace, origin_sha, bound)["exists"]:
        raise RuntimeError("advice_paper_cleanup_failed")


async def _case(namespace: str, origin_sha: str, bound: int,
                live_attempts: list) -> dict:
    from backend.scripts.probe_protected_closed_paper_review import _fixture_review_rollout
    from backend.scripts.probe_protected_confirmed_lesson_pairs import _turn as pair_turn
    market_id = _source()
    child, bot = _seed(namespace, origin_sha, bound, market_id)
    passed = False
    stage = "coach"
    try:
        if not _worker_invisible(child):
            raise RuntimeError("advice_paper_fixture_unsafe")
        run_id, status, response = await _coach(child)
        if (status != "completed" or response.get("verifier_status") != "passed"
                or response.get("mode") != "READ"
                or response.get("proposal_id")
                or response.get("confirmation_required") is True
                or (response.get("advice_capture") or {}).get("market_id") != market_id):
            raise RuntimeError("advice_paper_capture_missing")
        stage = "choice"
        decision = await _choice(child, run_id, market_id)
        stage = "buy"
        with _fixture_review_rollout(child):
            buy = await _paper_order(child, bot, market_id, side="buy", quantity=0.00005,
                                     amount=5.0, advice_id=decision)
            _verify_buy(child, bot, market_id, decision, int(buy["order_id"]))
            qty = await _position(child, bot)
            if qty <= 0:
                raise RuntimeError("advice_paper_buy_failed")
            stage = "sell"
            await _paper_order(child, bot, market_id, side="sell", quantity=qty, amount=5.0)
        if abs(await _position(child, bot)) > 1e-8:
            raise RuntimeError("advice_paper_sell_failed")
        stage = "review"
        with _fixture_review_rollout(child):
            confirmed_lesson = await _review(child, decision)
        if live_attempts:
            raise RuntimeError("advice_paper_fixture_unsafe")
        stage = "pair_isolation"
        with _fixture_review_rollout(child):
            other_pair = await pair_turn(child, "BTC/USDT")
        scope = other_pair.get("personal_scope") or {}
        rows = other_pair.get("lesson_rows") or []
        lessons = ((rows[0].get("data") or {}).get("lessons") or []) if len(rows) == 1 else []
        if (other_pair.get("status") != "completed" or other_pair.get("proposal")
                or other_pair.get("execute_allowed")
                or scope.get("asset") != "BTC" or scope.get("pair") != "BTC/USDT"
                or scope.get("market_scope") != "exact"
                or len(rows) != 1 or rows[0].get("status") != "completed"
                or lessons or confirmed_lesson in (other_pair.get("text") or "")
                or live_attempts):
            raise RuntimeError("advice_paper_pair_isolation_failed")
        passed = True
        return {"result": "PASS", "advice_captured": True,
                "explicit_choice": True, "paper_orders": 2,
                "linked_review": True, "analysis_choice_cited": True,
                "analysis_cache_replayed": True, "edited_lesson_confirmed": True,
                "other_pair_isolated": True}
    except Exception as error:
        code = str(error)
        return {"result": "FAIL", "reason": code if code in ALLOWED_ERRORS
                else "advice_paper_runtime_failed", "failure_stage": stage}
    finally:
        _deactivate(namespace, origin_sha, bound, child, bot)
        if passed:
            _cleanup(namespace, origin_sha, bound)


def run(namespace: str, current_sha: str) -> dict:
    bound = _bound(namespace, current_sha, action="run")
    from backend.infrastructure.database import engine
    from backend.scripts.probe_protected_paper_exit_reconciliation import _guard_live_exchange

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        with _guard_live_exchange() as live_attempts, _guard_manual_exchange(live_attempts):
            result = loop.run_until_complete(_case(namespace, current_sha, bound,
                                                   live_attempts))
            result["live_calls"] = len(live_attempts)
            result["fixture_state"] = ("cleaned" if result["result"] == "PASS"
                                       else "quarantined_inactive")
            return result
    finally:
        loop.run_until_complete(engine.dispose())
        loop.close()
        asyncio.set_event_loop(None)


def audit(namespace: str, current_sha: str) -> dict:
    bound = _bound(namespace, current_sha, action="audit")
    origin = _origin(namespace, current_sha, bound)
    state = _snapshot(namespace, origin, bound, diagnose=True)
    result = {"state": "QUARANTINED_INACTIVE" if state["exists"]
              else "NO_RETAINED_FIXTURE", "safe_to_cleanup": state["safe"],
              "order_count": state.get("orders")}
    if namespace.startswith(EXACT_BUY_FAILURE_PREFIX) and state["exists"]:
        result["failed_checks"] = state.get("audit_categories") or []
        if state.get("buy_observation") is not None:
            result["buy_observation"] = state["buy_observation"]
    return result


def cleanup(namespace: str, current_sha: str) -> dict:
    bound = _bound(namespace, current_sha, action="cleanup")
    origin = _origin(namespace, current_sha, bound)
    _cleanup(namespace, origin, bound)
    return {"state": "CLEANED", "cleanup_verified": True}
