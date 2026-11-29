"""Regression for the public manual report versus closed-period write race."""

from contextlib import nullcontext
from datetime import date

import pytest

from backend.celery_task import monthly_report_task, quarterly_report_task, weekly_report_task


@pytest.mark.parametrize("module,kind", [
    (weekly_report_task, "weekly"),
    (monthly_report_task, "monthly"),
    (quarterly_report_task, "quarterly"),
])
@pytest.mark.parametrize("scheduled,expected_status", [
    (False, "already_closed"),
    (True, "ok"),
])
def test_closed_report_wins_over_manual_period_end(monkeypatch, module, kind,
                                                    scheduled, expected_status):
    class Cursor:
        def __init__(self):
            self.commands = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, args):
            self.commands.append((sql, args))
            if "INSERT INTO" in sql:
                # Existing row is a frozen report. PostgreSQL's guarded
                # ON CONFLICT update must refuse a manual replacement.
                self.rowcount = 1 if args[-1] is True else 0

        def fetchone(self):
            return (True, "user")

    class Connection:
        def __init__(self):
            self.cursor_instance = Cursor()
            self.committed = False
            self.closed = False

        def cursor(self):
            return self.cursor_instance

        def commit(self):
            self.committed = True

        def close(self):
            self.closed = True

    connection = Connection()
    published = []
    monkeypatch.setattr(module, "get_db_connection", lambda: connection)
    monkeypatch.setattr(module, "get_user_email_snapshot", lambda _user_id: None)
    monkeypatch.setattr(module, "ai_usage_context", lambda **_kwargs: nullcontext())
    monkeypatch.setattr(module, f"generate_{kind}_report_sections",
                        lambda **_kwargs: {"executive_summary": "Saved evidence"})
    monkeypatch.setattr(module, "publish_periodic_report_ready",
                        lambda *_args: published.append(True))

    result = getattr(module, f"_write_{kind}_report")(
        7, date(2026, 11, 29), [] if scheduled else None,
    )
    assert result["status"] == expected_status
    assert connection.closed and connection.committed
    insert_sql, insert_args = connection.cursor_instance.commands[-1]
    assert f"{kind}_reports.meta_json::jsonb" in insert_sql
    assert "scheduled_closed_period" in insert_sql
    assert insert_args[-1] is scheduled
    assert published == ([True] if scheduled else [])


@pytest.mark.parametrize("module,kind", [
    (weekly_report_task, "weekly"),
    (monthly_report_task, "monthly"),
    (quarterly_report_task, "quarterly"),
])
def test_deactivated_owner_stops_scheduled_report_before_insert(monkeypatch, module, kind):
    class Cursor:
        def __init__(self):
            self.commands = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, args):
            self.commands.append((sql, args))

        def fetchone(self):
            return (False, "user")

    class Connection:
        def __init__(self):
            self.cur = Cursor()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    connection = Connection()
    monkeypatch.setattr(module, "get_db_connection", lambda: connection)
    monkeypatch.setattr(module, "get_user_email_snapshot", lambda _user_id: None)
    monkeypatch.setattr(module, "ai_usage_context", lambda **_kwargs: nullcontext())
    monkeypatch.setattr(module, f"generate_{kind}_report_sections",
                        lambda **_kwargs: {"executive_summary": "Saved evidence"})
    monkeypatch.setattr(module, "publish_periodic_report_ready",
                        lambda *_args: pytest.fail("inactive owner cannot receive report feed"))
    assert getattr(module, f"_write_{kind}_report")(
        7, date(2026, 11, 29), [],
    ) == {"status": "owner_inactive"}
    assert len(connection.cur.commands) == 1
    assert "FOR SHARE" in connection.cur.commands[0][0]
