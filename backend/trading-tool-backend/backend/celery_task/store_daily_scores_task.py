import logging
import json
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from celery import shared_task

from backend.utils.db import get_db_connection
from backend.utils.scoring_utils import generate_scores_db

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

RULE_BASED_SCORES_LEASE_KEY = "task-lease:run_rule_based_daily_scores"
RULE_BASED_SCORES_LEASE_SECONDS = 30 * 60
SCORE_OWNER_LOCK_NAMESPACE = 271024


def _jsonb(value):
    """Zorgt dat we altijd geldige JSON naar jsonb casten."""
    return json.dumps(value or [], ensure_ascii=False)


def _confirmed_component_score(result):
    """Do not persist the score engine's display fallback as trading evidence."""
    score = result.get("total_score")
    contributions = result.get("scores") or {}
    if not isinstance(contributions, dict) or type(score) not in {int, float} or not math.isfinite(score):
        return None
    if not 0 <= score <= 100:
        return None
    if not any(
        isinstance(entry, dict)
        and type(entry.get("weight")) in {int, float}
        and math.isfinite(entry["weight"])
        and entry["weight"] > 0
        for entry in contributions.values()
    ):
        return None
    return score


def _broker_client():
    broker_url = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
    import redis

    return redis.from_url(broker_url, socket_connect_timeout=1, socket_timeout=1)


def _try_acquire_rule_based_scores_lease() -> object | None:
    try:
        client = _broker_client()
        acquired = bool(
            client.set(
                RULE_BASED_SCORES_LEASE_KEY,
                "1",
                nx=True,
                ex=RULE_BASED_SCORES_LEASE_SECONDS,
            )
        )
        if acquired:
            return client
        client.close()
    except Exception as exc:
        logger.warning("⚠️ Kon rule-based-scores lease niet claimen: %s", exc)
    return None


def _release_rule_based_scores_lease(client) -> None:
    if client is None:
        return
    try:
        client.delete(RULE_BASED_SCORES_LEASE_KEY)
    except Exception as exc:
        logger.warning("⚠️ Kon rule-based-scores lease niet vrijgeven: %s", exc)
    finally:
        try:
            client.close()
        except Exception:
            pass


