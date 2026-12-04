from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_plan_review_journey as plan
from backend.scripts import probe_protected_score2_stale_paper as fixture


ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = ROOT / ".github/workflows/finn-production-qa.yml"
DISPATCH = ROOT / "ops/qa/run_finn_production_qa.sh"
CURRENT_SHA = "b" * 40
TEST_NAMESPACE = "qa-47314064884-1-4324930f-aaaaaaaa"


def _authorize(monkeypatch, *, cleanup=False):
    monkeypatch.setattr(recovery, "NAMESPACE_DIGEST",
                        hashlib.sha256(TEST_NAMESPACE.encode()).hexdigest())
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1" if cleanup else "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")


def test_recovery_authorization_is_exact_and_execution_free(monkeypatch):
    _authorize(monkeypatch)
    assert recovery._authorized(TEST_NAMESPACE, CURRENT_SHA, cleanup=False) == 99
    with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
        recovery._authorized(TEST_NAMESPACE.replace("aaaaaaaa", "bbbbbbbb"),
                             CURRENT_SHA, cleanup=False)
    with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
        recovery._authorized(TEST_NAMESPACE.replace("47314064884", "47314064885"),
                             CURRENT_SHA, cleanup=False)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
        recovery._authorized(TEST_NAMESPACE, CURRENT_SHA, cleanup=False)
    _authorize(monkeypatch, cleanup=True)
    assert recovery._authorized(TEST_NAMESPACE, CURRENT_SHA, cleanup=True) == 99
    with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
        recovery._authorized(TEST_NAMESPACE, CURRENT_SHA, cleanup=False)


