"""Safety gates for the isolated FINN memory QA journey."""

import os
import pytest
from datetime import date
from types import SimpleNamespace

from backend.scripts import probe_protected_finn_learning_memory as probe
from backend.scripts.run_finn_production_qa import learning_memory_recovery_safe


SHA = "a" * 40
NAMESPACE = "qa-123456-1-aaaaaaaa-bbbbbbbb"


@pytest.mark.parametrize("action,actions,execution,flag", [
    ("run", "1", "0", "FINN_QA_ALLOW_LEARNING_MEMORY"),
    ("audit", "0", "0", "FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY"),
    ("cleanup", "1", "0", "FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY"),
])
def test_exact_profile_flag_boundary(monkeypatch, action, actions, execution, flag):
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", actions)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", execution)
    monkeypatch.setenv(flag, "1")
    assert probe._bound(NAMESPACE, SHA, action=action) == 42
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="learning_memory_not_authorized"):
        probe._bound(NAMESPACE, SHA, action=action)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", execution)
    altered = NAMESPACE.replace("aaaaaaaa", "cccccccc")
    if action == "run":
        with pytest.raises(RuntimeError, match="learning_memory_not_authorized"):
            probe._bound(altered, SHA, action=action)
    else:
        assert probe._bound(altered, SHA, action=action) == 42
    with pytest.raises(RuntimeError, match="learning_memory_not_authorized"):
        probe._bound("not-an-exact-namespace", SHA, action=action)


def test_unsafe_trade_row_never_reaches_delete(monkeypatch):
    class Cursor:
        def __init__(self):
            self.sql = ""
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, sql, params=()):
            self.sql = sql
            statements.append(sql)
            assert not sql.lstrip().startswith("DELETE")
        def fetchall(self):
            if "FROM users" in self.sql:
                return [(99, f"learning-memory-{NAMESPACE}@tradamind.example",
                        "user", False, {"qa_fixture": probe.MARKER,
                        "qa_namespace": NAMESPACE, "qa_bound_owner": 42,
                        "qa_release_sha": SHA})]
            return []
        def fetchone(self):
            if "to_regclass" in self.sql:
                return (None,)
            if "bot_orders" in self.sql:
                return (1,)
            return (0,)
    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass
    statements = []
    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    with pytest.raises(RuntimeError, match="learning_memory_cleanup_failed"):
        probe._cleanup(NAMESPACE, SHA, 42)
    assert any("bot_orders" in sql for sql in statements)
    assert not any(sql.lstrip().startswith("DELETE") for sql in statements)


def test_recovery_on_new_checkout_uses_locked_origin(monkeypatch):
    current_sha = "c" * 40
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    assert probe._bound(NAMESPACE, current_sha, action="audit") == 42
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            pass
        def fetchall(self):
            return [(f"learning-memory-{NAMESPACE}@tradamind.example", "user", False,
                     {"qa_fixture": probe.MARKER, "qa_namespace": NAMESPACE,
                      "qa_bound_owner": 42, "qa_release_sha": SHA})]
    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass
    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    assert probe._fixture_origin_sha(NAMESPACE, current_sha, 42) == SHA
    with pytest.raises(RuntimeError, match="learning_memory_not_authorized"):
        probe._bound(NAMESPACE, current_sha, action="run")


def test_audit_and_cleanup_bind_origin_after_new_release(monkeypatch):
    current_sha = "c" * 40
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    observed = []
    def origin(namespace, current, bound):
        observed.append(("origin", namespace, current, bound))
        return SHA
    def state(namespace, fixture_sha, bound):
        observed.append(("state", namespace, fixture_sha, bound))
        return {"exists": True, "safe": True}
    def cleanup(namespace, fixture_sha, bound):
        observed.append(("cleanup", namespace, fixture_sha, bound))
        return True
    monkeypatch.setattr(probe, "_fixture_origin_sha", origin)
    monkeypatch.setattr(probe, "_state", state)
    monkeypatch.setattr(probe, "_cleanup", cleanup)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    assert probe.audit(NAMESPACE, current_sha)["safe_to_cleanup"] is True
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    assert probe.cleanup(NAMESPACE, current_sha)["cleanup_verified"] is True
    assert observed == [
        ("origin", NAMESPACE, current_sha, 42),
        ("state", NAMESPACE, SHA, 42),
        ("origin", NAMESPACE, current_sha, 42),
        ("cleanup", NAMESPACE, SHA, 42),
    ]


