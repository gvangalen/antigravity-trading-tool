import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from celery import current_app, shared_task
from dotenv import load_dotenv
from sqlalchemy import text

from backend.services.finn_unified_report_service import generate_unified_daily_report_sections
from backend.infrastructure.database import SessionLocal
from backend.infrastructure.repositories.daily_report_repository import DailyReportWriteRepository

# 📸 Snapshot service
from backend.services.report_snapshot_service import create_report_snapshot
from backend.services.ai_usage_observability_service import ai_usage_context, get_user_email_snapshot
from backend.celery_task.dispatcher import _broker_client, _try_acquire_dispatch_lease
from backend.celery_task.queue_policy import resolve_queue_backlog_limit, resolve_task_queue

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)
load_dotenv()


# =====================================================
# Helpers
# =====================================================

def to_float(v):
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except Exception:
        return None


def jsonb(v, fallback=None):
    if v is None:
        return fallback if fallback is not None else None
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return v
    return v


# =====================================================
# 🧾 DAILY REPORT TASK
# =====================================================

def _publish_daily_report_ready_feed(user_id: int, report_date: date,
                                     report: dict | None = None) -> None:
    """Publish after the report row is committed, independent of PDF delivery."""
    from backend.infrastructure.database import run_celery_isolated_session
    from backend.services.finn_coach_feed_service import FinnCoachFeedService
    from backend.services.finn_report_attention import report_attention

    attention = report_attention(report)

    async def publish(session):
        item_id = await FinnCoachFeedService(session).publish(
            user_id=user_id,
            event_key=f"daily-report:{report_date.isoformat()}",
            event_type="daily_report_ready",
            subject_type="report",
            subject_id=report_date.isoformat(),
            subject="Dagrapport",
            symbol=None,
            evidence={"report_type": "daily", "report_date": report_date.isoformat(),
                      **attention},
            source_observed_at=datetime.now(timezone.utc),
            priority=2,
            revision=f"{report_date.isoformat()}:{attention.get('attention_kind', '')}:{attention.get('attention_pair', '')}",
        )
        await session.commit()
        return item_id

    run_celery_isolated_session(publish)

REPORT_TASK_NAME = "backend.celery_task.daily_report_task.generate_daily_report"


