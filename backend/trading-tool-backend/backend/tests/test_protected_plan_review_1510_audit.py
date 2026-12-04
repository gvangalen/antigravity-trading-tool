from __future__ import annotations

import pytest

from backend.scripts import probe_protected_plan_review_1510_audit as audit
from backend.scripts import probe_protected_plan_review_journey as plan
from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_score2_stale_paper as fixture
from backend.scripts.run_finn_production_qa import profile_error_category


CURRENT_SHA = "c" * 40
NAMESPACE = "qa-47351371580-1-89dbab49-bbbbbbbb"


def _flags(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_1510_AUDIT", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")


def test_exact_label_and_read_only_flags(monkeypatch):
    _flags(monkeypatch)
    assert audit._authorized(audit.RUN_LABEL, CURRENT_SHA) == 99
    for label in ("qa-plan-review-1510-20261205", "qa-plan-review-20261204"):
        with pytest.raises(RuntimeError, match="not_authorized"):
            audit._authorized(label, CURRENT_SHA)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    with pytest.raises(RuntimeError, match="not_authorized"):
        audit._authorized(audit.RUN_LABEL, CURRENT_SHA)
    assert profile_error_category(
        "plan_review_journey_1510_audit", RuntimeError("private error")) == (
            "plan_feed_1510_audit_failed")


class Cursor:
    def __init__(self, *, owner_ok=True, candidates=None, bad_card=False,
                 multiple_owner_runs=False, second_wrong_card=False,
                 terminal_code=None, answer_kind="free_text"):
        self.owner_ok = owner_ok
        self.candidates = [NAMESPACE] if candidates is None else candidates
        self.bad_card = bad_card
        self.multiple_owner_runs = multiple_owner_runs
        self.second_wrong_card = second_wrong_card
        self.terminal_code = terminal_code
        self.answer_kind = answer_kind
        self.statements = []
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        sql = " ".join(query.split())
        self.statements.append(sql)
        if sql == "SET TRANSACTION READ ONLY":
            self.rows = []
        elif sql.startswith("SELECT role,is_active,ai_preferences FROM users"):
            self.rows = [("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER
                         if self.owner_ok else "wrong"})]
        elif sql.startswith("SELECT COUNT(*) FROM exchange_keys"):
            self.rows = [(0,)]
        elif sql.startswith("SELECT ai_preferences->>'qa_namespace'"):
            self.rows = [(value,) for value in self.candidates]
        elif sql.startswith("SELECT s.id,s.name,s.market_id FROM setups"):
            self.rows = [(11, plan.NAMES["USDT"], 22)]
        elif sql.startswith("SELECT r.id,r.status,r.error_code"):
            self.rows = [(33, "completed", self.terminal_code,
                          {"content": "private answer"},
                          {"responses_exchange": {"answer_kind": self.answer_kind,
                                                  "tool_trace": [
                              {"name": "get_active_plan_and_strategy", "result": {
                                  "results": [{"scope": "read_active_setup",
                                               "status": "completed",
                                               "data": {"setup_id": 11,
                                                        "pair": "BTC/USDT",
                                                        "name": plan.NAMES["USDT"]}}]}}
                          ]}},
                          {"surface": "qa_coach_feed", "feed_item_id": "101"},
                          "trace-private")]
            if self.multiple_owner_runs:
                second = list(self.rows[0])
                second[0] = 34
                if self.second_wrong_card:
                    second[5] = {"surface": "qa_coach_feed", "feed_item_id": "missing"}
                self.rows.append(tuple(second))
        elif sql.startswith("SELECT id,event_key,event_type,subject_type"):
            self.rows = [] if params[1] != "101" else [("101", "wrong:11" if self.bad_card else "plan-review:11",
                          "plan_review", "setup", 11,
                          "BTC", "handled", {"setup_id": 11,
                                             "trading_pair": "BTC/USDT",
                                             "market_id": 22})]
        elif sql.startswith("SELECT COUNT(*) FROM finn_v2_proposals"):
            self.rows = [(0,)]
        elif sql.startswith("SELECT decision_json FROM finn_v2_policy_decisions"):
            self.rows = [({"blocking_codes": []},)]
        elif sql.startswith("SELECT action,passed,reason_codes_json FROM finn_v2_verifier_results"):
            self.rows = [("downgrade_to_unavailable", False,
                          [self.terminal_code] if self.terminal_code else [])]
        elif sql.startswith("SELECT unavailable_codes_json FROM finn_v2_orchestrator_results"):
            self.rows = [([],)]
        elif sql.startswith("SELECT result_json FROM finn_v2_reasoning_results"):
            self.rows = [({"uncertainty_codes": []},)]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, **kwargs):
        self.cur = Cursor(**kwargs)
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.cur

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_wrong_owner_never_queries_candidate_namespace(monkeypatch):
    _flags(monkeypatch)
    conn = Conn(owner_ok=False)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    with pytest.raises(RuntimeError, match="not_authorized"):
        audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert not any("qa_namespace" in sql for sql in conn.cur.statements)
    assert conn.rolled_back and conn.closed