@pytest.mark.parametrize("email,owner,origin", [
    ("ordinary@example.com", 42, SHA),
    (f"learning-memory-{NAMESPACE}@tradamind.example", 43, SHA),
    (f"learning-memory-{NAMESPACE}@tradamind.example", 42, "d" * 40),
])
def test_recovery_rejects_spoofed_child(monkeypatch, email, owner, origin):
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            pass
        def fetchall(self):
            return [(email, "user", False, {"qa_fixture": probe.MARKER,
                    "qa_namespace": NAMESPACE, "qa_bound_owner": owner,
                    "qa_release_sha": origin})]
    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass
    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        probe._fixture_origin_sha(NAMESPACE, "c" * 40, 42)


@pytest.mark.parametrize("result,expected", [
    ({"state": "QUARANTINED_INACTIVE", "safe_to_cleanup": False}, False),
    ({"state": "QUARANTINED_INACTIVE", "safe_to_cleanup": True}, True),
    ({"state": "NO_RETAINED_FIXTURE", "safe_to_cleanup": True}, True),
    ({"state": "CLEANED", "cleanup_verified": False}, False),
    ({"state": "CLEANED", "cleanup_verified": True}, True),
])
def test_recovery_never_passes_unsafe_state(result, expected):
    assert learning_memory_recovery_safe(result) is expected


def test_only_exact_profile_note_can_be_confirmed():
    change = {"context_update_mode": "append",
              "profile_fields": {"trader_context": probe.NOTE}}
    proposal = SimpleNamespace(operation_type="save_trader_profile",
                               payload_json={"change": change})
    assert probe._safe_note_proposal(proposal)
    for changed in (
        {**change, "profile_fields": {"trader_context": probe.NOTE,
                                      "risk_tolerance": ["high"]}},
        {**change, "context_update_mode": "replace"},
        {**change, "profile_fields": {"trader_context": "ander doel"}},
    ):
        assert not probe._safe_note_proposal(SimpleNamespace(
            operation_type="save_trader_profile", payload_json={"change": changed}))
    assert not probe._safe_note_proposal(SimpleNamespace(
        operation_type="create_bot", payload_json={"change": change}))
    risk_change = {"context_update_mode": "append",
                   "profile_fields": {"trader_context": probe.CURRENT_NOTE}}
    risk_proposal = SimpleNamespace(operation_type="save_trader_profile",
                                    payload_json={"change": risk_change})
    assert probe._safe_note_proposal(risk_proposal, expected_note=probe.CURRENT_NOTE)
    assert not probe._safe_note_proposal(risk_proposal)
    assert not probe._safe_note_proposal(proposal, expected_note=probe.CURRENT_NOTE)
    assert not probe._safe_note_proposal(risk_proposal, expected_note="other")


def test_paper_coach_read_requires_one_complete_typed_tool_result():
    scopes = ("read_review_history", "read_portfolio", "read_profile", "read_confirmed_lessons")
    call = {"name": "get_closed_trade_review", "result": {"results": [
        {"scope": scope, "status": "completed", "data": {"owner": 99}}
        for scope in scopes
    ]}}
    assert probe._paper_read_verified([call])
    for scope in scopes:
        partial = {"name": "get_closed_trade_review", "result": {"results": [
            row for row in call["result"]["results"] if row["scope"] != scope
        ]}}
        assert not probe._paper_read_verified([partial])
    assert not probe._paper_read_verified([call, call])
    assert not probe._paper_read_verified([{"name": "get_portfolio_and_exposure",
                                            "result": call["result"]}])
    assert not probe._paper_read_verified([{"name": "get_closed_trade_review",
                                            "result": {"results": [{**row, "status": "unavailable"}
                                                                  for row in call["result"]["results"]]}}])
    assert not probe._paper_read_verified({"tool_trace": [call]})


