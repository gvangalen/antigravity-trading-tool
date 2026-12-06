from types import SimpleNamespace

from backend.celery_task import daily_report_task as module


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    def execute(self, query, params):
        assert "NOT EXISTS" in str(query)
        assert len(params) == 1
        return self

    def all(self):
        return self.rows

    def close(self):
        self.closed = True


class _Broker:
    def __init__(self, depth=0):
        self.depth = depth
        self.closed = False

    def llen(self, queue):
        assert queue == "report_generation"
        return self.depth

    def delete(self, key):
        raise AssertionError(f"unexpected lease deletion: {key}")

    def close(self):
        self.closed = True


def test_recovery_enqueues_only_missing_owners_once(monkeypatch):
    conn = _Session([(11,), (12,)])
    broker = _Broker()
    calls = []
    leases = set()
    monkeypatch.setattr(module, "SessionLocal", lambda: conn)
    monkeypatch.setattr(module, "_broker_client", lambda: broker)
    monkeypatch.setattr(module, "current_app", SimpleNamespace(
        send_task=lambda name, kwargs, queue: calls.append((name, kwargs, queue)),
    ))

    def lease(_broker, key, ttl_seconds):
        assert ttl_seconds == 3600
        if key in leases:
            return False
        leases.add(key)
        return True

    monkeypatch.setattr(module, "_try_acquire_dispatch_lease", lease)

    result = module.recover_missing_daily_reports()
    assert result["missing"] == 2
    assert result["enqueued"] == 2
    assert [call[1]["user_id"] for call in calls] == [11, 12]
    assert all(call[1]["skip_existing"] is True for call in calls)
    assert all(call[2] == "report_generation" for call in calls)
    assert module.recover_missing_daily_reports()["enqueued"] == 0
    assert conn.closed and broker.closed


def test_recovery_respects_report_queue_capacity(monkeypatch):
    broker = _Broker(depth=800)
    monkeypatch.setattr(module, "SessionLocal", lambda: _Session([(11,)]))
    monkeypatch.setattr(module, "_broker_client", lambda: broker)
    monkeypatch.setattr(module, "current_app", SimpleNamespace(
        send_task=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("queued")),
    ))
    assert module.recover_missing_daily_reports()["enqueued"] == 0


def test_recovery_task_does_not_replace_existing_report(monkeypatch):
    class _ExistingRow:
        def first(self):
            return (1,)

    class _Session:
        def execute(self, *_):
            return _ExistingRow()

        def close(self):
            self.closed = True

    session = _Session()
    monkeypatch.setattr(module, "SessionLocal", lambda: session)
    monkeypatch.setattr(module, "generate_unified_daily_report_sections",
                        lambda **_: (_ for _ in ()).throw(AssertionError("generated")))
    assert module.generate_daily_report(11, skip_existing=True) == {"status": "already_exists"}
    assert session.closed


def test_feed_copy_retry_does_not_add_jobs_to_saturated_ai_queue(monkeypatch):
    from backend.celery_task import store_daily_scores_task as feed_module

    class _BusyBroker:
        closed = False

        def llen(self, queue):
            assert queue == "ai_generation"
            return 100

        def close(self):
            self.closed = True

    broker = _BusyBroker()
    from backend.celery_task import dispatcher
    monkeypatch.setattr(dispatcher, "_broker_client", lambda: broker)
    from backend.utils import db as legacy_db
    monkeypatch.setattr(legacy_db, "get_db_connection",
                        lambda: (_ for _ in ()).throw(AssertionError("database queried")))
    assert feed_module.retry_coach_feed_copy() == 0
    assert broker.closed