class _Cursor:
    def __init__(self, *, bad_card=False, bad_marker=False, extra_card=False,
                 unexpected_tool=False, wrong_pair=False, missing_selector=False,
                 wrong_setup=False, failed_tool=False, null_success=False,
                 orphan_tool=False, extra_malformed_plan=False,
                 ancillary_wrong_pair=False, unexpected_read_tool=False,
                 extra_unrelated_feed=False, extra_duplicate_feed=False,
                 extra_read_calls=0):
        self.bad_card = bad_card
        self.bad_marker = bad_marker
        self.extra_card = extra_card
        self.unexpected_tool = unexpected_tool
        self.wrong_pair = wrong_pair
        self.missing_selector = missing_selector
        self.wrong_setup = wrong_setup
        self.failed_tool = failed_tool
        self.null_success = null_success
        self.orphan_tool = orphan_tool
        self.extra_malformed_plan = extra_malformed_plan
        self.ancillary_wrong_pair = ancillary_wrong_pair
        self.unexpected_read_tool = unexpected_read_tool
        self.extra_unrelated_feed = extra_unrelated_feed
        self.extra_duplicate_feed = extra_duplicate_feed
        self.extra_read_calls = extra_read_calls
        self.rows = []
        self.rowcount = 0
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        sql = " ".join(query.split())
        self.statements.append((sql, params))
        self.rowcount = 0
        prefs = {"qa_fixture": fixture.FIXTURE_MARKER,
                 "qa_namespace": TEST_NAMESPACE,
                 "qa_plan_feed_child": plan.MARKER,
                 "qa_bound_owner": 99,
                 "qa_release_sha": recovery.ORIGIN_SHA}
        if sql == "SET TRANSACTION READ ONLY":
            self.rows = []
        elif sql.startswith("SELECT role,is_active,ai_preferences FROM users"):
            self.rows = [("user", True, {"qa_fixture": fixture.QA_OWNER_MARKER})]
        elif sql.startswith("SELECT id,email,role,is_active,ai_preferences FROM users"):
            if self.bad_marker:
                prefs["qa_plan_feed_child"] = "other"
            self.rows = [(123, f"score2-stale-{TEST_NAMESPACE}@tradamind.example",
                          "user", False, prefs)]
        elif sql.startswith("SELECT s.id,s.name,s.symbol"):
            self.rows = [(1, TEST_NAMESPACE, "ETH", None, None, None, None),
                         (2, plan.NAMES["USDT"], "BTC", 12, "USDT", "BINANCE", True),
                         (3, plan.NAMES["EUR"], "BTC", 13, "EUR", "BINANCE", True)]
        elif sql.startswith("SELECT id,setup_id,symbol,market_id FROM strategies"):
            self.rows = [(4, 1, "ETH", None)]
        elif sql.startswith("SELECT id,strategy_id,symbol,is_active"):
            self.rows = [(5, 4, "ETH", False, False, "manual")]
        elif sql.startswith("SELECT id,event_key,event_type,subject_type"):
            self.rows = [
                ("card-u", "plan-review:2", "plan_review", "setup", "2", "BTC",
                 "unread", {"setup_id": 2, "market_id": 12,
                            "trading_pair": "BTC/EUR" if self.bad_card else "BTC/USDT"}),
            ]
            if self.extra_card:
                self.rows.append(("card-e", "plan-review:3", "plan_review", "setup",
                                  "3", "BTC", "unread", {"setup_id": 3,
                                  "market_id": 13, "trading_pair": "BTC/EUR"}))
            if self.extra_unrelated_feed:
                self.rows.append(("card-x", "analysis-ready:private", "analysis_ready",
                                  "asset", "private", "BTC", "archived", {}))
            if self.extra_duplicate_feed:
                self.rows.append(("card-u-2", "plan-review:2", "plan_review", "setup",
                                  "2", "BTC", "read", {"setup_id": 2,
                                  "market_id": 12, "trading_pair": "BTC/USDT"}))
        elif sql.startswith("SELECT id,status,error_code,response_json"):
            self.rows = [("run-u", "failed", "orchestrator_failed", None,
                          {"surface": "qa_coach_feed", "feed_item_id": "card-u"})]
        elif sql.startswith("SELECT run_id,tool_name,status,selector_json"):
            selector = None if self.missing_selector else {
                "setup_id": 3 if self.wrong_setup else 2,
                "_selected_feed_setup_id": 3 if self.wrong_setup else 2, "asset": "BTC",
                "quote_currency": "EUR" if self.wrong_pair else "USDT"}
            self.rows = [("orphan-run" if self.orphan_tool else "run-u",
                          "get_active_plan_and_strategy",
                          "failed" if self.failed_tool else "completed", selector,
                          None if self.null_success else True)]
            if self.extra_malformed_plan:
                self.rows.append(("run-u", "get_active_plan_and_strategy", "completed",
                                  {"asset": "BTC", "quote_currency": "USDT",
                                   "setup_id": 2}, True))
            if self.ancillary_wrong_pair:
                self.rows.append(("run-u", "get_market_snapshot", "completed",
                                  {"asset": "BTC", "quote_currency": "EUR"}, True))
            if self.unexpected_tool:
                self.rows.append(("run-u", "confirm_order", "failed", {}, False))
            if self.unexpected_read_tool:
                self.rows.append(("run-u", "read_active_setup", "completed",
                                  {"asset": "BTC", "quote_currency": "USDT",
                                   "setup_id": 2}, True))
            self.rows.extend(("run-u", "read_profile", "completed", {}, True)
                             for _ in range(self.extra_read_calls))
        elif sql.startswith("SELECT run_id,state_json FROM finn_v2_runtime_contracts"):
            self.rows = [("run-u", {"responses_exchange": {"tool_trace": [{
                "name": "get_active_plan_and_strategy", "result": {"results": [
                    {"scope": "read_active_setup", "status": "completed",
                     "data": {"private": "token-123"}},
                    {"scope": "read_profile", "status": "unavailable"},
                ]},
            }]}})]
        elif sql.startswith("SELECT d.status,d.lease_expires_at"):
            self.rows = []
        elif sql.startswith("SELECT COUNT(*) FROM"):
            self.rows = [(0,)]
        elif sql.startswith("SELECT cash_eur,position_qty,invested_eur"):
            self.rows = [(100, 0, 0)]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rolled_back = False
        self.committed = False
        self.closed = False

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