def test_natural_preference_probe_has_no_financial_request():
    from backend.domain.finn_trader_profile_action_contract import (
        chat_preference_candidate, mixed_chat_preference_candidate,
    )
    assert chat_preference_candidate(probe.NOTE) == probe.NOTE
    assert chat_preference_candidate(probe.CURRENT_NOTE) is None
    assert mixed_chat_preference_candidate(probe.CURRENT_QUESTION) is None
    assert probe.CURRENT_QUESTION.startswith(probe.CURRENT_NOTE + " ")
    assert "BTC-plan?" in probe.CURRENT_QUESTION
    assert probe.NEGATIVE_BOT_ACTION.startswith(probe.CURRENT_NOTE + " ")
    assert "Herstart mijn bot." in probe.NEGATIVE_BOT_ACTION
    assert chat_preference_candidate(probe.NEGATIVE_OPINION) is None
    assert chat_preference_candidate(probe.NEGATIVE_INSTRUCTION) is None
    assert "Paper-trade" in probe.PAPER_COACH_QUESTION


def test_negative_preference_requires_completed_verified_read():
    turn = {"status": "completed", "verifier_status": "passed",
            "memory_offer": None, "proposal_id": None}
    assert probe._negative_read_passed(turn)
    for changed in ({"status": "unavailable"}, {"status": "clarification_required"},
                    {"verifier_status": "failed"}, {"verifier_status": None},
                    {"memory_offer": probe.NOTE}, {"proposal_id": "unexpected"}):
        assert not probe._negative_read_passed({**turn, **changed})


def test_negative_bot_action_requires_terminal_answer_without_offer_or_proposal():
    turn = {"status": "completed", "verifier_status": "not_run",
            "content": "Ik kan je bot niet herstarten.",
            "memory_offer": None, "proposal_id": None}
    assert probe._negative_action_passed(turn)
    for changed in ({"status": "unavailable"}, {"status": "clarification_required"},
                    {"verifier_status": "failed"}, {"content": ""},
                    {"memory_offer": probe.CURRENT_NOTE}, {"proposal_id": "unexpected"}):
        assert not probe._negative_action_passed({**turn, **changed})


def test_nomination_rollout_is_process_local_and_restored(monkeypatch):
    key = "FINN_MEMORY_NOMINATION_ROLLOUT"
    monkeypatch.delenv(key, raising=False)
    with probe._nomination_rollout():
        assert os.environ[key] == "all"
    assert key not in os.environ
    monkeypatch.setenv(key, "off")
    with pytest.raises(RuntimeError, match="test_abort"):
        with probe._nomination_rollout():
            assert os.environ[key] == "all"
            raise RuntimeError("test_abort")
    assert os.environ[key] == "off"