# =========================================================
# 1️⃣ BUILD DAILY SCORES (RULE-BASED) — PER USER
# =========================================================
def build_daily_scores_for_user(user_id: int, symbols: list[str] | None = None,
                                *, publish_feed: bool = True):
    """
    Bouwt daily_scores voor de assets in de watchlist van de user.
    """
    logger.info(f"🧮 Daily scores bouwen voor watchlist van user_id={user_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("❌ Geen DB-verbinding")
        return

    saved_symbols = []
    try:
        # The periodic sweep, onboarding, history repair and market-refresh
        # handoff all write the same daily score row. Serialize them per owner
        # before reading any sources, through the final UPSERT/commit, so an
        # older calculation cannot finish after and replace newer evidence.
        # A session lock survives the commits below and is released when this
        # dedicated connection closes. Do not hold an open transaction while
        # the score engine reads other connections for every symbol.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_lock(%s, %s)",
                (SCORE_OWNER_LOCK_NAMESPACE, int(user_id)),
            )
        conn.commit()
        # 1. Haal watchlist op
        if symbols is None:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT symbol FROM watchlists WHERE user_id = %s
                    UNION SELECT symbol FROM setups WHERE user_id = %s
                    UNION SELECT symbol FROM user_indicator_configs
                          WHERE user_id = %s AND enabled = TRUE AND symbol IS NOT NULL
                            AND market_id IS NULL
                """, (user_id, user_id, user_id))
                watchlist = [str(row[0]).upper() for row in cur.fetchall() if row[0]]
            conn.commit()
        else:
            watchlist = list(dict.fromkeys(str(item).strip().upper() for item in symbols if item))

        # 2. Als er geen watchlist is, doen we een fallback naar BTC (of niks?)
        if not watchlist and symbols is None:
            logger.info(f"ℹ️ Geen watchlist voor user {user_id}. Gebruik BTC als fallback.")
            watchlist = ["BTC"]

        calculated = []
        for symbol in watchlist:
            logger.info(f"🔍 Scannen van asset {symbol} voor user {user_id}")
            
            macro = generate_scores_db("macro", user_id=user_id, symbol=symbol)
            technical = generate_scores_db("technical", user_id=user_id, symbol=symbol)
            market = generate_scores_db("market", user_id=user_id, symbol=symbol)

            # The score engine returns a display fallback of 10 when there
            # are no scored indicators. Persist NULL instead: an automated
            # Smart DCA decision must distinguish missing evidence from 10.
            macro_score = _confirmed_component_score(macro)
            technical_score = _confirmed_component_score(technical)
            market_score = _confirmed_component_score(market)

            calculated.append((symbol, macro, technical, market,
                               macro_score, technical_score, market_score))

        for symbol, macro, technical, market, macro_score, technical_score, market_score in calculated:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO daily_scores (
                        report_date, user_id, symbol,
                        macro_score, technical_score, market_score, setup_score,
                        macro_interpretation, technical_interpretation, market_interpretation,
                        macro_top_contributors, technical_top_contributors, market_top_contributors,
                        calculated_at, indicator_evidence
                    )
                    VALUES (
                        CURRENT_DATE, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s::jsonb,
                        CURRENT_TIMESTAMP, %s::jsonb
                    )
                    ON CONFLICT (user_id, symbol, report_date) WHERE market_id IS NULL
                    DO UPDATE SET
                        macro_score = EXCLUDED.macro_score,
                        technical_score = EXCLUDED.technical_score,
                        market_score = EXCLUDED.market_score,
                        setup_score = EXCLUDED.setup_score,
                        macro_interpretation = EXCLUDED.macro_interpretation,
                        technical_interpretation = EXCLUDED.technical_interpretation,
                        market_interpretation = EXCLUDED.market_interpretation,
                        macro_top_contributors = EXCLUDED.macro_top_contributors,
                        technical_top_contributors = EXCLUDED.technical_top_contributors,
                        market_top_contributors = EXCLUDED.market_top_contributors,
                        calculated_at = EXCLUDED.calculated_at,
                        indicator_evidence = EXCLUDED.indicator_evidence;
                    """,
                    (
                        user_id, symbol,
                        macro_score, technical_score, market_score, None,
                        "Rule-based macro scan", "Rule-based technical scan", "Rule-based market scan",
                        _jsonb(list(macro.get("scores", {}).keys())),
                        _jsonb(list(technical.get("scores", {}).keys())),
                        _jsonb(list(market.get("scores", {}).keys())),
                        _jsonb({category: result.get("scores", {}) for category, result in (
                            ("macro", macro), ("technical", technical), ("market", market)
                        )}),
                    ),
                )
        
        conn.commit()
        saved_symbols = watchlist
        logger.info(f"💾 Daily scores voor watchlist opgeslagen (user_id={user_id})")

    except Exception:
        conn.rollback()
        logger.error(f"❌ Fout bij build_daily_scores_for_user ({user_id})", exc_info=True)
    finally:
        conn.close()

    # The feed is a downstream observer. A broker failure must never roll
    # back a correctly persisted score or create an item from a partial run.
    for symbol in saved_symbols if publish_feed else ():
        try:
            reconcile_coach_feed_score.delay(user_id, symbol)
        except Exception:
            logger.warning("FINN feed dispatch failed for %s", symbol, exc_info=True)


def build_daily_scores_for_market(user_id: int, market_id: int) -> dict:
    """Persist Score 2.0 for one exact pair without touching the base-asset row.

    Pair observations and indicator settings must already carry this market ID.
    No score is synthesized from the catalog's default pair or an FX conversion.
    """
    conn = get_db_connection()
    if conn is None:
        raise RuntimeError("exact_market_score_database_unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s, %s)",
                        (SCORE_OWNER_LOCK_NAMESPACE, int(user_id)))
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT asset_symbol FROM trading_markets
                WHERE id=%s AND is_active=TRUE
            """, (market_id,))
            row = cur.fetchone()
        if not row:
            raise ValueError("exact_market_not_found")
        symbol = str(row[0]).upper()
        results = {
            category: generate_scores_db(category, user_id=user_id,
                                         symbol=symbol, market_id=market_id)
            for category in ("macro", "technical", "market")
        }
        scores = {category: _confirmed_component_score(results[category])
                  for category in results}
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO daily_scores (
                    report_date, user_id, symbol, market_id,
                    macro_score, technical_score, market_score, setup_score,
                    macro_interpretation, technical_interpretation, market_interpretation,
                    macro_top_contributors, technical_top_contributors, market_top_contributors,
                    calculated_at, indicator_evidence
                ) VALUES (
                    CURRENT_DATE, %s, %s, %s,
                    %s, %s, %s, NULL,
                    %s, %s, %s,
                    %s::jsonb, %s::jsonb, %s::jsonb,
                    CURRENT_TIMESTAMP, %s::jsonb
                )
                ON CONFLICT (user_id, market_id, report_date) WHERE market_id IS NOT NULL
                DO UPDATE SET
                    macro_score=EXCLUDED.macro_score,
                    technical_score=EXCLUDED.technical_score,
                    market_score=EXCLUDED.market_score,
                    setup_score=EXCLUDED.setup_score,
                    macro_interpretation=EXCLUDED.macro_interpretation,
                    technical_interpretation=EXCLUDED.technical_interpretation,
                    market_interpretation=EXCLUDED.market_interpretation,
                    macro_top_contributors=EXCLUDED.macro_top_contributors,
                    technical_top_contributors=EXCLUDED.technical_top_contributors,
                    market_top_contributors=EXCLUDED.market_top_contributors,
                    calculated_at=EXCLUDED.calculated_at,
                    indicator_evidence=EXCLUDED.indicator_evidence
            """, (
                user_id, symbol, market_id,
                scores["macro"], scores["technical"], scores["market"],
                "Rule-based macro scan", "Rule-based technical scan", "Rule-based market scan",
                _jsonb(list(results["macro"].get("scores", {}).keys())),
                _jsonb(list(results["technical"].get("scores", {}).keys())),
                _jsonb(list(results["market"].get("scores", {}).keys())),
                _jsonb({category: result.get("scores", {}) for category, result in results.items()}),
            ))
        conn.commit()
        # Score and quote are both committed before the coach reads them.
        try:
            reconcile_coach_feed_score.delay(user_id, symbol, market_id)
        except Exception:
            logger.warning("FINN pair plan-check dispatch failed for market %s", market_id, exc_info=True)
        return {"user_id": user_id, "symbol": symbol, "market_id": market_id,
                "scores": scores}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@shared_task(name="backend.celery_task.store_daily_scores_task.reconcile_coach_feed_score")