def test_missing_or_multiple_candidate_never_reads_child(monkeypatch):
    _flags(monkeypatch)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs:
                        pytest.fail("must not inspect unbound child"))
    for candidates in ([], [NAMESPACE, NAMESPACE[:-8] + "cccccccc"],
                       [NAMESPACE + "-extra"]):
        conn = Conn(candidates=candidates)
        monkeypatch.setattr(fixture, "_connection", lambda: conn)
        result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
        assert result["safe_to_cleanup"] is False
        assert "namespace_sha256" not in result
        assert conn.rolled_back and conn.closed


def test_trace_projects_only_bounded_identity_checks():
    trace = [{"name": "get_active_plan_and_strategy", "result": {"results": [
        {"scope": "read_active_setup", "status": "completed",
         "data": {"setup_id": 11, "pair": "BTC/USDT",
                  "name": plan.NAMES["USDT"], "secret": "private"}}]}},
        {"name": "get_active_plan_and_strategy", "result": {"results": [
            {"scope": "read_active_setup", "status": "failed",
             "data": {"setup_id": 12, "pair": "BTC/EUR", "name": "Other"}}]}}]
    result = audit._plan_call_checks(trace, 11, plan.NAMES["USDT"])
    assert result["call_count"] == 2 and result["all_exact"] is False
    assert result["calls"][0] == {"read_count": 1, "status": "completed",
                                   "setup_id_match": True, "pair_match": True,
                                   "name_match": True}
    assert result["calls"][1] == {"read_count": 1, "status": "failed",
                                   "setup_id_match": False, "pair_match": False,
                                   "name_match": False}
    assert "private" not in str(result) and "Other" not in str(result)
    assert audit._plan_call_checks([], 11, plan.NAMES["USDT"])["all_exact"] is False


def test_audit_projects_no_raw_answer_or_ids_and_never_enables_cleanup(monkeypatch):
    _flags(monkeypatch)
    conn = Conn()
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": True, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 1,
        "turns": [{"status": "completed", "error_code": "none",
                   "selected_card_bound": True,
                   "answer_checks": {"current_status_first": False,
                                     "setup": False, "pair": True,
                                     "practical_check": True}}],
        "feed_diagnostics": [{"selected_by_run": True,
                              "event_type": "plan_review",
                              "subject_relation": "usdt",
                              "event_key_matches_subject_plan": True,
                              "evidence_pair": "btc_usdt",
                              "evidence_setup_matches_subject": True}],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert result["fixture_state"] == "QUARANTINED_INACTIVE"
    assert result["safe_to_cleanup"] is False
    assert all(result["selected_plan_card_checks"].values())
    assert result["direct_runs"][0]["plan_calls"]["all_exact"] is True
    assert result["direct_runs"][0]["trace_withheld"] is False
    assert result["direct_runs"][0]["answer_checks"]["current_status_first"] is False
    assert result["direct_runs"][0]["answer_checks"]["setup"] is False
    assert result["proposal_rows_present"] is False
    assert "private answer" not in str(result)
    assert "44" not in str(result) and "55" not in str(result)
    assert conn.rolled_back and conn.closed
    assert all(not sql.startswith(("INSERT", "UPDATE", "DELETE"))
               for sql in conn.cur.statements)