class _ExactCursor(_Cursor):
    def __init__(self, *, variant=None):
        super().__init__()
        self.variant = variant
        self.finished = datetime.now(timezone.utc) - timedelta(hours=2)

    def execute(self, query, params=()):
        super().execute(query, params)
        sql = " ".join(query.split())
        if sql.startswith("SELECT id,event_key,event_type,subject_type"):
            self.rows = [
                ("card-u", "plan-review:2", "plan_review", "setup", "2", "BTC",
                 "handled", {"setup_id": 2, "market_id": 12,
                             "trading_pair": "BTC/USDT", "status": "measured_move",
                             "plan_status": "insufficient_data", "source_status": "missing_scores"}),
                ("next-u", "strategy-next-step:2", "strategy_next_step", "setup",
                 "2", "BTC", "unread", {"setup_id": 2, "market_id": 12,
                                        "trading_pair": "BTC/USDT",
                                        "setup_name": plan.NAMES["USDT"]}),
                ("next-e", "strategy-next-step:3", "strategy_next_step", "setup",
                 "3", "BTC", "unread", {"setup_id": 3, "market_id": 13,
                                        "trading_pair": "BTC/EUR",
                                        "setup_name": plan.NAMES["EUR"]}),
                ("match-eth", "plan-match:1", "plan_match", "setup", "1", "ETH",
                 "resolved", {"setup_id": 1, "status": "matches",
                              "match_status": "matches"}),
            ]
            if self.variant == "wrong_feed_key":
                row = self.rows[1]
                self.rows[1] = (row[0], "other:key", *row[2:])
            elif self.variant == "extra_feed":
                self.rows.append(("extra", "plan-review:3", "plan_review", "setup",
                                  "3", "BTC", "unread", {"setup_id": 3}))
            elif self.variant == "wrong_feed_pair":
                self.rows[2][7]["trading_pair"] = "BTC/USDT"
        elif sql.startswith("SELECT id,status,error_code,response_json"):
            finished = (datetime.now(timezone.utc) - timedelta(minutes=5)
                        if self.variant == "recent_run" else self.finished)
            self.rows = [("run-u", "completed", None,
                          {"content": "Voor BTC/USDT kan ik je plan nu niet beoordelen."},
                          {"surface": "qa_coach_feed", "feed_item_id": "card-u"},
                          "trace-u", finished)]
        elif sql.startswith("SELECT run_id,tool_name,status,selector_json"):
            started = self.finished - timedelta(minutes=1)
            ended = self.finished - timedelta(seconds=30)
            rows = []
            for (name, status, success), count in recovery.EXACT_READ_RESULTS.items():
                for _ in range(count):
                    selector = {key: {
                        "asset": "BTC", "quote_currency": "USDT", "setup_id": 2,
                    }[key] for key in recovery.EXACT_READ_SELECTORS[name]}
                    rows.append(("run-u", name, status, selector, success,
                                 "trace-u", None, started,
                                 None if status == "executing" else ended))
            if self.variant == "action_call":
                row = rows[0]
                rows[0] = (row[0], "confirm_order", *row[2:])
            elif self.variant == "wrong_selector":
                row = rows[0]
                rows[0] = (*row[:3], {**row[3], "quote_currency": "EUR"}, *row[4:])
            elif self.variant == "missing_selector":
                row = rows[0]
                rows[0] = (*row[:3], {}, *row[4:])
            elif self.variant == "wrong_owner_selector":
                row = rows[0]
                rows[0] = (*row[:3], {**row[3], "user_id": 999}, *row[4:])
            elif self.variant == "wrong_trace":
                row = rows[0]
                rows[0] = (*row[:5], "other-trace", *row[6:])
            elif self.variant == "operation_lineage":
                row = rows[0]
                rows[0] = (*row[:6], "operation-private", *row[7:])
            elif self.variant == "extra_tool":
                rows.append(rows[0])
            elif self.variant == "unfinished_late":
                index = next(i for i, row in enumerate(rows)
                             if row[1] == "read_review_history")
                row = rows[index]
                rows[index] = (*row[:7], self.finished + timedelta(seconds=1), row[8])
            elif self.variant == "unfinished_ended":
                index = next(i for i, row in enumerate(rows)
                             if row[1] == "read_review_history")
                row = rows[index]
                rows[index] = (*row[:8], ended)
            self.rows = rows
        elif sql.startswith("SELECT d.status,d.lease_expires_at"):
            self.rows = ([("running", datetime.now(timezone.utc) + timedelta(minutes=5))]
                         if self.variant == "active_dispatch" else [])
        elif sql.startswith("SELECT COUNT(*) FROM bot_orders") and self.variant == "financial_row":
            self.rows = [(1,)]


