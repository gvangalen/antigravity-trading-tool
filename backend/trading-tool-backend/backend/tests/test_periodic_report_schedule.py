from datetime import date, datetime, timezone

import pytest

from backend.celery_task import periodic_report_schedule as schedule


@pytest.mark.parametrize("moment,zone,expected", [
    (datetime(2026, 11, 29, 21, tzinfo=timezone.utc), "Europe/Amsterdam", (date(2026, 11, 29), 22)),
    (datetime(2026, 11, 30, 6, tzinfo=timezone.utc), "America/Los_Angeles", (date(2026, 11, 29), 22)),
    (datetime(2026, 12, 31, 9, tzinfo=timezone.utc), "Pacific/Kiritimati", (date(2026, 12, 31), 23)),
])
def test_saved_owner_zone_sets_local_report_day(moment, zone, expected):
    assert schedule.owner_local_date(moment, zone) == expected


@pytest.mark.parametrize("zone", [None, "", "invalid/zone"])
def test_unknown_owner_zone_does_not_fall_back_to_server_zone(zone):
    assert schedule.owner_local_date(datetime(2026, 11, 29, tzinfo=timezone.utc), zone) is None


def test_period_boundaries_and_no_early_report():
    assert schedule.due_report_types(date(2026, 11, 29), 21) == ()
    assert schedule.due_report_types(date(2026, 11, 29), 22) == ("weekly",)
    assert schedule.due_report_types(date(2026, 11, 30), 22) == ("monthly",)
    assert schedule.due_report_types(date(2026, 12, 31), 22) == ("monthly", "quarterly")
    assert schedule.due_report_types(date(2027, 1, 3), 22) == ("weekly",)


class Cursor:
    def __init__(self, *, owner=(True, "user", "Europe/Amsterdam"), exists=False, lock=True):
        self.owner = owner
        self.exists = exists
        self.lock = lock
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, args=None):
        self.sql.append((sql, args))

    def fetchone(self):
        sql = self.sql[-1][0]
        if "pg_try_advisory_lock" in sql:
            return (self.lock,)
        if "FROM users" in sql:
            return self.owner
        return (1,) if self.exists else None


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def test_scheduled_generation_reuses_existing_report(monkeypatch):
    cursor = Cursor(exists=True)
    conn = Connection(cursor)
    monkeypatch.setattr(schedule, "get_db_connection", lambda: conn)
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: (date(2026, 11, 29), 22))
    called = []
    result = schedule.run_scheduled_report(7, "weekly", "2026-11-29", called.append)
    assert result == {"status": "already_exists"}
    assert called == []
    assert conn.closed


@pytest.mark.parametrize("owner,local,lock", [
    ((False, "user", "Europe/Amsterdam"), (date(2026, 11, 29), 22), True),
    ((True, "guest", "Europe/Amsterdam"), (date(2026, 11, 29), 22), True),
    ((True, "user", "Europe/Amsterdam"), (date(2026, 11, 30), 22), True),
    ((True, "user", "Europe/Amsterdam"), (date(2026, 11, 29), 22), False),
])
def test_scheduled_generation_fails_closed_before_ai(monkeypatch, owner, local, lock):
    cursor = Cursor(owner=owner, lock=lock)
    conn = Connection(cursor)
    monkeypatch.setattr(schedule, "get_db_connection", lambda: conn)
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: local)
    called = []
    result = schedule.run_scheduled_report(7, "weekly", "2026-11-29", called.append)
    assert result["status"] in {"not_due", "already_running"}
    assert called == []
    assert conn.closed


def test_scheduled_generation_passes_local_date_and_holds_lock(monkeypatch):
    cursor = Cursor()
    conn = Connection(cursor)
    monkeypatch.setattr(schedule, "get_db_connection", lambda: conn)
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: (date(2026, 11, 29), 23))

    def generate(day):
        assert not conn.closed
        assert day == date(2026, 11, 29)
        return {"status": "ok"}

    assert schedule.run_scheduled_report(7, "weekly", "2026-11-29", generate) == {"status": "ok"}
    assert conn.closed


def test_dispatch_only_missing_due_report_with_owner_date(monkeypatch):
    class DispatchCursor:
        def __init__(self):
            self.sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, _args=None):
            self.sql = sql

        def fetchall(self):
            assert "is_active = TRUE" in self.sql
            assert "'admin'" in self.sql
            return [(7, "Europe/Amsterdam"), (8, "America/Los_Angeles"), (9, None)]

        def fetchone(self):
            return None

    class Broker:
        def __init__(self):
            self.keys = set()
            self.closed = False

        def llen(self, _queue):
            return 0

        def set(self, key, *_args, **_kwargs):
            if key in self.keys:
                return False
            self.keys.add(key)
            return True

        def close(self):
            self.closed = True

    conn = Connection(DispatchCursor())
    broker = Broker()
    sent = []
    monkeypatch.setattr(schedule, "get_db_connection", lambda: conn)
    monkeypatch.setattr(schedule, "_broker_client", lambda: broker)
    monkeypatch.setattr(schedule, "owner_local_date", lambda _now, zone: {
        "Europe/Amsterdam": (date(2026, 11, 29), 22),
        "America/Los_Angeles": (date(2026, 11, 29), 21),
    }.get(zone))
    monkeypatch.setattr(schedule.current_app, "send_task",
                        lambda name, **kwargs: sent.append((name, kwargs)))
    result = schedule.dispatch_due_periodic_reports()
    assert result == {"due": 1, "dispatched": 1}
    assert sent == [(schedule.REPORT_TASKS["weekly"], {
        "kwargs": {"user_id": 7, "scheduled_report_date": "2026-11-29"},
        "queue": schedule.resolve_task_queue(schedule.REPORT_TASKS["weekly"]),
    })]
    assert conn.closed and broker.closed
