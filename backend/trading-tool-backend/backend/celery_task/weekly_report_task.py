import logging
import json
from datetime import date, datetime, timedelta, timezone

from celery import shared_task

from backend.utils.db import get_db_connection
from backend.services.finn_unified_report_service import generate_weekly_report_sections
from backend.services.ai_usage_observability_service import ai_usage_context, get_user_email_snapshot
from backend.celery_task.report_feed import publish_periodic_report_ready
from backend.celery_task.periodic_report_schedule import run_scheduled_report, lock_active_owner_for_report

# =====================================================
# Logging
# =====================================================
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# =====================================================
# 🧠 Helpers
# =====================================================
def _get_week_period(d: date):
    """
    ISO-week:
    - maandag = start
    - zondag  = einde
    """
    period_start = d - timedelta(days=d.weekday())
    period_end = period_start + timedelta(days=6)
    return period_start, period_end


# =====================================================
# 🧠 WEEKLY REPORT TASK — MATCHT DB SCHEMA
# =====================================================
@shared_task(name="backend.celery_task.weekly_report_task.generate_weekly_report")
def generate_weekly_report(user_id: int, scheduled_report_date: str | None = None):
    if scheduled_report_date is not None:
        return run_scheduled_report(
            user_id, "weekly", scheduled_report_date,
            lambda day, snapshots: _write_weekly_report(user_id, day, snapshots),
        )
    return _write_weekly_report(user_id, date.today())


def _write_weekly_report(user_id: int, today: date, daily_snapshots: list[dict] | None = None):
    """
    Genereert en slaat een weekly report op.

    DB is single source of truth.
    Deze task sluit EXACT aan op public.weekly_reports.
    """

    logger.info("🟢 Start weekly report generation (user_id=%s)", user_id)

    period_start, period_end = _get_week_period(today)

    # -------------------------------------------------
    # 1️⃣ AI AGENT — CONTENT ONLY
    # -------------------------------------------------
    with ai_usage_context(
        user_id=user_id,
        user_email=get_user_email_snapshot(user_id),
        purpose="weekly_report_generation",
        request_source="background_job",
        run_kind="scheduled",
        entry_point="weekly_report_task",
        symbol="WATCHLIST",
    ):
        report = generate_weekly_report_sections(
            user_id=user_id, as_of_date=today, daily_snapshots=daily_snapshots,
        )

    if not report or not isinstance(report, dict):
        logger.error("❌ Weekly report agent gaf geen geldig resultaat")
        raise RuntimeError("Weekly report agent failed")

    logger.info(
        "✅ Weekly report agent OK, sections=%s",
        list(report.keys()),
    )

    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["scheduled_closed_period"] = daily_snapshots is not None

    # Fallback summary (vereist veld in tabel)
    summary = report.get("executive_summary") or report.get("outlook") or "Weekly market summary"

    # -------------------------------------------------
    # 2️⃣ OPSLAAN IN DATABASE (SCHEMA-EXACT)
    # -------------------------------------------------
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("Geen databaseverbinding beschikbaar")

    try:
        with conn.cursor() as cur:
            if daily_snapshots is not None and not lock_active_owner_for_report(cur, user_id):
                return {"status": "owner_inactive"}
            cur.execute(
                """
                INSERT INTO weekly_reports (
                    user_id,
                    report_date,
                    period_start,
                    period_end,

                    summary,
                    executive_summary,
                    market_overview,
                    macro_trends,
                    technical_structure,
                    setup_performance,
                    bot_performance,
                    strategic_lessons,
                    outlook,

                    macro_score,
                    technical_score,
                    setup_score,

                    meta_json
                )
                VALUES (
                    %s,
                    %s,
                    %s,
                    %s,

                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,
                    %s,

                    %s,
                    %s,
                    %s,

                    %s
                )
                ON CONFLICT (user_id, report_date)
                DO UPDATE SET
                    period_start        = EXCLUDED.period_start,
                    period_end          = EXCLUDED.period_end,

                    summary             = EXCLUDED.summary,
                    executive_summary   = EXCLUDED.executive_summary,
                    market_overview     = EXCLUDED.market_overview,
                    macro_trends        = EXCLUDED.macro_trends,
                    technical_structure = EXCLUDED.technical_structure,
                    setup_performance   = EXCLUDED.setup_performance,
                    bot_performance     = EXCLUDED.bot_performance,
                    strategic_lessons   = EXCLUDED.strategic_lessons,
                    outlook             = EXCLUDED.outlook,

                    macro_score         = EXCLUDED.macro_score,
                    technical_score     = EXCLUDED.technical_score,
                    setup_score         = EXCLUDED.setup_score,

                    meta_json           = EXCLUDED.meta_json
                WHERE %s OR COALESCE(weekly_reports.meta_json::jsonb ->> 'scheduled_closed_period', '') <> 'true';
                """,
                (
                    user_id,
                    today,
                    period_start,
                    period_end,

                    summary,
                    report.get("executive_summary"),
                    report.get("market_overview"),
                    report.get("macro_trends"),
                    report.get("technical_structure"),
                    report.get("setup_performance"),
                    report.get("bot_performance"),
                    report.get("strategic_lessons"),
                    report.get("outlook"),

                    report.get("macro_score"),
                    report.get("technical_score"),
                    report.get("setup_score"),

                    json.dumps(report),
                    daily_snapshots is not None,
                ),
            )
            persisted = cur.rowcount != 0

        conn.commit()

        logger.info(
            "✅ Weekly report opgeslagen (user=%s, report_date=%s, week=%s → %s)",
            user_id,
            today,
            period_start,
            period_end,
        )

    finally:
        conn.close()

    if not persisted:
        return {"status": "already_closed"}
    publish_periodic_report_ready(user_id, "weekly", today, report)

    return {
        "status": "ok",
        "user_id": user_id,
        "report_date": str(today),
        "period_start": str(period_start),
        "period_end": str(period_end),
        "sections": list(report.keys()),
    }
