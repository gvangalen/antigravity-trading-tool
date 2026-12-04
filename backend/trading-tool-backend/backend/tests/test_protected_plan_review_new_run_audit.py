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
    monkeypatch.setattr(audit, "NAMESPACE_DIGEST",
                        hashlib.sha256(NAMESPACE.encode()).hexdigest())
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
    assert profile_error_category(
        "plan_review_journey_new_run_cleanup", RuntimeError("private selector"),
    ) == "plan_feed_new_cleanup_failed"


def test_new_run_audit_projects_only_fixed_categories(monkeypatch):
    _authorize(monkeypatch)
    conn = _Connection([NAMESPACE])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    def target(_conn, namespace, owner, *, lock, origin_sha,
               eth_feed_status, read_results, read_selectors):
        assert (_conn, namespace, owner, lock, origin_sha) == (
            conn, NAMESPACE, 99, False, audit.ORIGIN_SHA)
        assert eth_feed_status == ("resolved", "unread")
        assert read_results == audit.NEW_READ_RESULTS
        assert read_selectors == audit.NEW_READ_SELECTORS
        return {
            "marker_bound": True, "bot": 4, "setup_shape_ok": True,
            "owner_scope_ok": True, "financial_rows_present": False,
            "inactive_portfolio_empty": True, "run_count": 1,
            "terminal_turns": True, "safe_to_cleanup": True,
            "fixture_state": "QUARANTINED_INACTIVE",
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
    monkeypatch.setattr(audit, "_typed_source_diagnostic", lambda *_args: {
        "active_setup_result_bound": True,
        "active_setup_quote_selector_count": 1,
        "typed_trace_bound": True,
        "score_failure_categories": ["tool_internal_error", "tool_internal_error"],
        "score_failure_count": 2,
        "first_line": {"first_nonempty_line_status_accepted": False},
    })

    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "QUARANTINED_INACTIVE"
    assert result["safe_to_cleanup"] is True
    assert result["selected_plan_card_bound"] is True
    assert result["namespace_sha256"] == hashlib.sha256(NAMESPACE.encode()).hexdigest()
    assert result["turns"][0]["answer_checks"]["current_status_first"] is False
    assert result["failed_answer_checks"] == [["current_status_first"]]
    assert result["typed_source_diagnostic"]["active_setup_result_bound"] is True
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
    monkeypatch.setattr(audit, "_typed_source_diagnostic", lambda *_args: {})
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
    monkeypatch.setattr(audit, "_typed_source_diagnostic", lambda *_args: {})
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


def test_typed_source_diagnostic_checks_result_identity_and_score_categories(monkeypatch):
    original_name = audit.plan.NAMES["USDT"]
    class Cursor:
        bad_artifact = False
        missing_artifact = False
        extra_artifacts = False
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, _params):
            if "FROM setups s" in query:
                self.rows = [(11, original_name, "BTC", 22, "USDT")]
            elif "FROM finn_v2_tool_calls" in query and "FROM finn_v2_tool_calls c" not in query:
                self.rows = [
                    (33, "read_active_setup", "completed", True,
                     {"setup_id": 11}, {"title": "active_setup", "setup_id": 11,
                                       "symbol": "BTC"}, []),
                    (33, "read_active_setup", "completed", True,
                     {"setup_id": 11}, {"title": "active_setup", "setup_id": 11,
                                       "symbol": "BTC"}, []),
                    (33, "read_active_setup", "completed", True,
                     {"setup_id": 11, "quote_currency": "USDT"},
                     {"title": "active_setup", "setup_id": 11,
                      "symbol": "BTC"}, []),
                    (33, "read_asset_scores", "failed", False, {}, {},
                     ["tool_internal_error"]),
                    (33, "read_asset_scores", "failed", False, {}, {},
                     ["private-db-message"]),
                ]
            elif "FROM finn_v2_runs" in query:
                self.rows = [(33, {"content": "Plan BTC/USDT nog niet te beoordelen.\n"
                                         + original_name})]
            elif "FROM finn_v2_runtime_contracts" in query:
                self.rows = [(33, {"responses_exchange": {"tool_trace": [{
                    "name": "get_active_plan_and_strategy", "result": {"results": [{
                        "scope": "read_active_setup", "status": "completed",
                        "data": {"setup_id": 11, "name": original_name,
                                 "symbol": "BTC", "market_id": 22,
                                 "quote_currency": "USDT", "pair": "BTC/USDT"},
                    }]},
                }]}})]
            elif "FROM finn_v2_tool_calls c" in query:
                self.rows = [
                    (call_id, 33, "completed", True, {"setup_id": 11}, 33, True,
                     "read_active_setup", {
                         "setup_id": 11, "name": original_name, "symbol": "BTC",
                         "market_id": 22, "quote_currency": "USDT", "pair": "BTC/USDT",
                     })
                    for call_id in (101, 102, 103)
                ]
                if self.bad_artifact:
                    self.rows[1][-1]["pair"] = "BTC/EUR"
                if self.missing_artifact:
                    self.rows[1] = (*self.rows[1][:-1], None)
                if self.extra_artifacts:
                    self.rows.extend((*self.rows[0][:1], *self.rows[0][1:])
                                     for _ in range(5))
            else:
                raise AssertionError(query)

        def fetchall(self):
            return self.rows

    class Conn:
        def __init__(self):
            self.value = Cursor()

        def cursor(self):
            return self.value

    conn = Conn()
    result = audit._typed_source_diagnostic(conn, 44)
    assert result["active_setup_result_bound"] is True
    assert result["active_setup_evidence_bound"] is True
    assert result["active_setup_artifact_categories"] == ["exact"] * 3
    assert result["active_setup_quote_selector_count"] == 1
    assert result["typed_trace_bound"] is True
    assert result["score_failure_categories"] == ["other", "tool_internal_error"]
    assert result["score_failure_count"] == 2
    assert result["answer_has_exact_setup_name"] is True
    assert "private-db-message" not in str(result)

    conn.value.bad_artifact = True
    diagnostic = audit._typed_source_diagnostic(conn, 44)
    assert diagnostic["active_setup_result_bound"] is False
    assert diagnostic["active_setup_artifact_categories"] == [
        "exact", "exact", "payload_identity_mismatch"]
    conn.value.bad_artifact = False
    conn.value.missing_artifact = True
    diagnostic = audit._typed_source_diagnostic(conn, 44)
    assert diagnostic["active_setup_result_bound"] is False
    assert diagnostic["active_setup_artifact_categories"] == [
        "exact", "exact", "payload_missing"]
    conn.value.missing_artifact = False
    conn.value.extra_artifacts = True
    diagnostic = audit._typed_source_diagnostic(conn, 44)
    assert diagnostic["active_setup_result_bound"] is False
    assert diagnostic["active_setup_artifact_count"] == 5
    assert diagnostic["active_setup_artifacts_truncated"] is True
    assert len(diagnostic["active_setup_artifact_categories"]) == 4
    conn.value.extra_artifacts = False

    monkeypatch.setattr(audit.plan, "NAMES", {**audit.plan.NAMES, "USDT": "Another setup"})
    assert audit._typed_source_diagnostic(conn, 44)["typed_trace_bound"] is False