def test_exact_retained_shape_is_guarded_cleanup_candidate(monkeypatch):
    _authorize(monkeypatch)
    cursor = _ExactCursor()
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["fixture_state"] == "QUARANTINED_INACTIVE"
    assert result["safe_to_cleanup"] is True
    assert result["card_shape_ok"] is True
    assert result["exact_tool_shape_ok"] is True
    assert result["stale_read_quiescent"] is True
    assert result["dispatch_quiescent"] is True
    assert result["run_count"] == 1
    assert result["tool_call_count"] == 27
    assert result["turns"][0]["status"] == "completed"
    assert result["turns"][0]["answer_checks"]["current_status_first"] is True
    assert conn.rolled_back and not conn.committed


@pytest.mark.parametrize("variant", [
    "wrong_feed_key", "extra_feed", "wrong_feed_pair", "action_call",
    "wrong_selector", "missing_selector", "wrong_owner_selector",
    "wrong_trace", "operation_lineage", "extra_tool", "unfinished_late",
    "unfinished_ended", "recent_run", "active_dispatch", "financial_row",
])
def test_exact_retained_shape_fails_closed_on_any_drift(monkeypatch, variant):
    _authorize(monkeypatch)
    cursor = _ExactCursor(variant=variant)
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False
    assert conn.rolled_back and not conn.committed


def test_audit_projects_only_fixed_categories_and_never_writes(monkeypatch):
    _authorize(monkeypatch)
    cursor = _Cursor()
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False
    assert result["run_count"] == 1
    assert result["card_shape_ok"] is False
    assert result["legacy_card_shape_ok"] is True
    assert result["financial_rows_present"] is False
    assert result["turns"][0]["selected_card_bound"] is True
    assert result["turns"][0]["plan_read_pair_bound"] is False
    assert result["tool_call_binding_ok"] is True
    assert result["plan_read_verified"] is False
    assert result["turns"][0]["status"] == "failed"
    assert result["turns"][0]["opening_diagnostic"]["status_line"] == "none"
    assert result["legacy_card_mismatch_fields"] == []
    assert result["feed_row_count"] == 1
    assert result["feed_diagnostics"][0]["selected_by_run"] is True
    assert result["feed_diagnostics"][0]["subject_relation"] == "usdt"
    assert result["tool_call_count"] == 1
    assert result["tool_diagnostics"][0]["name"] == "get_active_plan_and_strategy"
    assert result["turns"][0]["read_scopes"] == [
        {"scope": "read_active_setup", "status": "completed"},
        {"scope": "read_profile", "status": "unavailable"},
    ]
    assert "child" not in result and "bot" not in result
    assert "run-u" not in str(result) and "card-u" not in str(result)
    assert "token-123" not in str(result)
    assert conn.rolled_back and conn.closed and not conn.committed
    assert cursor.statements[0][0] == "SET TRANSACTION READ ONLY"
    assert all(not sql.startswith(("INSERT", "UPDATE", "DELETE"))
               for sql, _ in cursor.statements)


def test_audit_diagnoses_mismatches_without_selector_values(monkeypatch):
    _authorize(monkeypatch)
    cursor = _Cursor(bad_card=True, wrong_pair=True, extra_malformed_plan=True,
                     unexpected_read_tool=True)
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False
    assert result["legacy_card_mismatch_fields"] == ["evidence_pair"]
    assert result["unexpected_tool_call_present"] is True
    assert result["tool_call_count"] == 3
    assert result["tool_diagnostics_truncated"] is False
    assert [item["name"] for item in result["tool_diagnostics"]] == [
        "get_active_plan_and_strategy", "get_active_plan_and_strategy",
        "read_active_setup"]
    assert result["tool_diagnostics"][0]["allowed_by_cleanup"] is False
    assert result["tool_diagnostics"][0]["selector"]["quote_currency"] == "mismatch"
    assert result["tool_diagnostics"][1]["selector"]["_selected_feed_setup_id"] == "missing"
    assert result["tool_diagnostics"][2]["allowed_by_cleanup"] is True
    assert "run-u" not in str(result) and "card-u" not in str(result)
    assert "BTC/EUR" not in str(result) and TEST_NAMESPACE not in str(result)
    assert conn.rolled_back and not conn.committed


