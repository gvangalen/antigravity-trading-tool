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
    assert schedule.due_periods(date(2026, 11, 30), 0) == ()
    assert schedule.due_periods(date(2026, 11, 30), 1) == (
        ("weekly", date(2026, 11, 29)),
        ("monthly", date(2026, 10, 31)),
        ("quarterly", date(2026, 9, 30)),
    )
    # A missed Sunday run remains due throughout the following week.
    assert schedule.due_periods(date(2026, 12, 5), 23)[0] == ("weekly", date(2026, 11, 29))
    assert schedule.due_periods(date(2027, 1, 1), 1)[1:] == (
        ("monthly", date(2026, 12, 31)),
        ("quarterly", date(2026, 12, 31)),
    )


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
        return ({"scheduled_closed_period": True},) if self.exists else None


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
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: (date(2026, 11, 30), 1))
    called = []
    result = schedule.run_scheduled_report(7, "weekly", "2026-11-29", called.append)
    assert result == {"status": "already_exists"}
    assert called == []
    assert conn.closed


def test_manual_period_end_report_does_not_suppress_closed_edition():
    cursor = Cursor(exists=True)
    cursor.execute("SELECT meta_json FROM weekly_reports", (7, date(2026, 11, 29)))
    cursor.fetchone = lambda: ({"scheduled_closed_period": False},)
    assert schedule._existing_report(
        cursor, user_id=7, report_type="weekly", report_date=date(2026, 11, 29),
    ) is False


def test_inactive_owner_cannot_persist_report_after_generation():
    cursor = Cursor(owner=(False, "user"))
    assert schedule.lock_active_owner_for_report(cursor, 7) is False
    assert "FOR SHARE" in cursor.sql[-1][0]


@pytest.mark.parametrize("owner,local,lock", [
    ((False, "user", "Europe/Amsterdam"), (date(2026, 11, 30), 1), True),
    ((True, "guest", "Europe/Amsterdam"), (date(2026, 11, 30), 1), True),
    ((True, "user", "Europe/Amsterdam"), (date(2026, 11, 29), 22), True),
    ((True, "user", "Europe/Amsterdam"), (date(2026, 11, 30), 0), True),
    ((True, "user", "Europe/Amsterdam"), (date(2026, 11, 30), 1), False),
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
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: (date(2026, 11, 30), 1))
    snapshots = [{"report_date": "2026-11-29", "snapshot": {"assets": []}}]
    monkeypatch.setattr(schedule, "_closed_daily_snapshots", lambda *_args, **_kwargs: snapshots)

    def generate(day, evidence):
        assert not conn.closed
        assert day == date(2026, 11, 29)
        assert evidence == snapshots
        return {"status": "ok"}

    assert schedule.run_scheduled_report(7, "weekly", "2026-11-29", generate) == {"status": "ok"}
    assert conn.closed


def test_closed_evidence_uses_observed_local_date_not_server_report_date():
    class DailyCursor:
        def execute(self, sql, args):
            assert "FROM daily_reports" in sql
            assert args == (7, date(2026, 11, 22), date(2026, 11, 30))

        def fetchall(self):
            def saved(instant, score):
                return {"observed_at": instant, "report_v2": {
                    "version": 2, "plans": [{"symbol": "BTC", "pair": "BTC/USDT", "market_id": 2}],
                    "portfolio": {}, "automation": {},
                }, "assets": [{"symbol": "BTC", "pair": "BTC/USDT", "market_id": 2,
                              "benchmark_score": score}]}

            return [
                (date(2026, 11, 30), saved("2026-11-30T05:20:00+00:00", 51)),
                (date(2026, 11, 29), saved("2026-11-29T05:20:00+00:00", 49)),
                (date(2026, 11, 28), saved("2026-11-28T05:20:00+00:00", 47)),
                (date(2026, 11, 27), {"observed_at": "2026-11-27T05:20:00+00:00",
                                       "report_v2": {"version": 2}, "assets": [{"symbol": "BTC"}]}),
            ]

    rows = schedule._closed_daily_snapshots(
        DailyCursor(), user_id=7, report_type="weekly",
        report_date=date(2026, 11, 29), zone_name="America/Los_Angeles",
    )
    assert [row["report_date"] for row in rows] == ["2026-11-27", "2026-11-28", "2026-11-29"]
    assert rows[-1]["snapshot"]["assets"][0]["benchmark_score"] == 51


def test_missing_daily_evidence_waits_for_later_catchup(monkeypatch):
    conn = Connection(Cursor())
    monkeypatch.setattr(schedule, "get_db_connection", lambda: conn)
    monkeypatch.setattr(schedule, "owner_local_date", lambda *_: (date(2026, 11, 30), 1))
    monkeypatch.setattr(schedule, "_closed_daily_snapshots", lambda *_args, **_kwargs: [])
    called = []
    assert schedule.run_scheduled_report(7, "weekly", "2026-11-29", called.append) == {
        "status": "waiting_for_daily_evidence",
    }
    assert called == []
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
            self.args = _args

        def fetchall(self):
            assert "is_active = TRUE" in self.sql
            assert "'admin'" in self.sql
            return [(7, "Europe/Amsterdam"), (8, "America/Los_Angeles"), (9, None)]

        def fetchone(self):
            return ({"scheduled_closed_period": True},) if (
                "monthly_reports" in self.sql or "quarterly_reports" in self.sql
                or self.args[0] == 8
            ) else None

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
        "Europe/Amsterdam": (date(2026, 11, 30), 1),
        "America/Los_Angeles": (date(2026, 11, 29), 23),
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