def test_new_run_feed_shape_requires_exact_historical_eth_revision():
    btc = {"USDT": (11, "u", "BTC", 21), "EUR": (12, "e", "BTC", 22)}
    feeds = [
        (101, "plan-review:11", "plan_review", "setup", 11, "BTC", "handled",
         {"setup_id": 11, "trading_pair": "BTC/USDT", "market_id": 21,
          "status": "measured_move", "plan_status": "insufficient_data",
          "source_status": "missing_scores"}),
        (102, "strategy-next-step:11", "strategy_next_step", "setup", 11,
         "BTC", "unread", {"setup_id": 11, "trading_pair": "BTC/USDT",
                            "market_id": 21, "setup_name": audit.plan.NAMES["USDT"]}),
        (103, "strategy-next-step:12", "strategy_next_step", "setup", 12,
         "BTC", "unread", {"setup_id": 12, "trading_pair": "BTC/EUR",
                            "market_id": 22, "setup_name": audit.plan.NAMES["EUR"]}),
        (104, "plan-match:13", "plan_match", "setup", 13, "ETH", "resolved",
         {"setup_id": 13, "status": "matches", "match_status": "matches"}),
        (105, "plan-match:13", "plan_match", "setup", 13, "ETH", "unread",
         {"setup_id": 13, "status": "matches", "match_status": "matches"}),
    ]
    assert recovery._exact_feed_shape(
        feeds, btc, 13, "101", eth_status=("resolved", "unread"))
    assert not recovery._exact_feed_shape(feeds, btc, 13, "101", eth_status="unread")
    for changed in (
        [*feeds[:-1], (*feeds[-1][:6], "resolved", feeds[-1][-1])],
        [*feeds[:-1], (*feeds[-1][:1], "plan-match:12", *feeds[-1][2:])],
        [*feeds[:-1], (*feeds[-1][:-1], {"setup_id": 13, "status": "other",
                                              "match_status": "matches"})],
        [*feeds[:-1], (*feeds[-1][:6], "handled", feeds[-1][-1])],
    ):
        assert not recovery._exact_feed_shape(
            changed, btc, 13, "101", eth_status=("resolved", "unread"))


