import asyncio

import pytest

from backend.scripts import probe_protected_pair_context_journey as probe


def test_pair_context_probe_refuses_unapproved_fixture_actions(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "123")
    monkeypatch.setenv("FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    with pytest.raises(RuntimeError, match="pair_journey_not_authorized"):
        probe._bound_owner("qa-123456-1-abcdef12-12345678", "abcdef12" + "0" * 32)


def test_pair_context_probe_refuses_trade_execution_flag(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "123")
    monkeypatch.setenv("FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="pair_journey_not_authorized"):
        probe._bound_owner("qa-123456-1-abcdef12-12345678", "abcdef12" + "0" * 32)


def test_failed_case_quarantines_child_and_preserves_diagnostic_rows(monkeypatch):
    calls = []
    monkeypatch.setattr(probe.fixture, "_seed", lambda namespace, bound, bot_active:
                        (456, 789, "local"))
    monkeypatch.setattr(probe, "_seed_pairs", lambda *args: None)
    monkeypatch.setattr(probe, "_snapshot", lambda user_id: {
        "btc_watchlist": 1, "bot_orders": 0, "bot_executions": 0,
        "exchange_keys": 0, "active_or_live_bots": 0,
    })
    monkeypatch.setattr(probe, "_pair_rows", lambda user_id: (("BTC", 12, "EUR"),))

    async def source(*args):
        return True

    async def fail_turn(*args):
        raise RuntimeError("synthetic_failure")

    monkeypatch.setattr(probe, "_watchlist_source", source)
    monkeypatch.setattr(probe, "_turn", fail_turn)
    monkeypatch.setattr(probe.fixture, "_cleanup", lambda *args, **kwargs:
                        calls.append("cleanup"))
    monkeypatch.setattr(probe.fixture, "_quarantine", lambda *args:
                        calls.append("quarantine"))
    trace = {}
    with pytest.raises(RuntimeError, match="synthetic_failure"):
        asyncio.run(probe._scenario(
            "qa-123456-1-abcdef12-12345678", 123, "abcdef12" + "0" * 32,
            "unique_eur", ("EUR",), trace,
        ))
    assert calls == ["quarantine"]
    assert trace["fixture_state"] == "quarantined"
    assert trace["fixture_namespace"].startswith("qa-123456-1-abcdef12-")


def test_recovery_rejects_namespace_from_other_release(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "123")
    with pytest.raises(RuntimeError, match="pair_journey_not_authorized"):
        probe._recovery_target("qa-123456-1-abcdef12-12345678", "12345678" + "0" * 32)


def test_recovery_refuses_delete_when_fixture_audit_is_unsafe(monkeypatch):
    monkeypatch.setenv("FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    monkeypatch.setattr(probe, "_recovery_target", lambda *args: {
        "safe_to_cleanup": False, "user_id": 456, "bot_id": 789,
    })
    monkeypatch.setattr(probe.fixture, "_cleanup", lambda *args, **kwargs:
                        pytest.fail("unsafe fixture was deleted"))
    with pytest.raises(RuntimeError, match="pair_journey_fixture_unsafe"):
        probe.cleanup_fixture("qa-123456-1-abcdef12-12345678", "abcdef12" + "0" * 32)