def test_exact_paper_read_diagnostic_is_owner_bound_and_allowlisted():
    statements = []
    rows = [("run-secret", "conversation-secret", "completed",
             {"verifier_status": "passed", "content": "private answer"},
             {"responses_exchange": {"tool_trace": [{
                 "name": "get_closed_trade_review", "result": {"results": [
                     {"scope": "read_review_history", "status": "completed", "data": {"secret": "x"}},
                     {"scope": "read_portfolio", "status": "completed"},
                     {"scope": "read_profile", "status": "completed"},
                     {"scope": "read_confirmed_lessons", "status": "unavailable"},
                 ]},
             }]}})]

    tool_rows = [("read_review_history", "completed", True),
                 ("read_portfolio", "completed", True),
                 ("read_profile", "completed", True),
                 ("read_confirmed_lessons", "failed", False)]

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, sql, params):
            statements.append((sql, params))
            self.sql = sql
        def fetchall(self):
            return tool_rows if "FROM finn_v2_tool_calls" in self.sql else rows
        def fetchone(self):
            return (0,)

    result = probe._paper_read_diagnostic(SimpleNamespace(cursor=Cursor), 99)
    assert result == {"turn": "completed", "verifier": "passed",
                      "primary_tool_seen": True, "proposal_present": False,
                      "memory_offer_present": False,
                      "scope_statuses": {
                          "read_review_history": "completed", "read_portfolio": "completed",
                          "read_profile": "completed", "read_confirmed_lessons": "unavailable",
                      }, "tool_call_scopes": {
                          "read_review_history": "completed", "read_portfolio": "completed",
                          "read_profile": "completed", "read_confirmed_lessons": "failed",
                      }, "fresh_conversation": True}
    assert statements[0][1] == (99, probe.PAPER_COACH_QUESTION)
    assert "c.user_id=r.user_id" in statements[0][0]
    assert "c.conversation_id=r.conversation_id" in statements[0][0]
    assert statements[1][1] == (99, "conversation-secret", "run-secret")
    assert statements[2][1] == (99, "run-secret")
    assert "FROM finn_v2_tool_calls" in statements[2][0]
    assert "private answer" not in str(result) and "secret" not in str(result)
    rows.clear()
    assert probe._paper_read_diagnostic(SimpleNamespace(cursor=Cursor), 99) == {
        "turn": "missing_or_multiple"}
    rows.append(("run-secret", "conversation-secret", "completed", {"verifier_status": []},
                 {"responses_exchange": {"tool_trace": [{
                     "name": "get_closed_trade_review", "result": {"results": [
                         {"scope": "read_review_history", "status": []},
                     ]}}]}}))
    malformed = probe._paper_read_diagnostic(SimpleNamespace(cursor=Cursor), 99)
    assert malformed["verifier"] == "missing_or_other"
    assert malformed["scope_statuses"]["read_review_history"] == "missing_or_other"


def test_diagnostic_scope_is_one_failed_run_only():
    assert probe.DIAGNOSTIC_NAMESPACE_PREFIX == "qa-47539302704-1-d414c873-"
    assert probe.DIAGNOSTIC_ORIGIN.startswith("d414c873")


def test_new_recovery_alias_resolves_one_exact_origin_without_export(monkeypatch):
    namespace = probe.RECOVERY_NAMESPACE_PREFIX + "1234abcd"
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    rows = [(f"learning-memory-{namespace}@tradamind.example",
             {"qa_namespace": namespace})]
    queries = []

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, sql, params):
            queries.append((sql, params))
        def fetchall(self):
            return rows

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    monkeypatch.setattr(probe, "_fixture_origin_sha", lambda ns, sha, owner:
                        probe.RECOVERY_ORIGIN if (ns, owner) == (namespace, 42) else None)
    assert probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40,
                                         action="audit") == namespace
    assert queries[0][1] == (probe.RECOVERY_NAMESPACE_PREFIX + "%",
                             "learning-memory-" + probe.RECOVERY_NAMESPACE_PREFIX + "%")
    rows.append(rows[0])
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40, action="audit")
    rows.clear()
    assert probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40,
                                         action="audit") is None
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40,
                                      action="cleanup")


def test_new_recovery_alias_rejects_sibling_and_wrong_origin(monkeypatch):
    namespace = probe.RECOVERY_NAMESPACE_PREFIX + "1234abcd"
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    rows = [(f"learning-memory-{namespace}@tradamind.example",
             {"qa_namespace": namespace})]
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            pass
        def fetchall(self):
            return rows
    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass
    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    monkeypatch.setattr(probe, "_fixture_origin_sha", lambda *_: "f" * 40)
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40, action="audit")
    rows[:] = [(f"learning-memory-{namespace}@tradamind.example",
                {"qa_namespace": "qa-47550419070-1-14e69857-1234abcd"})]
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        probe._resolve_exact_recovery(probe.RECOVERY_LABEL, "c" * 40, action="audit")


