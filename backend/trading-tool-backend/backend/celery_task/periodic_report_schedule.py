"""Dispatch end-of-period FINN reports in each owner's saved time zone."""

import logging
import os
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from celery import current_app, shared_task

from backend.celery_task.dispatcher import _broker_client, _try_acquire_dispatch_lease
from backend.celery_task.queue_policy import resolve_queue_backlog_limit, resolve_task_queue
from backend.utils.db import get_db_connection

logger = logging.getLogger(__name__)

REPORT_TASKS = {
    "weekly": "backend.celery_task.weekly_report_task.generate_weekly_report",
    "monthly": "backend.celery_task.monthly_report_task.generate_monthly_report",
    "quarterly": "backend.celery_task.quarterly_report_task.generate_quarterly_report",
}
REPORT_TABLES = {name: f"{name}_reports" for name in REPORT_TASKS}
REPORT_LOCKS = {"weekly": 7151, "monthly": 7152, "quarterly": 7153}


def owner_local_date(now: datetime, zone_name: str | None) -> tuple[date, int] | None:
    """Unknown/invalid zones fail closed; no Amsterdam or server-time fallback."""
    if now.tzinfo is None or not isinstance(zone_name, str) or not zone_name.strip():
        return None
    try:
        local = now.astimezone(ZoneInfo(zone_name))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None
    return local.date(), local.hour


def due_report_types(day: date, hour: int) -> tuple[str, ...]:
    # FINN's existing period writer describes the ongoing period. Generate its
    # final snapshot late on the last local day, without claiming it is closed.
    if hour < 22:
        return ()
    next_day = date.fromordinal(day.toordinal() + 1)
    result = []
    if day.weekday() == 6:
        result.append("weekly")
    if next_day.month != day.month:
        result.append("monthly")
    if next_day.year != day.year or (next_day.month - 1) // 3 != (day.month - 1) // 3:
        result.append("quarterly")
    return tuple(result)


def _existing_report(cur, *, user_id: int, report_type: str, report_date: date) -> bool:
    # Table name comes only from the fixed internal mapping.
    cur.execute(
        f"SELECT 1 FROM {REPORT_TABLES[report_type]} WHERE user_id = %s AND report_date = %s LIMIT 1",
        (user_id, report_date),
    )
    return cur.fetchone() is not None


def run_scheduled_report(user_id: int, report_type: str, report_date: str, generate):
    """Hold a per-owner/period DB lock through AI generation and persistence."""
    if report_type not in REPORT_TASKS:
        raise ValueError("invalid_report_type")
    try:
        day = date.fromisoformat(report_date)
    except (TypeError, ValueError):
        raise ValueError("invalid_report_date") from None
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("report_schedule_database_unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, %s)", (REPORT_LOCKS[report_type], user_id))
            if not cur.fetchone()[0]:
                return {"status": "already_running"}
            cur.execute("""
                SELECT is_active, role, ai_preferences->>'time_zone'
                FROM users WHERE id = %s
            """, (user_id,))
            owner = cur.fetchone()
            local = owner_local_date(datetime.now(timezone.utc), owner[2]) if owner else None
            if (not owner or owner[0] is not True or owner[1] not in {"user", "admin"}
                    or local is None or local[0] != day
                    or report_type not in due_report_types(*local)):
                return {"status": "not_due"}
            if _existing_report(cur, user_id=user_id, report_type=report_type, report_date=day):
                return {"status": "already_exists"}
        return generate(day)
    finally:
        # Session-level advisory locks are released by closing the connection.
        conn.close()


@shared_task(name="backend.celery_task.periodic_report_schedule.dispatch_due_periodic_reports")
def dispatch_due_periodic_reports():
    now = datetime.now(timezone.utc)
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("report_schedule_database_unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, ai_preferences->>'time_zone'
                FROM users
                WHERE is_active = TRUE AND role IN ('user', 'admin')
                  AND COALESCE(ai_preferences #>> '{capacity_fixture,kind}', '') <> 'read_only_load_v1'
                  AND COALESCE(ai_preferences->>'qa_fixture', '') <> 'manual_trade_temporary_v1'
                ORDER BY id
            """)
            owners = cur.fetchall()
            due = []
            skipped_zone_count = 0
            for user_id, zone_name in owners:
                local = owner_local_date(now, zone_name)
                if local is None:
                    skipped_zone_count += 1
                    continue
                for report_type in due_report_types(*local):
                    if not _existing_report(cur, user_id=user_id, report_type=report_type,
                                            report_date=local[0]):
                        due.append((user_id, report_type, local[0]))
            if skipped_zone_count:
                logger.warning("Periodic report owners without valid time zone: %s", skipped_zone_count)
    finally:
        conn.close()

    broker = _broker_client()
    try:
        dispatched = 0
        for user_id, report_type, day in due:
            task_name = REPORT_TASKS[report_type]
            queue = resolve_task_queue(task_name)
            limit = resolve_queue_backlog_limit(task_name) or 800
            if int(broker.llen(queue) or 0) >= limit:
                logger.warning("Periodic report dispatch deferred: queue full queue=%s", queue)
                break
            key = (f"periodic-report:{os.getenv('APP_ENV', 'production')}:"
                   f"{report_type}:{user_id}:{day.isoformat()}")
            if not _try_acquire_dispatch_lease(broker, key, ttl_seconds=3600):
                continue
            try:
                current_app.send_task(task_name, kwargs={
                    "user_id": user_id, "scheduled_report_date": day.isoformat(),
                }, queue=queue)
            except Exception:
                broker.delete(key)
                raise
            dispatched += 1
        return {"due": len(due), "dispatched": dispatched}
    finally:
        broker.close()