def reconcile_coach_feed_score(user_id: int, symbol: str, market_id: int | None = None):
    """Observe completed Score 2.0 output, never generate on a feed GET."""
    from backend.infrastructure.database import async_session_factory
    from backend.celery_task.finn_v2_task import _run_async
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    async def run():
        async with async_session_factory() as session:
            coach = FinnCoachFeedService(session)
            item_ids = (await coach.reconcile_score_asset(user_id=user_id, symbol=symbol)
                        if market_id is None else [])
            item_ids += await coach.reconcile_plan_reviews(
                user_id=user_id, symbol=symbol, market_id=market_id,
            )
            item_ids += await coach.reconcile_missing_indicator_bots(
                user_id=user_id, symbol=symbol, market_id=market_id,
            )
            item_ids += await coach.reconcile_improvement_suggestions(
                user_id=user_id, symbol=symbol, market_id=market_id,
            )
            item_ids += await coach.reconcile_journey_next_steps(
                user_id=user_id, symbol=symbol, market_id=market_id,
            )
            await session.commit()
            return item_ids

    try:
        for item_id in _run_async(run()):
            generate_coach_feed_copy.delay(user_id, item_id)
    except Exception:
        logger.warning("FINN feed reconciliation failed for %s", symbol, exc_info=True)
        raise


@shared_task(name="backend.celery_task.store_daily_scores_task.reconcile_coach_feed_journey")
def reconcile_coach_feed_journey(user_id: int, symbol: str, market_id: int | None = None):
    """Reconcile setup/strategy next steps independently of scoring providers."""
    from backend.infrastructure.database import async_session_factory
    from backend.celery_task.finn_v2_task import _run_async
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    async def run():
        async with async_session_factory() as session:
            item_ids = await FinnCoachFeedService(session).reconcile_journey_next_steps(
                user_id=user_id, symbol=symbol, market_id=market_id,
            )
            await session.commit()
            return item_ids

    try:
        for item_id in _run_async(run()):
            generate_coach_feed_copy.delay(user_id, item_id)
    except Exception:
        logger.warning("FINN journey feed reconciliation failed for %s", symbol, exc_info=True)
        raise


@shared_task(name="backend.celery_task.store_daily_scores_task.generate_coach_feed_copy")
def generate_coach_feed_copy(user_id: int, item_id: str):
    """One bounded Luna/Responses attempt with a stored factual fallback."""
    from backend.infrastructure.database import async_session_factory
    from backend.celery_task.finn_v2_task import _run_async
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    async def run():
        async with async_session_factory() as session:
            result = await FinnCoachFeedService(session).generate_copy(
                user_id=user_id, item_id=item_id,
            )
            await session.commit()
            return result

    try:
        return _run_async(run())
    except Exception:
        logger.warning("FINN feed copy failed", exc_info=True)
        return False


