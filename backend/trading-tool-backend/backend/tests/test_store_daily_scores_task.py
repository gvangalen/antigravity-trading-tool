from backend.celery_task.store_daily_scores_task import run_rule_based_daily_scores
import asyncio
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest


def test_owner_only_score_rebuild_can_skip_downstream_feed(monkeypatch):
    from backend.celery_task import store_daily_scores_task as task_module

    saved = []
    feed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            if "INSERT INTO daily_scores" in sql:
                saved.append(params)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(task_module, "generate_scores_db", lambda *_args, **_kwargs: {
        "scores": {"signal": {"score": 50, "weight": 1}}, "total_score": 50,
    })
    monkeypatch.setattr(task_module.reconcile_coach_feed_score, "delay",
                        lambda *_args: feed.append(True))

    task_module.build_daily_scores_for_user(42, ["AAPL"], publish_feed=False)
    assert len(saved) == 1
    assert feed == []


def test_indicator_change_rebuilds_only_its_asset(monkeypatch):
    from backend.celery_task import store_daily_scores_task as task_module
    from backend.celery_task.celery_app import celery_app
    from backend.services.indicator_score_refresh_service import queue_indicator_score_refresh

    queued = []
    built = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, kwargs: queued.append((name, kwargs)))
    monkeypatch.setattr(task_module, "build_daily_scores_for_user",
                        lambda user_id, symbols=None: built.append((user_id, symbols)))

    assert queue_indicator_score_refresh(7, "eth") is True
    assert queued == [(
        "backend.celery_task.store_daily_scores_task.store_daily_scores_task",
        {"user_id": 7, "symbol": "ETH"},
    )]
    task_module.store_daily_scores_task.run(**queued[0][1])
    assert built == [(7, ["ETH"])]


def test_exact_market_refresh_never_rebuilds_the_legacy_asset(monkeypatch):
    from backend.celery_task import store_daily_scores_task as task_module
    from backend.celery_task.celery_app import celery_app
    from backend.services.indicator_score_refresh_service import queue_indicator_score_refresh

    queued = []
    exact = []
    monkeypatch.setattr(celery_app, "send_task", lambda name, kwargs: queued.append((name, kwargs)))
    monkeypatch.setattr(task_module, "build_daily_scores_for_market",
                        lambda user_id, market_id: exact.append((user_id, market_id)))
    monkeypatch.setattr(task_module, "build_daily_scores_for_user",
                        lambda *_args, **_kwargs: raise_if_called())

    def invoke():
        assert queue_indicator_score_refresh(7, "BTC", market_id=23)
        task_module.store_daily_scores_task.run(**queued[0][1])

    def raise_if_called():
        raise AssertionError("legacy_score_writer_called_for_exact_market")

    invoke()
    assert queued[0][1] == {"user_id": 7, "market_id": 23}
    assert exact == [(7, 23)]


def test_repeated_pair_selection_queues_one_full_refresh(monkeypatch):
    import redis
    from backend.celery_task.celery_app import celery_app
    from backend.services.indicator_score_refresh_service import queue_exact_market_refresh

    queued = []
    keys = set()
    closed = []

    class Throttle:
        def set(self, key, value, *, nx, ex):
            assert nx is True and ex == 60
            if key in keys:
                return False
            keys.add(key)
            return True

        def close(self):
            closed.append(True)

    monkeypatch.setattr(redis, "from_url", lambda *_args, **_kwargs: Throttle())
    monkeypatch.setattr(celery_app, "send_task", lambda name, kwargs: queued.append((name, kwargs)))

    assert queue_exact_market_refresh(23, debounce_seconds=60)
    assert queue_exact_market_refresh(23, debounce_seconds=60)
    assert queued == [("backend.celery_task.market_task.sync_exact_market_snapshots",
                       {"market_id": 23})]
    assert len(closed) == 2


def test_owner_score_repair_does_not_queue_a_second_provider_refresh(monkeypatch):
    import redis
    from backend.celery_task.celery_app import celery_app
    from backend.services.indicator_score_refresh_service import (
        queue_exact_market_owner_repair, queue_exact_market_refresh,
    )

    queued = []
    keys = set()

    class Throttle:
        def set(self, key, value, *, nx, ex):
            if key in keys:
                return False
            keys.add(key)
            return True

        def close(self):
            pass

    monkeypatch.setattr(redis, "from_url", lambda *_args, **_kwargs: Throttle())
    monkeypatch.setattr(celery_app, "send_task", lambda name, kwargs: queued.append((name, kwargs)))

    assert queue_exact_market_refresh(23, debounce_seconds=300)
    assert queue_exact_market_refresh(23, debounce_seconds=300)
    assert queue_exact_market_owner_repair(7, 23)
    assert queue_exact_market_owner_repair(7, 23)
    assert queue_exact_market_owner_repair(8, 23)

    assert [name for name, _ in queued].count(
        "backend.celery_task.market_task.sync_exact_market_snapshots") == 1
    assert [kwargs for name, kwargs in queued if name.endswith("repair_exact_market_owner_scores")] == [
        {"user_id": 7, "market_id": 23}, {"user_id": 8, "market_id": 23},
    ]