def test_missing_artifact_is_not_treated_as_a_typed_setup_read():
    row = (101, 33, "completed", True, {"setup_id": 11}, None, None,
           None, None)
    assert audit._setup_artifact_category(
        row, run_id=33, setup_id=11, setup_name=audit.plan.NAMES["USDT"],
        market_id=22) == "artifact_missing"


def test_new_run_audit_keeps_cleanup_closed_without_all_setup_artifacts(monkeypatch):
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
                              "event_type": "plan_review", "subject_relation": "usdt",
                              "evidence_pair": "btc_usdt",
                              "evidence_setup_matches_subject": True}],
        "safe_to_cleanup": True, "fixture_state": "QUARANTINED_INACTIVE",
        "child": 44,
    })
    monkeypatch.setattr(audit, "_typed_source_diagnostic", lambda *_args: {
        "active_setup_result_bound": False, "typed_trace_bound": True,
        "active_setup_artifact_categories": ["exact", "artifact_missing", "exact"],
        "score_failure_count": 2,
    })
    result = audit.audit_fixture(LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "QUARANTINED_INACTIVE"
    assert result["safe_to_cleanup"] is False


def test_new_cleanup_requires_exact_authorization_and_never_uses_audit_flags(monkeypatch):
    _authorize(monkeypatch)
    with pytest.raises(RuntimeError, match="plan_feed_new_cleanup_not_authorized"):
        audit._authorized_cleanup(LABEL, CURRENT_SHA)
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    assert audit._authorized_cleanup(LABEL, CURRENT_SHA) == 99
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="plan_feed_new_cleanup_not_authorized"):
        audit._authorized_cleanup(LABEL, CURRENT_SHA)


def test_new_cleanup_rejects_wrong_nonce_before_target_or_delete(monkeypatch):
    _authorize(monkeypatch)
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    conn = _Connection([NAMESPACE[:-8] + "cccccccc"])
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs:
                        pytest.fail("must not inspect wrong namespace"))
    result = audit.cleanup_fixture(LABEL, CURRENT_SHA)
    assert result["result"] == "FAIL"
    assert result["safe_to_cleanup"] is False
    assert not any(sql.startswith("DELETE") for sql, _ in conn.cursor_value.statements)
    assert conn.rolled_back and conn.closed


@pytest.mark.parametrize("target_safe,typed_bound,expected_result", [
    (False, True, "FAIL"),
    (True, False, "FAIL"),
    (True, True, "PASS"),
])
def test_new_cleanup_requires_quiescent_exact_target_and_typed_source(
        monkeypatch, target_safe, typed_bound, expected_result):
    _authorize(monkeypatch)
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")

    class Cursor(_Cursor):
        def __init__(self):
            super().__init__([NAMESPACE])
            self.rowcount = 1

        def execute(self, query, params=()):
            sql = " ".join(query.split())
            if sql.startswith("SELECT to_regclass"):
                self.statements.append((sql, params))
                self.rows = [(None,)]
            elif sql.startswith("DELETE FROM users"):
                self.statements.append((sql, params))
                self.rows = []
            elif sql.startswith("SELECT COUNT(*) FROM users"):
                self.statements.append((sql, params))
                self.rows = [(0,)]
            else:
                super().execute(query, params)

    class Conn(_Connection):
        def __init__(self):
            self.cursor_value = Cursor()
            self.committed = False
            self.rolled_back = False
            self.closed = False

        def commit(self):
            self.committed = True

    conn = Conn()
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "fixture_state": "QUARANTINED_INACTIVE", "safe_to_cleanup": target_safe,
        "child": 44,
    })
    monkeypatch.setattr(audit, "_typed_source_diagnostic", lambda *_args: {
        "active_setup_result_bound": typed_bound,
        "typed_trace_bound": typed_bound,
        "score_failure_count": 2,
    })
    result = audit.cleanup_fixture(LABEL, CURRENT_SHA)
    assert result["result"] == expected_result
    assert conn.committed is (expected_result == "PASS")
    assert any(sql.startswith("DELETE FROM users") for sql, _ in conn.cursor_value.statements) is (
        expected_result == "PASS")
    assert conn.closed