@shared_task(name="backend.celery_task.store_daily_scores_task.publish_coach_bot_decision")
def publish_coach_bot_decision(user_id: int, decision_id: int):
    """Only a persisted owner-owned Paper decision can enter the feed."""
    from sqlalchemy import text
    from backend.infrastructure.database import async_session_factory
    from backend.celery_task.finn_v2_task import _run_async
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    async def run():
        async with async_session_factory() as session:
            # Serialize the read with publish for this logical decision. A queued
            # planned task must never overwrite a newer filled outcome.
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {
                "key": f"finn-feed:{user_id}:bot-decision:{decision_id}",
            })
            result = await session.execute(text("""
                SELECT d.id, d.bot_id, d.symbol, d.market_id, d.decision_kind,
                       d.action, d.status, d.decision_ts,
                       d.amount_eur, d.reason_json, o.quote_amount_eur AS filled_amount_eur,
                       o.status AS order_status, o.id AS order_id,
                       o.updated_at AS order_updated_at,
                       b.name AS bot_name, b.is_live
                FROM bot_decisions d JOIN bot_configs b
                  ON b.id=d.bot_id AND b.user_id=d.user_id
                LEFT JOIN LATERAL (
                    SELECT id, quote_amount_eur, status, updated_at FROM bot_orders
                    WHERE decision_id=d.id AND bot_id=d.bot_id AND user_id=d.user_id
                      AND execution_environment='paper'
                    ORDER BY id DESC LIMIT 1
                ) o ON TRUE
                WHERE d.id=:decision_id AND d.user_id=:user_id
            """), {"decision_id": decision_id, "user_id": user_id})
            row = result.mappings().first()
            if not row or row["is_live"] or str(row["action"] or "").lower() not in {
                "buy", "sell", "hold", "houd_vast"}:
                return None
            raw_reasons = row["reason_json"]
            if isinstance(raw_reasons, str):
                try:
                    raw_reasons = json.loads(raw_reasons)
                except (ValueError, TypeError):
                    raw_reasons = []
            reasons = [reason[:240] for reason in (raw_reasons if isinstance(raw_reasons, list) else [])
                       if isinstance(reason, str) and reason.strip()][:2]
            amount = (row["filled_amount_eur"] if row["status"] == "executed"
                      and row["order_status"] == "filled" else row["amount_eur"])
            decision_at = row["decision_ts"]
            if decision_at is None:
                return None
            if decision_at is not None and decision_at.tzinfo is None:
                decision_at = decision_at.replace(tzinfo=timezone.utc)
            portfolio_impact = {}
            if row["status"] == "executed" and row["order_status"] == "filled":
                # A complete snapshot is the only source for an account-wide
                # cash percentage. It must include this bot's settled fill.
                snapshot_result = await session.execute(text("""
                    SELECT ts, source_min_at, equity_eur, cash_eur, position_value_eur,
                           evidence_json
                    FROM portfolio_value_snapshots_v2
                    WHERE user_id=:user_id AND environment='paper' AND bucket='1h'
                    ORDER BY ts DESC LIMIT 1
                """), {"user_id": user_id})
                snapshot = snapshot_result.mappings().first()
                order_at = row["order_updated_at"]
                if order_at is not None and order_at.tzinfo is None:
                    order_at = order_at.replace(tzinfo=timezone.utc)
                later_fill = await session.execute(text("""
                    SELECT 1 FROM bot_orders
                    WHERE user_id=:user_id AND execution_environment='paper'
                      AND status='filled'
                      AND (updated_at, id) > (:order_at, :order_id)
                    LIMIT 1
                """), {"user_id": user_id, "order_at": order_at,
                       "order_id": row["order_id"]}) if order_at and row["order_id"] else None
                if (snapshot and order_at and timedelta(0) <= datetime.now(timezone.utc) - order_at
                        <= timedelta(days=1) and later_fill and later_fill.first() is None):
                    raw_evidence = snapshot["evidence_json"] or {}
                    if isinstance(raw_evidence, str):
                        try:
                            raw_evidence = json.loads(raw_evidence)
                        except (TypeError, ValueError):
                            raw_evidence = {}
                    positions = raw_evidence.get("positions") or [] if isinstance(raw_evidence, dict) else []
                    bot_snapshot = next((item for item in positions if isinstance(item, dict)
                                         and item.get("bot_id") == row["bot_id"]), None)
                    updated_at = bot_snapshot.get("portfolio_updated_at") if bot_snapshot else None
                    try:
                        updated_at = datetime.fromisoformat(updated_at) if updated_at else None
                        if updated_at and updated_at.tzinfo is None:
                            updated_at = updated_at.replace(tzinfo=timezone.utc)
                        equity = Decimal(str(snapshot["equity_eur"]))
                        cash = Decimal(str(snapshot["cash_eur"]))
                        position = Decimal(str(snapshot["position_value_eur"]))
                        observed = snapshot["source_min_at"]
                        if observed and observed.tzinfo is None:
                            observed = observed.replace(tzinfo=timezone.utc)
                        current = datetime.now(timezone.utc)
                        if (updated_at and updated_at >= order_at - timedelta(seconds=5)
                                and observed and timedelta(0) <= current - observed <= timedelta(hours=1)
                                and equity.is_finite() and cash.is_finite() and position.is_finite()
                                and equity > 0 and 0 <= cash <= equity and position >= 0
                                and abs(equity - cash - position) < Decimal("0.02")):
                            portfolio_impact = {
                                "portfolio_cash_pct": float(round(cash * 100 / equity, 1)),
                                "portfolio_position_pct": float(round(position * 100 / equity, 1)),
                                "portfolio_cash_eur": format(cash.quantize(Decimal("0.01")), "f"),
                                "portfolio_valuation_at": observed.isoformat(),
                            }
                    except (InvalidOperation, TypeError, ValueError):
                        pass
            item_id = await FinnCoachFeedService(session).publish(
                user_id=user_id, event_key=f"bot-decision:{decision_id}",
                event_type="bot_decision", subject_type="bot",
                subject_id=str(row["bot_id"]), subject=row["bot_name"],
                symbol=row["symbol"], priority=2,
                source_observed_at=decision_at,
                evidence={"status": row["status"], "action": row["action"],
                          "symbol": row["symbol"], "market_id": row["market_id"],
                          "decision_kind": row["decision_kind"], "amount_eur": amount,
                          "order_status": row["order_status"],
                          "reasons": reasons,
                          "decision_id": row["id"], "bot_id": row["bot_id"],
                          "source_observed_at": decision_at, **portfolio_impact},
                expires_at=(decision_at + timedelta(days=2)
                            if str(row["action"]).lower() in {"hold", "houd_vast"}
                            and decision_at else None),
                revision=f"{row['action']}:{row['status']}:{row['order_status']}:{amount}:{reasons}",
            )
            await session.commit()
            return item_id

    try:
        _run_async(run())
    except Exception:
        logger.warning("FINN Paper decision feed dispatch failed", exc_info=True)


