import logging
import json
from datetime import date, datetime, timedelta, timezone

from celery import shared_task

from backend.utils.db import get_db_connection
from backend.services.finn_unified_report_service import generate_monthly_report_sections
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
def _get_month_period(d: date):
    """
    Bepaalt maandperiode:
    - eerste dag van maand
    - laatste dag van maand
    """
    period_start = d.replace(day=1)

    if d.month == 12:
        next_month = d.replace(year=d.year + 1, month=1, day=1)
    else:
        next_month = d.replace(month=d.month + 1, day=1)

    period_end = next_month - timedelta(days=1)
    return period_start, period_end


# =====================================================
# 🧠 MONTHLY REPORT TASK — CANONICAL
# =====================================================
@shared_task(name="backend.celery_task.monthly_report_task.generate_monthly_report")
def generate_monthly_report(user_id: int, scheduled_report_date: str | None = None):
    if scheduled_report_date is not None:
        return run_scheduled_report(
            user_id, "monthly", scheduled_report_date,
            lambda day, snapshots: _write_monthly_report(user_id, day, snapshots),
        )
    return _write_monthly_report(user_id, date.today())


def _write_monthly_report(user_id: int, today: date, daily_snapshots: list[dict] | None = None):
    """
    Genereert een monthly report voor één user.

    FINN schrijft de tekst op basis van dezelfde eigenaargebonden feiten als
    chat en Analyse. Deze taak bepaalt de periode en slaat het rapport op.
    """

    logger.info("🟢 Start monthly report generation (user_id=%s)", user_id)

    period_start, period_end = _get_month_period(today)

    # -------------------------------------------------
    # 1. FINN-rapport op basis van gedeelde feiten
    # -------------------------------------------------
    with ai_usage_context(
        user_id=user_id,
        user_email=get_user_email_snapshot(user_id),
        purpose="monthly_report_generation",
        request_source="background_job",
        run_kind="scheduled",
        entry_point="monthly_report_task",
        symbol="WATCHLIST",
    ):
        report = generate_monthly_report_sections(
            user_id=user_id, as_of_date=today, daily_snapshots=daily_snapshots,
        )

    if not report or not isinstance(report, dict):
        logger.error("❌ FINN maandrapport gaf geen geldig resultaat")
        raise RuntimeError("FINN monthly report generation failed")

    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    report["scheduled_closed_period"] = daily_snapshots is not None

    logger.info("✅ FINN maandrapport gegenereerd")

    # -------------------------------------------------
    # 2️⃣ OPSLAAN IN DATABASE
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
                INSERT INTO monthly_reports (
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
                    NOW()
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
                WHERE %s OR COALESCE(monthly_reports.meta_json::jsonb ->> 'scheduled_closed_period', '') <> 'true';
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
            "✅ Monthly report opgeslagen (user=%s, maand=%s → %s)",
            user_id,
            period_start,
            period_end,
        )

    finally:
        conn.close()

    if not persisted:
        return {"status": "already_closed"}
    publish_periodic_report_ready(user_id, "monthly", today, report)

    return {
        "status": "ok",
        "user_id": user_id,
        "report_date": str(today),
        "period_start": str(period_start),
        "period_end": str(period_end),
        "sections": list(report.keys()),
    }
