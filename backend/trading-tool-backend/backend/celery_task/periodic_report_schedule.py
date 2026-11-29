"""Dispatch end-of-period FINN reports in each owner's saved time zone."""

import logging
import os
import json
from datetime import date, datetime, timedelta, timezone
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


def last_closed_period_end(day: date, report_type: str) -> date:
    """The most recent fully closed owner-local calendar period."""
    if report_type == "weekly":
        return day - timedelta(days=day.weekday() + 1)
    if report_type == "monthly":
        return day.replace(day=1) - timedelta(days=1)
    if report_type == "quarterly":
        quarter_start = day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)
        return quarter_start - timedelta(days=1)
    raise ValueError("invalid_report_type")


def period_start(end: date, report_type: str) -> date:
    if report_type == "weekly":
        return end - timedelta(days=6)
    if report_type == "monthly":
        return end.replace(day=1)
    if report_type == "quarterly":
        return end.replace(month=((end.month - 1) // 3) * 3 + 1, day=1)
    raise ValueError("invalid_report_type")


def due_periods(day: date, hour: int) -> tuple[tuple[str, date], ...]:
    # Wait beyond the local boundary; retry the latest missing period until
    # the next period closes. No server/Amsterdam calendar assumptions.
    if hour < 1:
        return ()
    return tuple((kind, last_closed_period_end(day, kind)) for kind in REPORT_TASKS)


def _closed_daily_snapshots(cur, *, user_id: int, report_type: str,
                            report_date: date, zone_name: str) -> list[dict]:
    start = period_start(report_date, report_type)
    # Daily report_date is server-dated. Read one day beyond each edge, then
    # bind every frozen snapshot to its actual owner-local observed_at date.
    # A calendar quarter has at most 92 days; the two edge dates fit in 100.
    cur.execute("""
        SELECT report_date, score_source_snapshot FROM daily_reports
        WHERE user_id = %s AND report_date BETWEEN %s AND %s
        ORDER BY report_date DESC LIMIT 100
    """, (user_id, start - timedelta(days=1), report_date + timedelta(days=1)))
    by_day = {}
    zone = ZoneInfo(zone_name)
    for _stored_date, raw in cur.fetchall():
        try:
            snapshot = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("assets"), list):
                continue
            report_v2 = snapshot.get("report_v2")
            if (not isinstance(report_v2, dict) or report_v2.get("version") != 2
                    or not isinstance(report_v2.get("plans"), list)
                    or not isinstance(report_v2.get("portfolio"), dict)
                    or not isinstance(report_v2.get("automation"), dict)):
                continue
            if any(not isinstance(asset, dict) or not any(
                isinstance(plan, dict) and all(plan.get(key) == asset.get(key)
                                               for key in ("symbol", "pair", "market_id"))
                for plan in report_v2["plans"]
            ) for asset in snapshot["assets"]):
                continue
            observed = datetime.fromisoformat(str(snapshot.get("observed_at") or "").replace("Z", "+00:00"))
            if observed.tzinfo is None:
                continue
            local_day = observed.astimezone(zone).date()
            if start <= local_day <= report_date:
                previous = by_day.get(local_day)
                if previous is None or observed > previous[0]:
                    by_day[local_day] = (observed, snapshot)
        except (TypeError, ValueError):
            continue
    return [{"report_date": day.isoformat(), "snapshot": by_day[day][1]}
            for day in sorted(by_day)]


def _existing_report(cur, *, user_id: int, report_type: str, report_date: date) -> bool:
    # Table name comes only from the fixed internal mapping.
    cur.execute(
        f"SELECT meta_json FROM {REPORT_TABLES[report_type]} WHERE user_id = %s AND report_date = %s LIMIT 1",
        (user_id, report_date),
    )
    row = cur.fetchone()
    if row is None:
        return False
    try:
        meta = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    except (TypeError, ValueError):
        return False
    # A manual report on the final calendar day is still an in-progress
    # report. It must not suppress its later frozen, closed-period edition.
    return isinstance(meta, dict) and meta.get("scheduled_closed_period") is True


def lock_active_owner_for_report(cur, user_id: int) -> bool:
    """Recheck owner state immediately before a scheduled report is stored."""
    cur.execute("SELECT is_active, role FROM users WHERE id = %s FOR SHARE", (user_id,))
    row = cur.fetchone()
    return bool(row and row[0] is True and row[1] in {"user", "admin"})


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
                    or local is None or day != last_closed_period_end(local[0], report_type)
                    or local[1] < 1):
                return {"status": "not_due"}
            if _existing_report(cur, user_id=user_id, report_type=report_type, report_date=day):
                return {"status": "already_exists"}
            snapshots = _closed_daily_snapshots(
                cur, user_id=user_id, report_type=report_type,
                report_date=day, zone_name=owner[2],
            )
            if not snapshots:
                return {"status": "waiting_for_daily_evidence"}
        return generate(day, snapshots)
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
                for report_type, report_date in due_periods(*local):
                    if not _existing_report(cur, user_id=user_id, report_type=report_type,
                                            report_date=report_date):
                        due.append((user_id, report_type, report_date))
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