@shared_task(name="backend.celery_task.store_daily_scores_task.retry_coach_feed_copy")
def retry_coach_feed_copy():
    """Recover bounded text generation without opening the UI or replaying events."""
    from backend.utils.db import get_db_connection
    from backend.celery_task.dispatcher import _broker_client
    from backend.celery_task.queue_policy import resolve_task_queue

    # Copy is optional: the factual fallback is already visible. Do not add
    # repeated retry jobs while the AI queue is waiting for its worker.
    broker = _broker_client()
    try:
        if int(broker.llen(resolve_task_queue(
            "backend.celery_task.store_daily_scores_task.generate_coach_feed_copy"
        )) or 0) >= 100:
            return 0
    finally:
        broker.close()

    conn = get_db_connection()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE finn_coach_feed_items f SET status='resolved',
                    updated_at=NOW()
                WHERE f.status IN ('unread','read') AND (
                  (f.expires_at IS NOT NULL AND f.expires_at <= NOW())
                  OR (f.event_type='proposal_pending' AND NOT EXISTS (
                      SELECT 1 FROM finn_v2_proposals p
                      WHERE p.id=f.subject_id AND p.user_id=f.user_id
                        AND p.status IN ('draft','pending_confirmation')
                        AND p.expires_at > NOW()))
                )
            """)
            cur.execute("""
                SELECT user_id, id FROM finn_coach_feed_items
                WHERE copy_source='fact_fallback' AND copy_attempts < 3
                  AND status IN ('unread','read')
                  AND (expires_at IS NULL OR expires_at > NOW())
                  AND (copy_last_attempt_at IS NULL
                       OR copy_last_attempt_at < NOW() - INTERVAL '10 minutes')
                ORDER BY CASE WHEN event_type='proposal_pending' THEN 0 ELSE 1 END,
                         created_at ASC LIMIT 6
            """)
            items = cur.fetchall()
        conn.commit()
        for user_id, item_id in items:
            generate_coach_feed_copy.delay(user_id, str(item_id))
        return len(items)
    finally:
        conn.close()


@shared_task(name="backend.celery_task.store_daily_scores_task.recover_daily_report_feed")
def recover_daily_report_feed():
    """Backfill missing saved daily reports independently of other feed repairs."""
    conn = get_db_connection()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH missing AS (
                    SELECT r.user_id, r.report_date,
                           to_jsonb(r)->'score_source_snapshot' AS saved_snapshot,
                           ROW_NUMBER() OVER (
                               PARTITION BY r.report_date
                               ORDER BY md5(r.user_id::TEXT || ':' ||
                                   FLOOR(EXTRACT(EPOCH FROM NOW()) / 600)::TEXT)
                           ) AS date_rank
                    FROM daily_reports r
                    WHERE r.report_date >= CURRENT_DATE - 2
                      AND to_jsonb(r)->'executive_summary' IS NOT NULL
                      AND NOT EXISTS (
                        SELECT 1 FROM finn_coach_feed_items f
                        WHERE f.user_id=r.user_id
                          AND f.event_key='daily-report:' || r.report_date::TEXT
                      )
                )
                SELECT user_id, report_date, saved_snapshot FROM missing
                -- Reserve a slice for each recent day, even when one day has
                -- persistently failing owners. Rotate within each day.
                WHERE date_rank <= 12
                ORDER BY report_date DESC, date_rank
            """)
            reports = cur.fetchall()
    finally:
        conn.close()

    from backend.celery_task.daily_report_task import _publish_daily_report_ready_feed
    published = 0
    for user_id, report_date, raw_snapshot in reports:
        try:
            if isinstance(raw_snapshot, str):
                raw_snapshot = json.loads(raw_snapshot)
            report = ({"score_source_snapshot": raw_snapshot}
                      if isinstance(raw_snapshot, dict) else None)
            _publish_daily_report_ready_feed(user_id, report_date, report)
            published += 1
        except Exception:
            logger.warning("FINN daily report feed backfill failed", exc_info=True)
    return published