def test_legacy_card_map_mismatch_does_not_hide_exact_direct_trace(monkeypatch):
    _flags(monkeypatch)
    conn = Conn()
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": True, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 1,
        "turns": [{"status": "completed", "error_code": "none",
                   "selected_card_bound": True}],
        "feed_diagnostics": [{"selected_by_run": True,
                              "event_type": "plan_review", "subject_relation": "usdt",
                              "event_key_matches_subject_plan": False,
                              "evidence_pair": "btc_usdt",
                              "evidence_setup_matches_subject": True}],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert result["selected_plan_card_bound"] is False
    assert result["selected_plan_card_checks"]["event_key_exact"] is False
    assert result["selected_plan_card_checks"]["owner_run_scope"] is True
    assert result["direct_runs"][0]["direct_selected_plan_bound"] is True
    assert result["direct_runs"][0]["plan_calls"]["all_exact"] is True
    assert result["direct_runs"][0]["trace_withheld"] is False
    assert result["direct_runs"][0]["terminal"]["status"] == "completed"
    assert result["proposal_rows_present"] is False
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"


def test_wrong_direct_card_event_key_withholds_trace(monkeypatch):
    _flags(monkeypatch)
    conn = Conn(bad_card=True)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": False, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 1,
        "turns": [{"selected_card_bound": False}],
        "feed_diagnostics": [{"selected_by_run": True,
                              "event_type": "plan_review", "subject_relation": "usdt",
                              "event_key_matches_subject_plan": False,
                              "evidence_pair": "btc_usdt",
                              "evidence_setup_matches_subject": True}],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert result["direct_runs"][0]["direct_selected_plan_checks"]["event_key_exact"] is False
    assert result["direct_runs"][0]["direct_selected_plan_bound"] is False
    assert result["direct_runs"][0]["plan_calls"] is None
    assert result["direct_runs"][0]["answer_checks"] is None


def test_multiple_owner_runs_are_independently_bounded(monkeypatch):
    _flags(monkeypatch)
    conn = Conn(multiple_owner_runs=True)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": True, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 2,
        "turns": [{"selected_card_bound": True}, {"selected_card_bound": False}],
        "feed_diagnostics": [{"selected_by_run": True,
                              "event_type": "private-one"},
                             {"selected_by_run": True,
                              "event_type": "private-two"}],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert result["selected_plan_card_checks"]["one_selected_card"] is False
    assert result["selected_plan_card_bound"] is False
    assert result["run_count"] == 2
    assert len(result["direct_runs"]) == 2
    assert all(row["direct_selected_plan_bound"] for row in result["direct_runs"])
    assert all(row["plan_calls"]["all_exact"] for row in result["direct_runs"])
    assert "private-one" not in str(result) and "private-two" not in str(result)


def test_second_run_with_wrong_selected_card_does_not_borrow_first_trace(monkeypatch):
    _flags(monkeypatch)
    conn = Conn(multiple_owner_runs=True, second_wrong_card=True)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": False, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 2,
        "turns": [], "feed_diagnostics": [],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    assert result["direct_runs"][0]["direct_selected_plan_bound"] is True
    assert result["direct_runs"][0]["plan_calls"]["all_exact"] is True
    assert result["direct_runs"][1]["direct_selected_plan_bound"] is False
    assert result["direct_runs"][1]["plan_calls"] is None
    assert result["direct_runs"][1]["answer_checks"] is None
    assert result["direct_runs"][1]["terminal_cause"] is None
    assert result["direct_runs"][1]["terminal_detail"] is None
    assert result["direct_runs"][1]["read_scopes"] is None
    assert sum(sql.startswith("SELECT action,passed,reason_codes_json")
               for sql in conn.cur.statements) == 1
    assert result["safe_to_cleanup"] is False