def test_run_rule_based_daily_scores_skips_when_previous_run_is_active(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module

    monkeypatch.setattr(task_module, "_try_acquire_rule_based_scores_lease", lambda: None)

    result = run_rule_based_daily_scores()

    assert result["skipped"] is True
    assert result["reason"] == "lease_already_active"


def test_run_rule_based_daily_scores_releases_lease_after_success(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module

    released = []

    class _Cursor:
        def execute(self, sql):
            self._rows = [(30,), (31,)]

        def fetchall(self):
            return self._rows

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def close(self):
            return None

    lease = object()
    users_built = []

    monkeypatch.setattr(task_module, "_try_acquire_rule_based_scores_lease", lambda: lease)
    monkeypatch.setattr(task_module, "_release_rule_based_scores_lease", lambda client: released.append(client))
    monkeypatch.setattr(task_module, "get_db_connection", lambda: _Conn())
    monkeypatch.setattr(task_module, "build_daily_scores_for_user", lambda user_id: users_built.append(user_id))

    run_rule_based_daily_scores()

    assert users_built == [30, 31]
    assert released == [lease]


def test_daily_score_storage_keeps_missing_macro_as_null(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module
    events = []
    monkeypatch.setattr(task_module.reconcile_coach_feed_score, "delay",
                        lambda user_id, symbol: events.append(("feed_dispatch", (user_id, symbol))))

    class Cursor:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            if "pg_advisory_lock" in sql:
                events.append(("lock", params))
            if "INSERT INTO daily_scores" in sql:
                self.conn.saved = params
                events.append(("upsert", None))

        def fetchall(self):
            return [("AAPL",)]

    class Connection:
        saved = None

        def cursor(self):
            return Cursor(self)

        def commit(self):
            events.append(("commit", None))

        def close(self):
            pass

    conn = Connection()
    monkeypatch.setattr(task_module, "get_db_connection", lambda: conn)
    def generate(category, **_):
        events.append(("source_read", category))
        return {
            "scores": {} if category == "macro" else {"signal": {"score": 70, "weight": 1}},
            "total_score": 10 if category == "macro" else 70,
        }

    monkeypatch.setattr(task_module, "generate_scores_db", generate)

    task_module.build_daily_scores_for_user(7)

    assert conn.saved[:5] == (7, "AAPL", None, 70, 70)
    assert conn.saved[5] is None  # The retired AI setup score is never stored.
    assert events[0] == ("lock", (task_module.SCORE_OWNER_LOCK_NAMESPACE, 7))
    assert [event[0] for event in events][-3:] == ["upsert", "commit", "feed_dispatch"]
    assert events[-1][1] == (7, "AAPL")


def test_feed_recovery_republishes_recent_saved_report_without_duplicate(monkeypatch):
    from datetime import date
    import backend.celery_task.store_daily_scores_task as task_module
    from backend.celery_task import daily_report_task

    published = []
    snapshot = {"assets": [{"symbol": "BTC", "pair": "BTC/EUR",
                             "score_status": "available", "benchmark_score": 40.7}]}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            self.sql = sql

        def fetchall(self):
            return [(7, date(2026, 11, 19), snapshot, None)] if "FROM daily_reports" in self.sql else []

        def fetchone(self):
            return (None, None, None)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(daily_report_task, "_publish_daily_report_ready_feed",
                        lambda user_id, report_date, report: published.append((user_id, report_date, report)))
    assert task_module.recover_coach_feed_events() == 1
    assert published == [(7, date(2026, 11, 19), {"score_source_snapshot": snapshot})]


def test_daily_report_backfill_is_independent_and_retries_other_owners(monkeypatch):
    from datetime import date
    from backend.celery_task import daily_report_task
    import backend.celery_task.store_daily_scores_task as task_module

    published = []
    observed_sql = []
    snapshot = {"assets": [{"pair": "BTC/EUR", "score_status": "available",
                             "benchmark_score": 44.3}]}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            observed_sql.append(sql)

        def fetchall(self):
            return [(7, date(2026, 11, 22), json.dumps(snapshot)),
                    (8, date(2026, 11, 23), snapshot)]

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    def publish(user_id, report_date, report):
        published.append((user_id, report_date, report))
        if user_id == 7:
            raise RuntimeError("one owner unavailable")

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(daily_report_task, "_publish_daily_report_ready_feed", publish)

    assert task_module.recover_daily_report_feed.run() == 1
    assert [item[0] for item in published] == [7, 8]
    assert published[1][2] == {"score_source_snapshot": snapshot}
    assert "NOT EXISTS" in observed_sql[0]
    assert "f.user_id=r.user_id" in observed_sql[0]
    assert "FLOOR(EXTRACT(EPOCH FROM NOW()) / 600)" in observed_sql[0]
    assert "r.report_date >= CURRENT_DATE - 2" in observed_sql[0]
    assert "PARTITION BY r.report_date" in observed_sql[0]
    assert "WHERE date_rank <= 12" in observed_sql[0]
    assert "ORDER BY report_date DESC, date_rank" in observed_sql[0]
    assert "setups" not in observed_sql[0]


def test_feed_recovery_upgrades_recent_generic_report_but_skips_missing_attention(monkeypatch):
    from datetime import date
    import backend.celery_task.store_daily_scores_task as task_module
    from backend.celery_task import daily_report_task

    published = []
    with_attention = {"assets": [{"symbol": "BTC", "pair": "BTC/USDT",
                                  "score_status": "available", "benchmark_score": 42.3}]}
    without_attention = {"assets": []}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            self.sql = sql

        def fetchall(self):
            if "FROM daily_reports" in self.sql:
                return [(7, date(2026, 11, 20), with_attention, {"report_type": "daily"}),
                        (8, date(2026, 11, 20), without_attention, {"report_type": "daily"})]
            return []

        def fetchone(self):
            return (None, None, None)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(daily_report_task, "_publish_daily_report_ready_feed",
                        lambda user_id, report_date, report:
                        published.append((user_id, report_date, report)))
    assert task_module.recover_coach_feed_events() == 1
    assert published == [(7, date(2026, 11, 20), {"score_source_snapshot": with_attention})]


@pytest.mark.parametrize("closed,existing_evidence", [
    (False, None),
    (True, {"scheduled_closed_period": False}),
])
def test_feed_recovery_republishes_saved_periodic_report(monkeypatch, closed, existing_evidence):
    from datetime import date
    import backend.celery_task.store_daily_scores_task as task_module
    from backend.celery_task import report_feed

    published = []
    statements = []
    report = {"score_source_snapshot": {"assets": [
        {"symbol": "SPY", "score_status": "missing", "benchmark_score": None}]}}
    if closed:
        report["scheduled_closed_period"] = True

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            self.sql = sql
            statements.append(sql)

        def fetchall(self):
            return [(7, 'weekly', date(2026, 11, 19), json.dumps(report), existing_evidence)] if "FROM weekly_reports" in self.sql else []

        def fetchone(self):
            return ('weekly_reports', None, None)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(report_feed, "publish_periodic_report_ready",
                        lambda user_id, report_type, report_date, saved:
                        published.append((user_id, report_type, report_date, saved)))
    assert task_module.recover_coach_feed_events() == 1
    assert published == [(7, 'weekly', date(2026, 11, 19), report)]
    assert "p.saved_at" in statements[3]
    assert "(to_jsonb(p)->>'meta_json')::jsonb->>'generated_at'" in statements[3]
    assert "p.saved_meta->>'scheduled_closed_period' = 'true'" in statements[3]
    assert "p.report_date >= CURRENT_DATE - 2" not in statements[3]


def test_feed_recovery_dispatches_new_or_changed_paper_decisions(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module

    statements = []
    sent = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            statements.append(sql)

        def fetchall(self):
            return [(7, 91)] if len(statements) == 1 else []

        def fetchone(self):
            return (None, None, None)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(task_module.publish_coach_bot_decision, "delay",
                        lambda user_id, decision_id: sent.append((user_id, decision_id)))
    assert task_module.recover_coach_feed_events() == 1
    assert sent == [(7, 91)]
    assert len(statements) == 4
    assert "initial_decision_id" in statements[0]
    assert "f.user_id=d.user_id" in statements[0]
    assert "f.evidence->>'status' IS DISTINCT FROM d.status" in statements[0]
    assert "f.evidence->>'order_status' IS DISTINCT FROM o.status" in statements[0]
    assert "'hold'" in statements[0]
    assert "setups" not in statements[0]
    assert "daily_reports" in statements[1]
    assert "to_jsonb(r)->'executive_summary' IS NOT NULL" in statements[1]
    assert "f.user_id=r.user_id" in statements[1]
    assert "strategy-next-step:" in statements[3]
    assert "paper-next-step:" in statements[3]
    assert "to_regclass('weekly_reports')" in statements[2]
    assert task_module._confirmed_component_score({
        "total_score": 10, "scores": {"unused": {"weight": 0}},
    }) is None


def test_feed_recovery_retries_recent_setup_journey_without_scores(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module

    dispatched = []

    class Cursor:
        query = ""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql):
            self.query = sql
            Cursor.query = sql

        def fetchall(self):
            return [(7, "BTC", 34)] if "strategy-next-step:" in self.query else []

        def fetchone(self):
            return (None, None, None)

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    from backend.celery_task.celery_app import celery_app
    monkeypatch.setattr(celery_app, "send_task",
                        lambda name, *, args: dispatched.append((name, args)))
    assert task_module.recover_coach_feed_events() == 1
    assert dispatched == [(
        "backend.celery_task.store_daily_scores_task.reconcile_coach_feed_journey",
        [7, "BTC", 34],
    )]
    assert "JOIN users u ON u.id=s.user_id AND u.is_active=TRUE" in Cursor.query
    assert "strategy_card.status='resolved'" in Cursor.query
    assert "paper_card.status='resolved'" in Cursor.query
    assert "FLOOR(EXTRACT(EPOCH FROM NOW()) / 600)" in Cursor.query


def test_saved_hold_publishes_dated_paper_review_without_ai_or_order(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module
    from backend.services.finn_coach_feed_service import FinnCoachFeedService

    published = []
    ai_jobs = []
    decision_time = datetime(2026, 11, 15, 19, 0)

    class Result:
        def mappings(self):
            return self

        def first(self):
            return {"id": 91, "bot_id": 12, "symbol": "BTC", "market_id": 7,
                    "decision_kind": "assessment", "action": "hold",
                    "status": "planned", "decision_ts": decision_time,
                    "amount_eur": 0, "reason_json": ["Score buiten zone"],
                    "filled_amount_eur": None, "order_status": None,
                    "bot_name": "BTC Paper", "is_live": False}

    class Session:
        def __init__(self):
            self.locked = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, sql, params):
            if "pg_advisory_xact_lock" in str(sql):
                assert params == {"key": "finn-feed:42:bot-decision:91"}
                self.locked = True
                return None
            assert self.locked, "decision and order must be read under the feed lock"
            assert "d.user_id=:user_id" in str(sql)
            assert params == {"decision_id": 91, "user_id": 42}
            return Result()

        async def commit(self):
            pass

    async def publish(_self, **kwargs):
        published.append(kwargs)
        return "card"

    monkeypatch.setattr("backend.infrastructure.database.async_session_factory", lambda: Session())
    monkeypatch.setattr("backend.celery_task.finn_v2_task._run_async", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(FinnCoachFeedService, "publish", publish)
    monkeypatch.setattr(task_module.generate_coach_feed_copy, "delay",
                        lambda *args: ai_jobs.append(args))
    task_module.publish_coach_bot_decision.run(42, 91)
    assert published[0]["event_key"] == "bot-decision:91"
    assert published[0]["evidence"]["action"] == "hold"
    assert published[0]["source_observed_at"] == decision_time.replace(tzinfo=timezone.utc)
    assert published[0]["expires_at"] > published[0]["source_observed_at"]
    assert ai_jobs == []


def test_overlapping_owner_rebuilds_write_newest_source_evidence_last(monkeypatch):
    import backend.celery_task.store_daily_scores_task as task_module
    monkeypatch.setattr(task_module.reconcile_coach_feed_score, "delay", lambda *_: None)
    import backend.celery_task.store_daily_scores_task as task_module

    owner_lock = threading.Lock()
    first_read = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    source = {"score": 20}
    committed = []

    class Cursor:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            if "pg_advisory_lock" in sql:
                owner_lock.acquire()
                self.connection.locked = True
            elif "INSERT INTO daily_scores" in sql:
                self.connection.saved = params

    class Connection:
        locked = False
        saved = None

        def cursor(self):
            return Cursor(self)

        def commit(self):
            if self.saved is not None:
                committed.append(self.saved)
                self.saved = None

        def rollback(self):
            pass

        def close(self):
            if self.locked:
                owner_lock.release()
                self.locked = False

    def generate(category, **_):
        score = source["score"]
        if threading.current_thread().name == "first" and category == "macro":
            first_read.set()
            assert release_first.wait(2)
        return {"scores": {"signal": {"score": score, "weight": 1}}, "total_score": score}

    monkeypatch.setattr(task_module, "get_db_connection", Connection)
    monkeypatch.setattr(task_module, "generate_scores_db", generate)

    def rebuild(started=None):
        if started is not None:
            started.set()
        task_module.build_daily_scores_for_user(7, symbols=["ETH"])

    first = threading.Thread(target=rebuild, name="first")
    second = threading.Thread(target=rebuild, args=(second_started,), name="second")
    first.start()
    assert first_read.wait(2)
    source["score"] = 40
    second.start()
    assert second_started.wait(2)
    release_first.set()
    first.join(2)
    second.join(2)

    assert not first.is_alive() and not second.is_alive()
    assert len(committed) == 2
    assert committed[0][2] == 20  # older macro score
    assert committed[-1][2:5] == (40, 40, 40)