@shared_task(name="backend.celery_task.store_daily_scores_task.recover_coach_feed_events")
def recover_coach_feed_events():
    """Recover persisted Paper decisions, reports and recent journey steps."""
    from backend.services.finn_report_attention import report_attention

    def saved_report(raw, *, snapshot_only=False):
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                return None
        if not isinstance(raw, dict):
            return None
        return {"score_source_snapshot": raw} if snapshot_only else raw

    conn = get_db_connection()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT d.user_id, d.id FROM bot_decisions d
                JOIN bot_configs b ON b.id=d.bot_id AND b.user_id=d.user_id
                CROSS JOIN finn_coach_feed_runtime r
                LEFT JOIN LATERAL (
                    SELECT status, updated_at FROM bot_orders o
                    WHERE o.decision_id=d.id AND o.bot_id=d.bot_id
                      AND o.user_id=d.user_id AND o.execution_environment='paper'
                    ORDER BY o.id DESC LIMIT 1
                ) o ON TRUE
                LEFT JOIN LATERAL (
                    SELECT evidence, status FROM finn_coach_feed_items f
                    WHERE f.user_id=d.user_id
                      AND f.event_key='bot-decision:' || d.id::TEXT
                    ORDER BY f.created_at DESC, f.id DESC LIMIT 1
                ) f ON TRUE
                WHERE r.singleton=TRUE AND d.id > r.initial_decision_id
                  AND COALESCE(b.is_live, FALSE)=FALSE
                  AND LOWER(COALESCE(d.action, '')) IN ('buy', 'sell', 'hold', 'houd_vast')
                  AND (f.evidence IS NULL
                       OR f.evidence->>'status' IS DISTINCT FROM d.status
                       OR f.evidence->>'action' IS DISTINCT FROM d.action
                       OR f.evidence->>'order_status' IS DISTINCT FROM o.status
                       OR (o.status='filled' AND f.status IN ('unread','read')
                           AND f.evidence->>'portfolio_cash_pct' IS NULL
                           AND o.updated_at >= NOW() - INTERVAL '1 day'
                           AND EXISTS (
                             SELECT 1 FROM portfolio_value_snapshots_v2 s,
                               LATERAL jsonb_array_elements(s.evidence_json->'positions') AS p(item)
                             WHERE s.user_id=d.user_id AND s.environment='paper'
                               AND s.bucket='1h' AND s.ts >= NOW() - INTERVAL '2 hours'
                               AND s.source_min_at >= NOW() - INTERVAL '1 hour'
                               AND p.item->>'bot_id'=d.bot_id::TEXT
                               AND (p.item->>'portfolio_updated_at')::TIMESTAMPTZ
                                   >= o.updated_at - INTERVAL '5 seconds'
                           )))
                ORDER BY d.id LIMIT 12
            """)
            decisions = cur.fetchall()
            cur.execute("""
                SELECT r.user_id, r.report_date,
                       to_jsonb(r)->'score_source_snapshot' AS saved_snapshot,
                       f.evidence AS existing_evidence
                FROM daily_reports r
                LEFT JOIN LATERAL (
                    SELECT evidence, status FROM finn_coach_feed_items f
                    WHERE f.user_id=r.user_id
                      AND f.event_key='daily-report:' || r.report_date::TEXT
                    ORDER BY f.created_at DESC, f.id DESC LIMIT 1
                ) f ON TRUE
                WHERE r.report_date >= CURRENT_DATE - 2
                  AND to_jsonb(r)->'executive_summary' IS NOT NULL
                  AND (f.evidence IS NULL OR (f.status IN ('unread','read')
                       AND f.evidence->>'attention_kind' IS NULL))
                ORDER BY r.report_date DESC LIMIT 12
            """)
            reports = cur.fetchall()
            cur.execute("""
                SELECT to_regclass('weekly_reports'), to_regclass('monthly_reports'),
                       to_regclass('quarterly_reports')
            """)
            existing = cur.fetchone() or (None, None, None)
            sources = [
                f"SELECT p.user_id, '{kind}' AS report_type, p.report_date, "
                f"(to_jsonb(p)->>'meta_json')::jsonb AS saved_meta, "
                f"COALESCE((to_jsonb(p)->>'meta_json')::jsonb->>'generated_at', "
                f"to_jsonb(p)->>'created_at', "
                f"to_jsonb(p)->>'generated_at') AS saved_at FROM {table} p"
                for kind, table, present in zip(
                    ('weekly', 'monthly', 'quarterly'),
                    ('weekly_reports', 'monthly_reports', 'quarterly_reports'),
                    existing,
                ) if present is not None
            ]
            periodic_reports = []
            if sources:
                cur.execute("""
                SELECT p.user_id, p.report_type, p.report_date,
                       p.saved_meta, f.evidence AS existing_evidence FROM (
                    """ + " UNION ALL ".join(sources) + """
                ) p
                LEFT JOIN LATERAL (
                    SELECT evidence, status FROM finn_coach_feed_items f
                    WHERE f.user_id=p.user_id
                      AND f.event_key=p.report_type || '-report:' || p.report_date::TEXT
                    ORDER BY f.created_at DESC, f.id DESC LIMIT 1
                ) f ON TRUE
                -- A recovered report can describe an older closed period.
                -- Its insertion time, not its historical report_date, bounds
                -- feed recovery after a transient publication failure.
                WHERE COALESCE(NULLIF(p.saved_at, '')::timestamptz,
                               p.report_date::timestamptz) >= NOW() - INTERVAL '2 days'
                  AND (f.evidence IS NULL OR (f.status IN ('unread','read')
                       AND f.evidence->>'attention_kind' IS NULL)
                       OR (p.saved_meta->>'scheduled_closed_period' = 'true'
                           AND COALESCE(f.evidence->>'scheduled_closed_period', '') <> 'true'))
                ORDER BY p.report_date DESC LIMIT 12
                """)
                periodic_reports = cur.fetchall()
            cur.execute("""
                WITH candidates AS (
                SELECT DISTINCT s.user_id, s.symbol, s.market_id
                FROM setups s
                JOIN users u ON u.id=s.user_id AND u.is_active=TRUE
                  AND COALESCE(u.ai_preferences #>> '{capacity_fixture,kind}', '') <> 'read_only_load_v1'
                  AND COALESCE(u.ai_preferences->>'qa_fixture', '') <> 'manual_trade_temporary_v1'
                LEFT JOIN LATERAL (
                    SELECT id, created_at FROM strategies st
                    WHERE st.user_id=s.user_id AND st.setup_id=s.id
                    ORDER BY st.created_at DESC, st.id DESC LIMIT 1
                ) st ON TRUE
                LEFT JOIN LATERAL (
                    SELECT status FROM finn_coach_feed_items f
                    WHERE f.user_id=s.user_id
                      AND f.event_key='strategy-next-step:' || s.id::TEXT
                    ORDER BY f.created_at DESC, f.id DESC LIMIT 1
                ) strategy_card ON TRUE
                LEFT JOIN LATERAL (
                    SELECT status FROM finn_coach_feed_items f
                    WHERE f.user_id=s.user_id
                      AND f.event_key='paper-next-step:' || s.id::TEXT
                    ORDER BY f.created_at DESC, f.id DESC LIMIT 1
                ) paper_card ON TRUE
                WHERE (s.created_at >= NOW() - INTERVAL '14 days'
                       OR st.created_at >= NOW() - INTERVAL '14 days')
                  AND (
                    (st.id IS NULL AND strategy_card.status IS NULL)
                    OR (st.id IS NULL AND strategy_card.status='resolved')
                    OR (st.id IS NOT NULL AND strategy_card.status IN ('unread','read'))
                    OR (st.id IS NOT NULL AND NOT EXISTS (
                      SELECT 1 FROM bot_configs b
                      JOIN strategies linked ON linked.id=b.strategy_id
                       AND linked.user_id=b.user_id
                      WHERE b.user_id=s.user_id AND linked.setup_id=s.id
                    ) AND (paper_card.status IS NULL OR paper_card.status='resolved'))
                    OR (st.id IS NULL AND paper_card.status IN ('unread','read'))
                    OR (st.id IS NOT NULL AND EXISTS (
                      SELECT 1 FROM bot_configs b
                      JOIN strategies linked ON linked.id=b.strategy_id
                        AND linked.user_id=b.user_id
                      WHERE b.user_id=s.user_id AND linked.setup_id=s.id
                    ) AND paper_card.status IN ('unread','read'))
                  )
                )
                SELECT user_id, symbol, market_id FROM candidates
                -- Rotate the bounded slice every recovery interval so a
                -- persistently failing scope cannot starve all later scopes.
                ORDER BY md5(user_id::TEXT || ':' || symbol || ':' ||
                             COALESCE(market_id::TEXT, 'asset') || ':' ||
                             FLOOR(EXTRACT(EPOCH FROM NOW()) / 600)::TEXT)
                LIMIT 12
            """)
            journeys = cur.fetchall()
        conn.commit()
    finally:
        conn.close()
    dispatched = 0
    for user_id, decision_id in decisions:
        try:
            publish_coach_bot_decision.delay(user_id, decision_id)
            dispatched += 1
        except Exception:
            logger.warning("FINN feed Paper recovery dispatch failed", exc_info=True)
    if reports:
        from backend.celery_task.daily_report_task import _publish_daily_report_ready_feed
    for user_id, report_date, raw_snapshot, existing_evidence in reports:
        try:
            report = saved_report(raw_snapshot, snapshot_only=True)
            if existing_evidence is not None and not report_attention(report):
                continue
            _publish_daily_report_ready_feed(user_id, report_date, report)
            dispatched += 1
        except Exception:
            logger.warning("FINN feed daily report recovery failed", exc_info=True)
    if periodic_reports:
        from backend.celery_task.report_feed import publish_periodic_report_ready
    for user_id, report_type, report_date, raw_meta, existing_evidence in periodic_reports:
        try:
            report = saved_report(raw_meta)
            closed_replaces_manual = (
                isinstance(report, dict) and report.get("scheduled_closed_period") is True
                and isinstance(existing_evidence, dict)
                and existing_evidence.get("scheduled_closed_period") is not True
            )
            if existing_evidence is not None and not report_attention(report) and not closed_replaces_manual:
                continue
            publish_periodic_report_ready(user_id, report_type, report_date, report)
            dispatched += 1
        except Exception:
            logger.warning("FINN feed periodic report recovery failed", exc_info=True)
    for user_id, symbol, market_id in journeys:
        try:
            from backend.celery_task.celery_app import celery_app
            celery_app.send_task(
                "backend.celery_task.store_daily_scores_task.reconcile_coach_feed_journey",
                args=[user_id, symbol, market_id],
            )
            dispatched += 1
        except Exception:
            logger.warning("FINN journey feed recovery dispatch failed", exc_info=True)
    return dispatched


# =========================================================
# 2️⃣ CELERY TASK: RULE-BASED DAILY SCORES (ALLE USERS)
# =========================================================
@shared_task(
    name="backend.celery_task.store_daily_scores_task.store_daily_scores_task"
)
def store_daily_scores_task(user_id: int, symbol: str | None = None,
                            market_id: int | None = None):
    """
    Bouwt daily scores voor precies één user.

    Deze wrapper wordt gebruikt door de onboarding-pipeline zodat
    de eerste persoonlijke report- en briefingketen echt kan starten.
    """
    if user_id is None:
        raise ValueError("❌ user_id is verplicht voor store_daily_scores_task")
    if market_id is not None:
        if symbol is not None or type(market_id) is not int or market_id <= 0:
            raise ValueError("exact_market_score_scope_invalid")
        return build_daily_scores_for_market(user_id, market_id)
    build_daily_scores_for_user(user_id, [symbol] if symbol else None)


@shared_task(
    name="backend.celery_task.store_daily_scores_task.run_rule_based_daily_scores"
)
def run_rule_based_daily_scores():
    """
    Draait rule-based scoring voor alle users.

    De setupmatch wordt bij het lezen uit deze drie componentscores berekend.
    """

    lease_client = _try_acquire_rule_based_scores_lease()
    if lease_client is None:
        logger.warning("⏭️ RULE-BASED daily_scores overgeslagen: vorige run is nog actief")
        return {"ok": True, "skipped": True, "reason": "lease_already_active"}

    logger.info("🚀 Start RULE-BASED daily_scores (alle users)")

    try:
        conn = get_db_connection()
        if not conn:
            logger.error("❌ Geen DB-verbinding")
            return

        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id FROM users
                    WHERE COALESCE(ai_preferences #>> '{capacity_fixture,kind}', '') <> 'read_only_load_v1'
                      AND COALESCE(ai_preferences->>'qa_fixture', '') <> 'manual_trade_temporary_v1';
                """)
                users = [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

        for user_id in users:
            build_daily_scores_for_user(user_id)

        logger.info("✅ RULE-BASED daily_scores klaar")
    finally:
        _release_rule_based_scores_lease(lease_client)