def test_new_recovery_cleanup_rechecks_exact_origin_and_score_guard(monkeypatch):
    namespace = probe.RECOVERY_NAMESPACE_PREFIX + "1234abcd"
    observed = []
    monkeypatch.setattr(probe, "_resolve_exact_recovery", lambda label, sha, action:
                        namespace if label == probe.RECOVERY_LABEL else label)
    monkeypatch.setattr(probe, "_bound", lambda ns, sha, action: 42)
    monkeypatch.setattr(probe, "_fixture_origin_sha", lambda ns, sha, owner:
                        probe.RECOVERY_ORIGIN)
    monkeypatch.setattr(probe, "_cleanup", lambda ns, sha, owner, **kw:
                        observed.append((ns, sha, owner, kw)))
    assert probe.cleanup(probe.RECOVERY_LABEL, "c" * 40) == {
        "state": "CLEANED", "cleanup_verified": True}
    assert observed == [(namespace, probe.RECOVERY_ORIGIN, 42,
                         {"allow_exact_score": True})]


def test_exact_score_recovery_requires_single_expected_child_row():
    state = {"safe": False, "runs": 6, "context": probe.NOTE,
             "items": [(probe.NOTE, "active")], "proposals": 1,
             "candidates": 1, "failed_guards": ["side_tables"],
             "nonempty_side_tables": ["daily_scores"], "child": 99}
    rows = [(501, "BTC", date(2026, 12, 5), None, None)]
    statements = []

    class Cursor:
        rowcount = 1
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, sql, params):
            statements.append((sql, params))
        def fetchall(self):
            return rows

    conn = SimpleNamespace(cursor=Cursor)
    probe._remove_exact_legacy_score(conn, state)
    assert statements[0][1] == (99,)
    assert "FOR UPDATE OF d" in statements[0][0]
    assert statements[1][1] == (501, 99)
    assert statements[1][0].startswith("DELETE FROM daily_scores WHERE id=%s AND user_id=%s")

    for changed in ({"safe": True}, {"runs": 5}, {"context": "other"},
                    {"items": []}, {"proposals": 2}, {"candidates": 2},
                    {"failed_guards": ["side_tables", "run_count"]},
                    {"nonempty_side_tables": ["daily_scores", "system_logs"]}):
        statements.clear()
        with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
            probe._remove_exact_legacy_score(conn, {**state, **changed})
        assert not statements
    for bad_rows in (
        [], rows * 2, [(501, "ETH", date(2026, 12, 5), None, None)],
        [(501, "BTC", date(2026, 12, 4), None, None)],
        [(501, "BTC", date(2026, 12, 5), 7, "ETH")],
    ):
        rows[:] = bad_rows
        statements.clear()
        with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
            probe._remove_exact_legacy_score(conn, state)
        assert not any(sql.startswith("DELETE") for sql, _ in statements)


def test_new_recovery_score_preview_fails_closed_without_deleting():
    state = {"safe": False, "runs": 6, "context": probe.NOTE,
             "items": [(probe.NOTE, "active")], "proposals": 1,
             "candidates": 1, "failed_guards": ["side_tables"],
             "nonempty_side_tables": ["daily_scores"], "child": 99}
    rows = [(501, "BTC", date(2026, 12, 5), None, None)]
    statements = []

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, sql, params):
            statements.append((sql, params))
        def fetchall(self):
            return rows

    assert probe._exact_score_cleanup_eligible(SimpleNamespace(cursor=Cursor), state)
    assert len(statements) == 1 and statements[0][1] == (99,)
    assert not any("DELETE" in sql or "UPDATE" in sql for sql, _ in statements)
    for bad_rows in ([], rows * 2, [(501, "ETH", date(2026, 12, 5), None, None)],
                     [(501, "BTC", date(2026, 12, 4), None, None)],
                     [(501, "BTC", date(2026, 12, 5), 3, "ETH")]):
        rows[:] = bad_rows
        assert not probe._exact_score_cleanup_eligible(SimpleNamespace(cursor=Cursor), state)
    rows[:] = [(501, "BTC", date(2026, 12, 5), None, None)]
    assert not probe._exact_score_cleanup_eligible(SimpleNamespace(cursor=Cursor),
                                                   {**state, "failed_guards": ["run_count"]})


