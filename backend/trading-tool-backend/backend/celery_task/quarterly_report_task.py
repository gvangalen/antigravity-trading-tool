import logging
import json
from datetime import date, datetime, timedelta, timezone

from celery import shared_task

from backend.utils.db import get_db_connection
from backend.services.finn_unified_report_service import generate_quarterly_report_sections
from backend.services.ai_usage_observability_service import ai_usage_context, get_user_email_snapshot
from backend.celery_task.report_feed import publish_periodic_report_ready
from backend.celery_task.periodic_report_schedule import run_scheduled_report, lock_active_owner_for_report

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# =====================================================
# 🧠 Helpers
# =====================================================
def _get_quarter_period(d: date):
    quarter = (d.month - 1) // 3 + 1
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2

    period_start = date(d.year, start_month, 1)

    if end_month == 12:
        period_end = date(d.year, 12, 31)
    else:
        period_end = date(d.year, end_month + 1, 1) - timedelta(days=1)

    return period_start, period_end


# =====================================================
# 🧠 QUARTERLY REPORT TASK — FIXED
# =====================================================
@shared_task(name="backend.celery_task.quarterly_report_task.generate_quarterly_report")
def generate_quarterly_report(user_id: int, scheduled_report_date: str | None = None):
    if scheduled_report_date is not None:
        return run_scheduled_report(
            user_id, "quarterly", scheduled_report_date,
            lambda day, snapshots: _write_quarterly_report(user_id, day, snapshots),
        )
    return _write_quarterly_report(user_id, date.today())


def _write_quarterly_report(user_id: int, today: date, daily_snapshots: list[dict] | None = None):
    logger.info("🟢 Start quarterly report generation (user_id=%s)", user_id)

    period_start, period_end = _get_quarter_period(today)

    # 1. FINN-rapport op basis van gedeelde feiten
    with ai_usage_context(
        user_id=user_id,
        user_email=get_user_email_snapshot(user_id),
        purpose="quarterly_report_generation",
        request_source="background_job",
        run_kind="scheduled",
        entry_point="quarterly_report_task",
        symbol="WATCHLIST",
    ):
        report = generate_quarterly_report_sections(
            user_id=user_id, as_of_date=today, daily_snapshots=daily_snapshots,
        )
    if not isinstance(report, dict):
        raise RuntimeError("FINN quarterly report generation failed")

    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["scheduled_closed_period"] = daily_snapshots is not None

    logger.info("✅ FINN kwartaalrapport gegenereerd")

    # 2️⃣ Opslaan
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("Geen databaseverbinding")

    try:
        with conn.cursor() as cur:
            if daily_snapshots is not None and not lock_active_owner_for_report(cur, user_id):
                return {"status": "owner_inactive"}
            cur.execute(
                """
                INSERT INTO quarterly_reports (
                    user_id,
                    report_date,
                    period_start,
                    period_end,

                    executive_summary,
                    market_overview,
                    macro_trends,
                    technical_structure,
                    setup_performance,
                    bot_performance,
                    strategic_lessons,
                    outlook,

                    meta_json,
                    created_at
                )
                VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, NOW()
                )
                ON CONFLICT (user_id, report_date)
                DO UPDATE SET
                    period_start        = EXCLUDED.period_start,
                    period_end          = EXCLUDED.period_end,

                    executive_summary   = EXCLUDED.executive_summary,
                    market_overview     = EXCLUDED.market_overview,
                    macro_trends        = EXCLUDED.macro_trends,
                    technical_structure = EXCLUDED.technical_structure,
                    setup_performance   = EXCLUDED.setup_performance,
                    bot_performance     = EXCLUDED.bot_performance,
                    strategic_lessons   = EXCLUDED.strategic_lessons,
                    outlook             = EXCLUDED.outlook,

                    meta_json           = EXCLUDED.meta_json
                WHERE %s OR COALESCE(quarterly_reports.meta_json::jsonb ->> 'scheduled_closed_period', '') <> 'true';
                """,
                (
                    user_id,
                    today,
                    period_start,
                    period_end,

                    report.get("executive_summary"),
                    report.get("market_overview"),
                    report.get("macro_trends"),
                    report.get("technical_structure"),
                    report.get("setup_performance"),
                    report.get("bot_performance"),
                    report.get("strategic_lessons"),
                    report.get("outlook"),

                    json.dumps(report),
                    daily_snapshots is not None,
                ),
            )
            persisted = cur.rowcount != 0

        conn.commit()
        logger.info(
            "✅ Quarterly report opgeslagen (user=%s, report_date=%s)",
            user_id,
            today,
        )

    finally:
        conn.close()

    if not persisted:
        return {"status": "already_closed"}
    publish_periodic_report_ready(user_id, "quarterly", today, report)

    return {
        "status": "ok",
        "user_id": user_id,
        "report_date": str(today),
        "period_start": str(period_start),
        "period_end": str(period_end),
    }
