"""Safety gates for the isolated FINN memory QA journey."""

import pytest

from backend.scripts import probe_protected_finn_learning_memory as probe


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
    with pytest.raises(RuntimeError, match="learning_memory_not_authorized"):
        probe._bound(NAMESPACE.replace("aaaaaaaa", "cccccccc"), SHA, action=action)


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
                return [(99, "user", False, {"qa_fixture": probe.MARKER,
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