@shared_task(name=REPORT_TASK_NAME)
def generate_daily_report(user_id: int, *, skip_existing: bool = False):

    today = date.today()
    logger.info(f"📄 Daily report | user_id={user_id} | {today}")

    db = SessionLocal()
    report_saved = False

    try:
        # A recovery dispatch can arrive after the ordinary daily run or a
        # manual generation. Keep that saved report and its frozen evidence.
        if skip_existing and db.execute(text("""
            SELECT 1 FROM daily_reports
            WHERE user_id = :user_id AND report_date = :report_date LIMIT 1
        """), {"user_id": user_id, "report_date": today}).first():
            return {"status": "already_exists"}

        # -------------------------------------------------
        # 1️⃣ GENERATE REPORT
        # -------------------------------------------------
        with ai_usage_context(
            user_id=user_id,
            user_email=get_user_email_snapshot(user_id),
            purpose="daily_report_generation",
            request_source="background_job",
            run_kind="scheduled",
            entry_point="daily_report_task",
            symbol="WATCHLIST",
        ):
            report = generate_unified_daily_report_sections(user_id=user_id)

        if not isinstance(report, dict):
            raise ValueError("Report agent gaf geen geldig dict terug")

        report["meta"] = {
            **(report.get("meta") or {}),
            "version": "finn_daily_v2",
            "generated_at": datetime.utcnow().isoformat(),
        }

        executive_summary    = jsonb(report.get("executive_summary"), {})
        market_analysis      = jsonb(report.get("market_analysis"), {})
        macro_context        = jsonb(report.get("macro_context"), {})
        technical_analysis   = jsonb(report.get("technical_analysis"), {})
        setup_validation     = jsonb(report.get("setup_validation"), {})
        strategy_implication = jsonb(report.get("strategy_implication"), {})
        outlook              = jsonb(report.get("outlook"), {})

        bot_strategy = jsonb(report.get("bot_strategy"), {})
        bot_snapshot = jsonb(report.get("bot_snapshot"))

        price      = to_float(report.get("price"))
        change_24h = to_float(report.get("change_24h"))
        volume     = to_float(report.get("volume"))

        macro_score     = to_float(report.get("macro_score"))
        technical_score = to_float(report.get("technical_score"))
        market_score    = to_float(report.get("market_score"))
        setup_score     = to_float(report.get("setup_score"))

        market_indicators    = jsonb(report.get("market_indicator_highlights"), [])
        macro_indicators     = jsonb(report.get("macro_indicator_highlights"), [])
        technical_indicators = jsonb(report.get("technical_indicator_highlights"), [])

        best_setup      = jsonb(report.get("best_setup"))
        top_setups      = jsonb(report.get("top_setups"), [])
        active_strategy = jsonb(report.get("active_strategy"))

        DailyReportWriteRepository(db).upsert_daily_report(
            user_id=user_id,
            report_date=today,
            sections={
                "executive_summary": executive_summary,
                "market_analysis": market_analysis,
                "macro_context": macro_context,
                "technical_analysis": technical_analysis,
                "setup_validation": setup_validation,
                "strategy_implication": strategy_implication,
                "outlook": outlook,
                "bot_strategy": bot_strategy,
                "bot_snapshot": bot_snapshot,
                "market_indicator_highlights": market_indicators,
                "macro_indicator_highlights": macro_indicators,
                "technical_indicator_highlights": technical_indicators,
                "best_setup": best_setup,
                "top_setups": top_setups,
                "active_strategy": active_strategy,
                "score_source_snapshot": jsonb(report.get("score_source_snapshot")),
            },
            price=price,
            change_24h=change_24h,
            volume=volume,
            macro_score=macro_score,
            technical_score=technical_score,
            market_score=market_score,
            setup_score=setup_score,
        )
        db.commit()
        report_saved = True
        logger.info("💾 daily_reports opgeslagen")

        # -------------------------------------------------
        # 3️⃣ CREATE SNAPSHOT
        # -------------------------------------------------
        snapshot_id, token = create_report_snapshot(
            user_id=user_id,
            report_type="daily",
            report_id=0,
            report_json=report,
        )

        logger.info(f"📸 Snapshot created | id={snapshot_id}")

        # ⚠️ GEEN PDF CALL HIER!
        # snapshot service triggert Celery al.

    except Exception:
        logger.exception("❌ Fout in daily_report_task")
        db.rollback()
        raise

    finally:
        db.close()
        logger.info("✅ Daily report task afgerond")
        # The report is readable as soon as its row commits. PDF snapshot
        # generation is a separate delivery path and must not suppress its
        # feed card when that path fails.
        if report_saved:
            try:
                _publish_daily_report_ready_feed(user_id, today, report)
            except Exception:
                logger.exception("⚠️ Failed to publish report feed item for user_id=%s", user_id)

    try:
        from backend.services.push_service import push_service

        push_service.notify_user(
            db=None,
            user_id=user_id,
            title="Nieuw Rapport Beschikbaar",
            message=f"Je dagelijkse rapport voor {today} staat voor je klaar.",
            url=f"/report?date={today.isoformat()}",
        )
        logger.info("🔔 Push notification sent to user %s", user_id)
    except Exception:
        logger.exception("⚠️ Failed to send report notification for user_id=%s", user_id)


@shared_task(name="backend.celery_task.daily_report_task.recover_missing_daily_reports")
def recover_missing_daily_reports():
    """Retry today's absent reports without replaying yesterday's live facts."""
    today = date.today()
    db = SessionLocal()
    try:
        rows = db.execute(text("""
                SELECT u.id FROM users u
                WHERE u.is_active = TRUE AND u.role IN ('user', 'admin')
                  AND COALESCE(u.ai_preferences #>> '{capacity_fixture,kind}', '') <> 'read_only_load_v1'
                  AND COALESCE(u.ai_preferences->>'qa_fixture', '') <> 'manual_trade_temporary_v1'
                  AND NOT EXISTS (
                    SELECT 1 FROM daily_reports r
                    WHERE r.user_id = u.id AND r.report_date = :report_date
                  )
                ORDER BY u.id
            """), {"report_date": today}).all()
        missing_ids = [row[0] for row in rows]
    finally:
        db.close()

    queue = resolve_task_queue(REPORT_TASK_NAME)
    backlog_limit = resolve_queue_backlog_limit(REPORT_TASK_NAME) or 800
    broker = _broker_client()
    enqueued = 0
    try:
        for user_id in missing_ids:
            if enqueued >= 30 or int(broker.llen(queue) or 0) >= backlog_limit:
                break
            lease_key = f"daily-report-recovery:{today.isoformat()}:{user_id}"
            if not _try_acquire_dispatch_lease(broker, lease_key, ttl_seconds=3600):
                continue
            try:
                current_app.send_task(REPORT_TASK_NAME, kwargs={
                    "user_id": user_id, "skip_existing": True,
                }, queue=queue)
            except Exception:
                broker.delete(lease_key)
                raise
            enqueued += 1
    finally:
        broker.close()
    logger.info("Daily report recovery date=%s missing=%s enqueued=%s", today, len(missing_ids), enqueued)
    return {"date": today.isoformat(), "missing": len(missing_ids), "enqueued": enqueued}
