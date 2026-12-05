from __future__ import annotations

import pytest
import yaml
from pathlib import Path
import inspect
import hashlib
from contextlib import contextmanager

from backend.scripts import probe_protected_confirmed_lesson_pairs as probe
from backend.services.finn_v2_personal_asset_outlook_answer import render_personal_asset_outlook_answer


WORKFLOW_PATH = Path(__file__).resolve().parents[4] / ".github/workflows/finn-production-qa.yml"


SHA = "a" * 40
NAMESPACE = "qa-123456-1-aaaaaaaa-bbbbbbbb"


@pytest.mark.parametrize("action,flag,actions", [
    ("audit", "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "0"),
    ("cleanup", "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "1"),
])
def test_authorization_is_exact_and_execution_free(monkeypatch, action, flag, actions):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", actions)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    assert probe._authorized(NAMESPACE, SHA, action=action) == 99
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._authorized(NAMESPACE, SHA, action=action)


def test_legacy_pair_journey_retires_before_any_fixture_action(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    with pytest.raises(RuntimeError, match="lesson_pair_journey_retired"):
        probe._authorized(NAMESPACE, SHA, action="run")


@pytest.mark.parametrize("namespace,sha", [
    ("qa-123456-1-bbbbbbbb-aaaaaaaa", SHA),
    ("qa-123456-1-aaaaaaaa-bbbbbbbb-extra", SHA),
    (NAMESPACE, "b" * 40),
])
def test_authorization_rejects_other_run_or_sha(monkeypatch, namespace, sha):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._authorized(namespace, sha, action="audit")


def test_exact_old_fixture_identity_is_separate_from_current_release(monkeypatch):
    namespace = "qa-47200820958-1-cd1932c9-bbbbbbbb"
    current_sha = "b" * 40
    origin_sha = "cd1932c96527a4fc85ff853613c92443647d43dc"
    monkeypatch.setattr(probe, "RECOVERY_FIXTURE_SHA_BY_RUN", {
        ("47200820958", "1"): (origin_sha, hashlib.sha256(namespace.encode()).hexdigest()),
    })
    assert probe._fixture_release_sha(namespace, current_sha, action="audit") == origin_sha
    assert probe._fixture_release_sha(namespace, current_sha, action="cleanup") == origin_sha
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha(namespace, current_sha, action="run")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha("qa-47200820959-1-cd1932c9-bbbbbbbb", current_sha, action="audit")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha("qa-47200820958-1-aaaaaaaa-bbbbbbbb", current_sha, action="audit")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha("qa-47200820958-1-cd1932c9-cccccccc", current_sha, action="audit")
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    assert probe._authorized(namespace, current_sha, action="audit") == 99


def test_second_exact_recovery_binding_rejects_other_namespace():
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha("qa-47280150174-1-d1748295-aaaaaaaa", SHA, action="audit")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._fixture_release_sha("qa-47280150175-1-d1748295-aaaaaaaa", SHA, action="audit")


def test_workflow_gates_and_persists_all_lesson_pair_flags():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    choices = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]
    assert set(choices["options"]) >= {
        "confirmed_lesson_pair_journey",
        "confirmed_lesson_pair_fixture_audit",
        "confirmed_lesson_pair_fixture_cleanup",
    }
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    run_script = source.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    for flag in ("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR",
                 "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY"):
        assert f"export {flag}=0" in source
        assert f"export {flag}=1" in source
        assert f'export {flag}=$(printf \'%q\' "${flag}")' in run_script
    cleanup_guard = source.split('if [ "$QA_PROFILE" = "confirmed_lesson_pair_fixture_cleanup" ]', 1)[1].split('fi', 1)[0]
    assert "-[0-9a-f]{8}-[0-9a-f]{8}$" in cleanup_guard


def test_synthetic_fixture_without_historical_order_pair_cannot_prove_lesson_pair():
    inventory = {"scope": "read_saved_setup_inventory", "status": "completed",
                 "data": {"complete": True, "setups": [{"symbol": "BTC", "pair": "BTC/USDT",
                           "name": "QA setup", "linked_bots": [{"bot_id": 129}]}]}}
    lessons = {"scope": "read_confirmed_lessons", "status": "completed",
               "data": {"lessons": [{"symbol": "BTC", "bot_id": 129,
                        "confirmed_lesson": {"lesson_text": probe.LESSON,
                        "confirmed_at": "2026-12-03T12:00:00+00:00",
                        "source": "user_confirmed_reflection_not_trade_fact_or_original_plan"}}]}}
    # This legacy fixture seeds a review without an opening order. Its bot's
    # current setup cannot establish the pair of the historical reflection.
    for pair in ("BTC/USDT", "BTC/EUR"):
        trace = ({"name": "get_personal_asset_outlook", "result": {
            "personal_asset_scope": {"asset": "BTC", "pair": pair, "market_scope": "exact"},
            "results": [inventory, lessons],
        }},)
        answer = render_personal_asset_outlook_answer(
            trace, asset="BTC", user_time_zone="Europe/Amsterdam",
            message=f"Zijn er bevestigde tradelessen over {pair}?",
        )
        assert answer is not None
        assert probe.LESSON not in answer


def test_synthetic_review_supplies_required_base_currency():
    migration = (Path(__file__).resolve().parents[1] / "scripts/migrations"
                 / "2026_10_19_finn_exchange_attested_reviews.py")
    assert "ALTER COLUMN base_currency SET NOT NULL" in migration.read_text(encoding="utf-8")
    seed = inspect.getsource(probe._seed)
    review_insert = seed.split("INSERT INTO finn_trade_reviews", 1)[1].split("RETURNING id", 1)[0]
    assert "(user_id,bot_id,symbol,base_currency,execution_environment" in review_insert
    assert "'BTC','BTC','paper'" in review_insert


def test_seeded_setup_satisfies_production_legacy_dca_fields():
    seed = inspect.getsource(probe._seed)
    setup_insert = seed.split("INSERT INTO setups", 1)[1].split("RETURNING id", 1)[0]
    for column in ("market_id", "dca_frequency", "min_benchmark_score",
                   "max_benchmark_score", "last_validated"):
        assert column in setup_insert
    assert "'dca','daily',0,100,NOW(),NOW()" in setup_insert


def test_turn_diagnostic_is_fixed_and_contains_no_private_values():
    raw = {
        "status": "completed", "text": f"private {probe.LESSON} token-123",
        "proposal": False, "execute_allowed": False, "personal_tool_seen": True,
        "personal_scope": {"asset": "BTC", "pair": "BTC/USDT", "market_scope": "exact",
                           "private": "token-123"},
        "lesson_rows": [{"status": "completed", "data": {"lessons": [
            {"review_id": 987, "confirmed_lesson": {"lesson_text": probe.LESSON}}
        ]}}],
    }
    diagnostic = probe._turn_diagnostic(raw, "BTC/USDT")
    assert diagnostic == {
        "terminal_status": "completed", "personal_tool_seen": True,
        "exact_pair_scope": True, "lesson_read_status": "completed",
        "lesson_read_count": "one", "lesson_count": "one",
        "lesson_in_answer": True, "eur_absence_in_answer": False,
        "proposal_present": False, "execute_allowed": False,
    }
    assert "token-123" not in repr(diagnostic)
    assert probe.LESSON not in repr(diagnostic)


def test_turn_diagnostic_distinguishes_missing_read_from_missing_answer():
    missing = {"status": "unavailable", "text": "", "lesson_rows": [],
               "personal_scope": None}
    diagnostic = probe._turn_diagnostic(missing, "BTC/EUR")
    assert diagnostic["personal_tool_seen"] is False
    assert diagnostic["lesson_read_status"] == "missing_or_other"
    assert diagnostic["lesson_read_count"] == "none"
    assert diagnostic["lesson_in_answer"] is False
    assert diagnostic["terminal_status"] == "unavailable"


def test_cleanup_failure_projects_only_fixed_stage_and_sqlstate_class():
    error = probe.CleanupFailure("finn_trade_reviews", "23503")
    assert error.stage == "finn_trade_reviews"
    assert error.sqlstate_class == "23"
    unsafe = probe.CleanupFailure("private_table", "secret")
    assert unsafe.stage == "unknown"
    assert unsafe.sqlstate_class == "other"


def test_cleanup_removes_exact_owner_side_rows_before_user(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture
    statements = []

    class Cursor:
        rowcount = 1
        def execute(self, query, params):
            statements.append((" ".join(query.split()), params))
        def fetchone(self):
            return (99,)

    class Connection:
        def cursor(self):
            return contextmanager(lambda: (yield Cursor()))()
        def commit(self):
            statements.append(("COMMIT", ()))
        def rollback(self):
            statements.append(("ROLLBACK", ()))
        def close(self):
            pass

    monkeypatch.setattr(fixture, "_connection", Connection)
    monkeypatch.setattr(probe, "_target", lambda *args, **kwargs:
                        {"safe_to_cleanup": True, "child": 99})
    probe._cleanup(NAMESPACE, SHA, 42)
    deletes = [query for query, params in statements if query.startswith("DELETE FROM")]
    assert deletes[:2] == ["DELETE FROM finn_coach_feed_items WHERE user_id=%s",
                           "DELETE FROM daily_scores WHERE user_id=%s"]
    assert deletes[-1] == "DELETE FROM users WHERE id=%s AND is_active=FALSE"
    assert all(params == (99,) for query, params in statements if query.startswith("DELETE FROM"))
    assert statements[-1][0] == "COMMIT"


@pytest.mark.parametrize("table", ["finn_coach_feed_items", "daily_scores"])
def test_cleanup_side_table_failure_is_classified_and_rolled_back(monkeypatch, table):
    from backend.scripts import probe_protected_score2_stale_paper as fixture
    calls = []

    class DbError(Exception):
        sqlstate = "23503"

    class Cursor:
        def execute(self, query, params):
            if query.startswith(f"DELETE FROM {table} "):
                raise DbError()
        def fetchone(self):
            return (99,)
        rowcount = 1

    class Connection:
        def cursor(self):
            return contextmanager(lambda: (yield Cursor()))()
        def commit(self):
            calls.append("commit")
        def rollback(self):
            calls.append("rollback")
        def close(self):
            pass

    monkeypatch.setattr(fixture, "_connection", Connection)
    monkeypatch.setattr(probe, "_target", lambda *args, **kwargs:
                        {"safe_to_cleanup": True, "child": 99})
    with pytest.raises(probe.CleanupFailure) as result:
        probe._cleanup(NAMESPACE, SHA, 42)
    assert result.value.stage == table
    assert result.value.sqlstate_class == "23"
    assert calls == ["rollback"]


def test_retained_lesson_audit_projects_only_allowlisted_reasons(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture

    class Cursor:
        def execute(self, query, params):
            assert params == (99, 99)
            assert "c.user_id=r.user_id" in query

        def fetchall(self):
            def state(reason):
                return {"responses_exchange": {"tool_trace": [{
                    "name": "get_personal_asset_outlook", "result": {"results": [{
                        "scope": "read_confirmed_lessons", "reason": reason,
                        "data": {"private": probe.LESSON},
                    }]},
                }]}}
            return [(state("tool_timeout"),), (state("private_db_error"),)]

    class Connection:
        @contextmanager
        def cursor(self):
            yield Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(fixture, "_connection", Connection)
    assert probe._audit_lesson_read_reasons(99) == ["tool_timeout", "missing_or_other"]


def test_side_table_audit_returns_only_fixed_owner_bound_categories(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture
    seen = []

    class Cursor:
        def execute(self, query, params):
            self.query = query
            self.params = params
            seen.append((query, params))

        def fetchone(self):
            if "to_regclass" in self.query:
                return (self.params[0],)
            return (1 if "system_logs" in self.query else 0,)

    class Connection:
        @contextmanager
        def cursor(self):
            yield Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(fixture, "_connection", Connection)
    assert probe._audit_child_side_tables(99) == ["system_logs"]
    assert all(params == (99,) for query, params in seen if "COUNT(*)" in query)
    assert len([query for query, _ in seen if "COUNT(*)" in query]) == len(probe.SIDE_TABLES)


def test_cleanup_profile_returns_failed_category_without_raw_exception(monkeypatch):
    monkeypatch.setattr(probe, "_authorized", lambda *args, **kwargs: 99)
    monkeypatch.setattr(probe, "_fixture_release_sha", lambda *args, **kwargs: SHA)
    def fail(*args):
        raise probe.CleanupFailure("user", "23503")
    monkeypatch.setattr(probe, "_cleanup", fail)
    assert probe.cleanup_fixture(NAMESPACE, SHA) == {
        "result": "FAIL", "fixture_state": "CLEANUP_UNVERIFIED",
        "cleanup_stage": "user", "sqlstate_class": "23",
    }


@pytest.mark.parametrize("stage", ["target", "commit"])
def test_cleanup_failure_never_claims_verified_quarantine(monkeypatch, stage):
    monkeypatch.setattr(probe, "_authorized", lambda *args, **kwargs: 99)
    monkeypatch.setattr(probe, "_fixture_release_sha", lambda *args, **kwargs: SHA)
    def fail(*args):
        raise probe.CleanupFailure(stage, None)
    monkeypatch.setattr(probe, "_cleanup", fail)
    result = probe.cleanup_fixture(NAMESPACE, SHA)
    assert result["result"] == "FAIL"
    assert result["fixture_state"] == "CLEANUP_UNVERIFIED"
    assert result["cleanup_stage"] == stage


def test_seed_failure_reports_only_fixed_stage_and_rolls_back(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture
    from backend.utils import auth_utils

    class Cursor:
        def __init__(self):
            self.query = ""
            self.market_reads = 0

        def execute(self, query, params):
            self.query = query
            if "INSERT INTO users" in query:
                raise RuntimeError("private database exception")

        def fetchone(self):
            if "SELECT role,is_active" in self.query:
                return ("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})
            return (0,)

        def fetchall(self):
            self.market_reads += 1
            return [(self.market_reads,)]

    class Connection:
        rolled_back = False
        closed = False

        @contextmanager
        def cursor(self):
            yield Cursor()

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    conn = Connection()
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(auth_utils, "hash_password", lambda _: "hashed")
    with pytest.raises(probe.SeedFailure) as error:
        probe._seed(NAMESPACE, SHA, 99)
    assert str(error.value) == "lesson_pair_seed_failed"
    assert error.value.stage == "child"
    assert conn.rolled_back and conn.closed


def test_seed_commit_uncertainty_stays_in_fixed_stage(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture
    from backend.utils import auth_utils

    class Cursor:
        def __init__(self):
            self.query = ""

        def execute(self, query, params):
            self.query = query

        def fetchone(self):
            if "SELECT role,is_active" in self.query:
                return ("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})
            return (0,) if "COUNT(*)" in self.query else (123,)

        def fetchall(self):
            return [(1,)]

    class Connection:
        rolled_back = False
        closed = False

        @contextmanager
        def cursor(self):
            yield Cursor()

        def commit(self):
            raise RuntimeError("unknown commit outcome")

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    conn = Connection()
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(auth_utils, "hash_password", lambda _: "hashed")
    with pytest.raises(probe.SeedFailure) as error:
        probe._seed(NAMESPACE, SHA, 99)
    assert str(error.value) == "lesson_pair_seed_failed"
    assert error.value.stage == "commit"
    assert conn.rolled_back and conn.closed


def test_audit_distinguishes_no_retained_fixture_without_cleanup(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture

    class Cursor:
        def __init__(self):
            self.query = ""

        def execute(self, query, params):
            self.query = query
            if "COUNT(*)" in query:
                assert params == (NAMESPACE, f"lesson-pair-{NAMESPACE}@tradamind.example")

        def fetchone(self):
            if "COUNT(*)" in self.query:
                return (0,)
            return ("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})

    class Connection:
        rolled_back = False
        closed = False

        @contextmanager
        def cursor(self):
            yield Cursor()

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    conn = Connection()
    monkeypatch.setattr(probe, "_authorized", lambda *args, **kwargs: 99)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(probe, "_target", lambda *args, **kwargs: pytest.fail("unexpected target lookup"))
    result = probe.audit_fixture(NAMESPACE, SHA)
    assert result == {"fixture_state": "NO_RETAINED_FIXTURE", "safe_to_cleanup": False,
                      "terminal_turns": None, "trade_rows_present": False, "run_count": 0}
    assert conn.rolled_back and conn.closed


def test_audit_does_not_label_unsafe_child_quarantined(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture

    class Cursor:
        def __init__(self):
            self.query = ""

        def execute(self, query, params):
            self.query = query

        def fetchone(self):
            if "COUNT(*)" in self.query:
                return (1,)
            return ("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})

    class Connection:
        @contextmanager
        def cursor(self):
            yield Cursor()

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(probe, "_authorized", lambda *args, **kwargs: 99)
    monkeypatch.setattr(fixture, "_connection", Connection)
    monkeypatch.setattr(probe, "_target", lambda *args, **kwargs: {
        "safe_to_cleanup": False, "terminal_turns": False,
        "trade_rows_present": False, "run_count": 0,
    })
    result = probe.audit_fixture(NAMESPACE, SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False


def test_recovery_passes_origin_sha_to_exact_target_and_cleanup(monkeypatch):
    from backend.scripts import probe_protected_score2_stale_paper as fixture

    namespace = "qa-47200820958-1-cd1932c9-bbbbbbbb"
    origin_sha = "cd1932c96527a4fc85ff853613c92443647d43dc"
    current_sha = "b" * 40
    monkeypatch.setattr(probe, "RECOVERY_FIXTURE_SHA_BY_RUN", {
        ("47200820958", "1"): (origin_sha, hashlib.sha256(namespace.encode()).hexdigest()),
    })
    seen = []

    class Cursor:
        def __init__(self):
            self.query = ""

        def execute(self, query, params):
            self.query = query

        def fetchone(self):
            if "COUNT(*)" in self.query:
                return (1,)
            return ("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})

    class Connection:
        @contextmanager
        def cursor(self):
            yield Cursor()

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(probe, "_authorized", lambda *args, **kwargs: 99)
    monkeypatch.setattr(fixture, "_connection", Connection)
    def target(ns, sha, bound):
        seen.append(("audit", ns, sha, bound))
        return {"safe_to_cleanup": False, "terminal_turns": False,
                "trade_rows_present": False, "run_count": 0}
    monkeypatch.setattr(probe, "_target", target)
    monkeypatch.setattr(probe, "_cleanup", lambda ns, sha, bound: seen.append(("cleanup", ns, sha, bound)))
    probe.audit_fixture(namespace, current_sha)
    probe.cleanup_fixture(namespace, current_sha)
    assert seen == [("audit", namespace, origin_sha, 99),
                    ("cleanup", namespace, origin_sha, 99)]