def test_direct_run_projects_fixed_cause_kind_and_read_categories(monkeypatch):
    _flags(monkeypatch)
    conn = Conn(terminal_code="private_verifier_reason", answer_kind="free_text")
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "child": 44, "marker_bound": True, "setup_shape_ok": True,
        "bot": 55, "owner_scope_ok": False, "financial_rows_present": False,
        "inactive_portfolio_empty": True, "run_count": 1,
        "turns": [], "feed_diagnostics": [],
    })
    result = audit.audit_fixture(audit.RUN_LABEL, CURRENT_SHA)
    run = result["direct_runs"][0]
    assert run["answer_kind"] == "free_text"
    assert run["terminal_cause"] == {
        "reason_class": "verifier", "verifier_action": "downgrade_to_unavailable",
        "verifier_rows": 1, "verifier_rows_truncated": False,
    }
    assert run["read_scopes"] == {
        "categories": [{"scope": "read_active_setup", "status": "completed", "count": 1}],
        "result_count": 1, "truncated": False,
    }
    assert "private_verifier_reason" not in str(result)


def test_read_scope_projection_is_bounded_and_unknowns_are_redacted():
    trace = [{"result": {"results": [
        {"scope": "private_scope", "status": "private_status"}
        for _ in range(40)
    ]}}]
    summary = audit._read_scope_summary(trace)
    assert summary == {"categories": [{"scope": "other", "status": "other", "count": 4}],
                       "result_count": 32, "truncated": True}
    assert "private" not in str(summary)
    assert audit._read_scope_summary([{"result": {"results": [
        {"scope": {"private": True}, "status": ["private"]}
    ]}}])["categories"] == [{"scope": "other", "status": "other", "count": 1}]


def test_terminal_code_projection_proves_only_responses_read_path():
    code = "turn_contract_mismatch"
    response = {
        "mode": "UNAVAILABLE", "response_source": "v2_runtime",
        "verifier_status": "failed", "uncertainty": [code],
        "reasoning_provenance": {"reasoning_source": "responses_tool_loop",
                                 "provider_response_id": "private"},
        "content": "private answer",
    }
    assert audit._terminal_code_detail(response, code) == {
        "run_error_code": code, "uncertainty_code": code,
        "uncertainty_matches_run_code": True,
        "complete_responses_read_proven": True,
        "terminalize_unavailable_proven": False,
    }
    placeholder = {"mode": "UNAVAILABLE", "response_source": "v2_runtime",
                   "verifier_status": "not_run", "uncertainty": ["unavailable"],
                   "reasoning_provenance": {}}
    assert audit._terminal_code_detail(placeholder, "private_failure") == {
        "run_error_code": "other", "uncertainty_code": "other",
        "uncertainty_matches_run_code": False,
        "complete_responses_read_proven": False,
        "terminalize_unavailable_proven": False,
    }
    assert "private" not in str(audit._terminal_code_detail(response, "private_failure"))


def test_terminal_code_projection_malformed_provenance_fails_closed():
    response = {"mode": "UNAVAILABLE", "response_source": "v2_runtime",
                "verifier_status": ["failed"], "uncertainty": ["source_unavailable"],
                "reasoning_provenance": {"reasoning_source": ["responses_tool_loop"]}}
    result = audit._terminal_code_detail(response, "source_unavailable")
    assert result["complete_responses_read_proven"] is False
    assert result["run_error_code"] == "source_unavailable"