def test_audit_classifies_every_extra_feed_without_exposing_values(monkeypatch):
    _authorize(monkeypatch)
    cursor = _Cursor(extra_card=True, extra_unrelated_feed=True,
                     extra_duplicate_feed=True)
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["safe_to_cleanup"] is False
    assert result["feed_row_count"] == 4
    assert result["feed_diagnostics_truncated"] is False
    assert [row["event_type"] for row in result["feed_diagnostics"]] == [
        "plan_review", "plan_review", "analysis_ready", "plan_review"]
    assert [row["subject_relation"] for row in result["feed_diagnostics"]] == [
        "usdt", "eur", "other", "usdt"]
    assert [row["selected_by_run"] for row in result["feed_diagnostics"]] == [
        True, False, False, False]
    assert "private" not in str(result) and "card-x" not in str(result)


def test_audit_lists_all_observed_read_calls_up_to_bounded_limit(monkeypatch):
    _authorize(monkeypatch)
    cursor = _Cursor(extra_read_calls=13)
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["safe_to_cleanup"] is False
    assert result["tool_call_count"] == 14
    assert result["tool_diagnostics_truncated"] is False
    assert len(result["tool_diagnostics"]) == 14
    assert all(item["name"] in {"read_profile", "get_active_plan_and_strategy"}
               for item in result["tool_diagnostics"])


@pytest.mark.parametrize("opening,old,alternative", [
    ("Voor BTC/USDT kan ik je plan nu niet beoordelen.", False, True),
    ("Je BTC/USDT-plan wacht op een volledige score.", False, True),
    ("De huidige score is niet verifieerbaar.", True, False),
    ("Ik heb naar BTC/USDT gekeken.", False, False),
])
def test_opening_diagnostic_and_bounded_acceptance(opening, old, alternative):
    result = recovery._opening_diagnostic(opening)
    assert result["old_lexicon_first_line"] is old
    assert result["alternative_status_first_line"] is alternative
    assert result["status_line"] == ("first" if old or alternative else "none")
    assert plan._answer_checks(opening, "USDT")["current_status_first"] is old or alternative


@pytest.mark.parametrize("variant", ["bad_card", "bad_marker", "extra_card",
                                     "unexpected_tool", "wrong_pair", "missing_selector",
                                     "wrong_setup", "failed_tool", "null_success",
                                     "orphan_tool", "extra_malformed_plan",
                                     "ancillary_wrong_pair"])
def test_audit_fails_closed_on_card_or_marker_conflict(monkeypatch, variant):
    _authorize(monkeypatch)
    cursor = _Cursor(**{variant: True})
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    result = recovery.audit_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["fixture_state"] == "RETAINED_UNVERIFIED"
    assert result["safe_to_cleanup"] is False
    if variant == "unexpected_tool":
        assert result["unexpected_tool_call_present"] is True
        assert result["tool_diagnostics"][0]["name"] == "other_or_action"
        assert "confirm_order" not in str(result)
    if variant in {"wrong_pair", "missing_selector", "wrong_setup", "failed_tool", "null_success",
                   "orphan_tool", "extra_malformed_plan"}:
        assert result["plan_read_verified"] is False
    if variant in {"extra_malformed_plan", "ancillary_wrong_pair"}:
        assert result["tool_call_binding_ok"] is False
    if variant == "bad_marker":
        assert not any("FROM finn_v2_runs" in sql for sql, _ in cursor.statements)


def test_cleanup_refuses_unsafe_target_without_dml(monkeypatch):
    _authorize(monkeypatch, cleanup=True)
    cursor = _Cursor()
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "safe_to_cleanup": False, "fixture_state": "RETAINED_UNVERIFIED"})
    result = recovery.cleanup_fixture(TEST_NAMESPACE, CURRENT_SHA)
    assert result["result"] == "FAIL"
    assert conn.rolled_back and not conn.committed
    assert not cursor.statements