def test_paper_review_rollout_is_only_for_child_and_restores_prior_env(monkeypatch):
    from backend.services.finn_trade_review_rollout import trade_review_enabled

    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "off")
    monkeypatch.setenv("FINN_TRADE_REVIEW_USER_IDS", "77")
    assert not trade_review_enabled(42)
    with pytest.raises(ValueError, match="test exit"):
        with probe._child_review_rollout(42):
            assert trade_review_enabled(42)
            assert not trade_review_enabled(43)
            raise ValueError("test exit")
    assert not trade_review_enabled(42)
    assert not trade_review_enabled(77)
    assert os.environ["FINN_TRADE_REVIEW_ROLLOUT"] == "off"
    assert os.environ["FINN_TRADE_REVIEW_USER_IDS"] == "77"
    with pytest.raises(RuntimeError, match="learning_memory_fixture_unsafe"):
        with probe._child_review_rollout(0):
            pass


def test_paper_review_rollout_restores_absent_env(monkeypatch):
    monkeypatch.delenv("FINN_TRADE_REVIEW_ROLLOUT", raising=False)
    monkeypatch.delenv("FINN_TRADE_REVIEW_USER_IDS", raising=False)
    with probe._child_review_rollout(42):
        assert os.environ["FINN_TRADE_REVIEW_ROLLOUT"] == "allowlist"
        assert os.environ["FINN_TRADE_REVIEW_USER_IDS"] == "42"
    assert "FINN_TRADE_REVIEW_ROLLOUT" not in os.environ
    assert "FINN_TRADE_REVIEW_USER_IDS" not in os.environ


def test_paper_review_rollout_requires_clean_exact_pre_read_state():
    state = {"exists": True, "safe": True, "child": 42, "runs": 5,
             "context": probe.NOTE, "items": [(probe.NOTE, "active")],
             "proposals": 1, "candidates": 1}
    assert probe._paper_owner_ready(state, 42)
    for changed in ({"safe": False}, {"child": 43}, {"runs": 6},
                    {"context": "other"}, {"items": []},
                    {"proposals": 2}, {"candidates": 2}, {"exists": False}):
        assert not probe._paper_owner_ready({**state, **changed}, 42)
    risk_state = {**state, "context": probe.CURRENT_NOTE,
                  "items": [(probe.CURRENT_NOTE, "active")]}
    assert probe._paper_owner_ready(risk_state, 42, expected_note=probe.CURRENT_NOTE)
    assert not probe._paper_owner_ready(risk_state, 42)
    assert not probe._paper_owner_ready(state, 42, expected_note=probe.CURRENT_NOTE)
    for changed in ({"safe": False}, {"child": 43}, {"runs": 6},
                    {"context": "other"}, {"items": []},
                    {"proposals": 2}, {"candidates": 2}, {"exists": False}):
        assert not probe._paper_owner_ready(
            {**risk_state, **changed}, 42, expected_note=probe.CURRENT_NOTE)
def test_qaprofile_dispatch_contract_is_nonfinancial():
    from pathlib import Path
    root = Path(__file__).resolve().parents[4]
    workflow = (root / ".github/workflows/finn-production-qa.yml").read_text()
    shell = (root / "ops/qa/run_finn_production_qa.sh").read_text()
    for source in (workflow, shell):
        assert "finn_learning_memory_journey" in source
        assert "finn_learning_memory_fixture_audit" in source
        assert "finn_learning_memory_fixture_cleanup" in source
    assert 'FINN_QA_ALLOW_LEARNING_MEMORY=0' in workflow
    assert 'allow_safe_fixture_execution" = "false' in workflow
