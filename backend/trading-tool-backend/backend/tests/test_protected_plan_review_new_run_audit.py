from __future__ import annotations

import hashlib

import pytest

from backend.scripts import probe_protected_plan_review_new_run_audit as audit
from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_score2_stale_paper as fixture
from backend.scripts.run_finn_production_qa import profile_error_category


LABEL = "qa-plan-review-20261204-aaaaaaaa"
NAMESPACE = "qa-47335711206-1-528ccf49-bbbbbbbb"
CURRENT_SHA = "c" * 40


class _Cursor:
    def __init__(self, candidates, *, bad_owner=False):
        self.candidates = candidates
        self.bad_owner = bad_owner
        self.statements = []
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        sql = " ".join(query.split())
        self.statements.append((sql, params))
        if sql.startswith("SELECT ai_preferences->>'qa_namespace'"):
            self.rows = [(value,) for value in self.candidates]
        elif sql.startswith("SELECT role,is_active,ai_preferences FROM users"):
            self.rows = [("user", True,
                          {"qa_fixture": "wrong" if self.bad_owner
                           else fixture.QA_OWNER_MARKER})]
        elif sql == "SET TRANSACTION READ ONLY":
            self.rows = []
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    def __init__(self, candidates, *, bad_owner=False):
        self.cursor_value = _Cursor(candidates, bad_owner=bad_owner)
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.cursor_value

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def _authorize(monkeypatch):
    monkeypatch.setattr(audit, "RUN_LABEL_DIGEST",
                        hashlib.sha256(LABEL.encode()).hexdigest())
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")


def test_new_run_audit_is_bound_to_source_label_and_read_only_flags(monkeypatch):
    _authorize(monkeypatch)
    assert audit._authorized(LABEL, CURRENT_SHA) == 99
    for label in (LABEL[:-8] + "cccccccc", "qa-plan-review-20261205-aaaaaaaa"):
        with pytest.raises(RuntimeError, match="plan_feed_new_audit_not_authorized"):
            audit._authorized(label, CURRENT_SHA)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    with pytest.raises(RuntimeError, match="plan_feed_new_audit_not_authorized"):
        audit._authorized(LABEL, CURRENT_SHA)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="plan_feed_new_audit_not_authorized"):
        audit._authorized(LABEL, CURRENT_SHA)


def test_wrong_owner_stops_before_namespace_lookup(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE], bad_owner=True)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    with pytest.raises(RuntimeError, match="plan_feed_new_audit_not_authorized"):
        audit.audit_fixture(LABEL, CURRENT_SHA)
    assert not any("qa_namespace" in sql for sql, _ in conn.cursor_value.statements)
    assert conn.rolled_back and conn.closed


def test_new_run_audit_error_category_is_allowlisted():
    assert profile_error_category(
        "plan_review_journey_new_run_audit",
        RuntimeError("plan_feed_new_audit_not_authorized"),
    ) == "plan_feed_new_audit_not_authorized"
    assert profile_error_category(
        "plan_review_journey_new_run_audit", RuntimeError("private selector"),
    ) == "plan_feed_new_audit_failed"


def test_new_run_audit_projects_only_fixed_categories(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    def target(_conn, namespace, owner, *, lock, origin_sha):
        assert (_conn, namespace, owner, lock, origin_sha) == (
            conn, NAMESPACE, 99, False, audit.ORIGIN_SHA)
        return {
            "marker_bound": True, "bot": 4, "setup_shape_ok": True,
            "owner_scope_ok": True, "financial_rows_present": False,
            "inactive_portfolio_empty": True, "run_count": 1,
            "terminal_turns": True,
            "turns": [{"status": "completed", "error_code": "none",
                       "selected_card_bound": True, "pair": "USDT",
                       "answer_checks": {"current_status_first": False}}],
            "feed_row_count": 4, "feed_diagnostics": [
                {"selected_by_run": True, "event_type": "plan_review",
                 "subject_relation": "usdt", "evidence_pair": "btc_usdt",
                 "evidence_setup_matches_subject": True}],
            "tool_call_count": 27, "tool_diagnostics": [{"name": "read_active_setup"}],
            "unexpected_tool_call_present": False,
            "child": 123, "secret": "private",
        }
    monkeypatch.setattr(recovery, "_target", target)

    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "QUARANTINED_INACTIVE"
    assert result["safe_to_cleanup"] is False
    assert result["selected_plan_card_bound"] is True
    assert result["namespace_sha256"] == hashlib.sha256(NAMESPACE.encode()).hexdigest()
    assert result["turns"][0]["answer_checks"]["current_status_first"] is False
    assert result["failed_answer_checks"] == [["current_status_first"]]
    assert "private" not in str(result) and NAMESPACE not in str(result)
    assert "123" not in str(result)
    assert conn.rolled_back and conn.closed
    assert conn.cursor_value.statements[0][0] == "SET TRANSACTION READ ONLY"
    assert all(not sql.startswith(("INSERT", "UPDATE", "DELETE"))
               for sql, _ in conn.cursor_value.statements)


def test_unexpected_tool_cannot_be_reported_as_quarantined_safe(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "marker_bound": True, "bot": 4, "setup_shape_ok": True,
        "owner_scope_ok": True, "unexpected_tool_call_present": True,
        "financial_rows_present": False, "inactive_portfolio_empty": True,
        "run_count": 1, "terminal_turns": True,
    })
    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False


def test_wrong_selected_card_remains_unverified(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "marker_bound": True, "bot": 4, "setup_shape_ok": True,
        "owner_scope_ok": True, "unexpected_tool_call_present": False,
        "financial_rows_present": False, "inactive_portfolio_empty": True,
        "run_count": 1, "terminal_turns": True,
        "turns": [{"selected_card_bound": True, "pair": "USDT"}],
        "feed_diagnostics": [{"selected_by_run": True,
                              "event_type": "strategy_next_step",
                              "subject_relation": "usdt"}],
    })
    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["selected_plan_card_bound"] is False
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False


def test_unbound_marker_does_not_export_namespace_digest(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "marker_bound": False, "bot": None, "financial_rows_present": None,
        "run_count": 0, "turns": [],
    })
    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["namespace_sha256"] is None
    assert result["safe_to_cleanup"] is False


@pytest.mark.parametrize("candidates,state", [
    ([], "NO_MATCHING_NAMESPACE"),
    ([NAMESPACE, NAMESPACE[:-8] + "cccccccc"], "RETAINED_UNVERIFIED"),
    ([NAMESPACE + "-extra"], "RETAINED_UNVERIFIED"),
])
def test_new_run_audit_rejects_missing_or_ambiguous_child(monkeypatch, candidates, state):
    _authorize(monkeypatch)
    conn = _Connection(candidates)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs:
                        pytest.fail("must not inspect an unbound candidate"))
    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == state
    assert result["safe_to_cleanup"] is False
    assert "namespace_sha256" not in result
    assert conn.rolled_back and conn.closed