@pytest.mark.parametrize("fail_table", [None, "daily_scores"])
def test_cleanup_is_guarded_atomic_and_reports_only_sqlstate_class(monkeypatch, fail_table):
    _authorize(monkeypatch, cleanup=True)

    class CleanupCursor:
        def __init__(self):
            self.rows = []
            self.rowcount = 0
            self.statements = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params=()):
            sql = " ".join(query.split())
            self.statements.append(sql)
            if sql.startswith("SELECT to_regclass"):
                self.rows = [(params[0],)]
            elif sql == "DELETE FROM daily_scores WHERE user_id=%s" and fail_table:
                error = RuntimeError("private database details")
                error.sqlstate = "23503"
                raise error
            elif sql.startswith("DELETE FROM users"):
                self.rowcount = 1
                self.rows = []
            elif sql.startswith("SELECT COUNT(*) FROM users"):
                self.rows = [(0,)]
            else:
                self.rows = []

        def fetchone(self):
            return self.rows[0] if self.rows else None

    cursor = CleanupCursor()
    conn = _Connection(cursor)
    monkeypatch.setattr(fixture, "_connection", lambda: conn)
    monkeypatch.setattr(recovery, "_target", lambda *_args, **_kwargs: {
        "safe_to_cleanup": True, "fixture_state": "QUARANTINED_INACTIVE",
        "child": 123})
    result = recovery.cleanup_fixture(TEST_NAMESPACE, CURRENT_SHA)
    if fail_table:
        assert result == {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                          "cleanup_stage": "daily_scores", "sqlstate_class": "23"}
        assert conn.rolled_back and not conn.committed
        assert not any(sql.startswith("DELETE FROM users") for sql in cursor.statements)
        assert "private database details" not in str(result)
    else:
        assert result["result"] == "PASS"
        assert result["fixture_state"] == "NO_RETAINED_FIXTURE"
        assert conn.committed and not conn.rolled_back
        assert cursor.statements.index("DELETE FROM finn_coach_feed_items WHERE user_id=%s") < (
            cursor.statements.index("DELETE FROM setups WHERE user_id=%s"))
        assert cursor.statements[-1] == "SELECT COUNT(*) FROM users WHERE id=%s"


def test_recovery_dispatch_is_exact_and_separates_audit_from_cleanup(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$QA_DISPATCH_CAPTURE"\n')
    gh.chmod(0o700)
    capture = tmp_path / "capture"
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}",
               QA_DISPATCH_CAPTURE=str(capture))
    for profile, actions in (("plan_review_journey_fixture_audit", "false"),
                             ("plan_review_journey_fixture_cleanup", "true")):
        valid = subprocess.run(["bash", str(DISPATCH), CURRENT_SHA, profile,
                                "none", TEST_NAMESPACE],
                               env=dict(env, FINN_QA_ALLOW_FIXTURE_ACTIONS=actions,
                                        FINN_QA_ALLOW_FIXTURE_EXECUTION="false"),
                               capture_output=True, text=True, check=False)
        assert valid.returncode == 0
        dispatched = capture.read_text().splitlines()
        assert f"qa_profile={profile}" in dispatched
        assert f"allow_fixture_actions={actions}" in dispatched
        capture.unlink()
        for manifest, flag, execution, namespace in (
            ("other", actions, "false", TEST_NAMESPACE),
            ("none", "true" if actions == "false" else "false", "false", TEST_NAMESPACE),
            ("none", actions, "true", TEST_NAMESPACE),
            ("none", actions, "false", TEST_NAMESPACE.replace("47314064884", "47314064885")),
        ):
            rejected = subprocess.run(["bash", str(DISPATCH), CURRENT_SHA, profile,
                                       manifest, namespace],
                                      env=dict(env, FINN_QA_ALLOW_FIXTURE_ACTIONS=flag,
                                               FINN_QA_ALLOW_FIXTURE_EXECUTION=execution),
                                      capture_output=True, text=True, check=False)
            assert rejected.returncode != 0
            assert not capture.exists()


def test_workflow_and_runner_allowlists_have_both_recovery_profiles():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    options = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]["options"]
    assert {"plan_review_journey_fixture_audit",
            "plan_review_journey_fixture_cleanup"}.issubset(set(options))
    source = WORKFLOW.read_text(encoding="utf-8")
    assert "export FINN_QA_ALLOW_PLAN_REVIEW_RECOVERY=0" in source
    assert "export FINN_QA_ALLOW_PLAN_REVIEW_RECOVERY=1" in source
    assert "qa-47314064884-1-4324930f-[0-9a-f]{8}" in source
    assert "plan_review_journey_fixture_audit" in source
    assert "plan_review_journey_fixture_cleanup" in source
