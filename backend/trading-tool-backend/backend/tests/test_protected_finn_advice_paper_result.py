"""Synthetic guards for the isolated advice-to-Paper QA fixture."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest

from backend.scripts import probe_protected_finn_advice_paper_result as probe


SHA = "a" * 40
NAMESPACE = "qa-123456-1-aaaaaaaa-bbbbbbbb"


def test_provider_suggestion_requires_cited_analysis_and_is_edited_before_confirmation():
    result = {"status": "ready", "analysis": {
        "analysis_source": "ai_generated",
        "observations": [{"evidence_ids": ["fill:1", "finn_advice:choice"]}],
        "suggested_lesson": "Ik vergelijk mijn beslissing met het resultaat.",
    }}
    edited = probe._edited_analysis_lesson(result)
    assert edited != result["analysis"]["suggested_lesson"]
    assert edited.startswith("Mijn eigen controle: ")
    assert len(edited) <= 500

    for changed in (
        {**result, "status": "unavailable"},
        {**result, "analysis": {**result["analysis"], "analysis_source": "deterministic"}},
        {**result, "analysis": {**result["analysis"], "observations": [{"evidence_ids": ["fill:1"]}]}},
        {**result, "analysis": {**result["analysis"], "observations": [{"evidence_ids": "finn_advice:choice"}]}},
        {**result, "analysis": {**result["analysis"], "suggested_lesson": None}},
        {**result, "analysis": {**result["analysis"], "suggested_lesson": "x" * 351}},
        None,
    ):
        with pytest.raises(RuntimeError, match="advice_paper_analysis_failed"):
            probe._edited_analysis_lesson(changed)


@pytest.mark.parametrize("action,actions,execution,flag", [
    ("run", True, True, "FINN_QA_ALLOW_ADVICE_PAPER_RESULT"),
    ("audit", False, False, "FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY"),
    ("cleanup", True, False, "FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY"),
])
def test_exact_financial_profile_flags(monkeypatch, action, actions, execution, flag):
    monkeypatch.setenv("FINN_QA_USER_ID", "42")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1" if actions else "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1" if execution else "0")
    monkeypatch.setenv(flag, "1")
    assert probe._bound(NAMESPACE, SHA, action=action) == 42
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0" if execution else "1")
    with pytest.raises(RuntimeError, match="advice_paper_not_authorized"):
        probe._bound(NAMESPACE, SHA, action=action)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1" if execution else "0")
    with pytest.raises(RuntimeError, match="advice_paper_not_authorized"):
        probe._bound("not-exact", SHA, action=action)


def test_quote_must_be_exact_dated_eur_and_within_trade_window():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    base = {"quote_currency": "EUR", "price_eur": 90000,
            "source_observed_at": now.isoformat()}
    for age in (0, 29):
        assert probe._fresh_eur_quote({**base, "source_observed_at": (
            now - timedelta(minutes=age)).isoformat()}, now=now)
    for changed in (
        {**base, "quote_currency": "USDT"},
        {**base, "source_observed_at": (now - timedelta(minutes=31)).isoformat()},
        {**base, "source_observed_at": (now + timedelta(seconds=1)).isoformat()},
        {**base, "source_observed_at": None},
        {**base, "price_eur": float("inf")},
        {**base, "price_eur": 0},
    ):
        assert not probe._fresh_eur_quote(changed, now=now)


def test_choice_chronology_accepts_mixed_utc_timestamp_shapes_and_fails_closed():
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    completed = now - timedelta(minutes=3)
    decided = now - timedelta(minutes=2)
    ordered = now - timedelta(minutes=1)
    assert probe._choice_chronology_valid(completed, decided, ordered,
                                          "completed", now=now)
    # Legacy bot_orders.created_at can be UTC without timezone information.
    assert probe._choice_chronology_valid(completed, decided, ordered.replace(tzinfo=None),
                                          "completed", now=now)
    assert probe._choice_chronology_valid(completed.replace(tzinfo=None), decided,
                                          ordered.replace(tzinfo=None), "completed", now=now)
    for changed in (
        (None, decided, ordered, "completed"),
        (completed, "unknown", ordered, "completed"),
        (completed, decided, ordered, "failed"),
        (decided, completed, ordered, "completed"),
        (completed, decided, decided - timedelta(seconds=1), "completed"),
        (completed, now - timedelta(days=31), ordered, "completed"),
        (completed, now + timedelta(seconds=1), ordered, "completed"),
    ):
        assert not probe._choice_chronology_valid(*changed, now=now)


def test_committed_buy_verifier_accepts_naive_utc_order_timestamp(monkeypatch):
    now = datetime.now(timezone.utc)
    decision_id = "finn-advice-" + "a" * 32

    class Cursor:
        def __init__(self):
            self.step = 0
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            self.step += 1
        def fetchone(self):
            if self.step == 1:
                return ("buy", "filled", "paper", 31, 1, 1, 1)
            if self.step == 3:
                return (31, "consider", now - timedelta(minutes=2),
                        now - timedelta(minutes=3), "completed",
                        (now - timedelta(minutes=1)).replace(tzinfo=None))
            raise AssertionError("Unexpected read")
        def fetchall(self):
            assert self.step == 2
            return [(decision_id, 31)]

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    probe._verify_buy(99, 7, 31, decision_id, 101)


def test_review_links_ledger_ids_not_order_ids():
    # Order IDs and ledger IDs intentionally differ, as in production.
    ledger = [
        (7, 31, "paper_initial_funding", 10, 0, None, 500),
        (7, 31, "execute", -5, 0.00005, 101, 501),
        (7, 31, "execute", 5, -0.00005, 102, 502),
    ]
    side_by_order = {101: "buy", 102: "sell"}
    review = (900, 7, "BTC", "paper", 501, 502)
    assert probe._reviews_match_ledger_ids([review], ledger, side_by_order)
    assert not probe._reviews_match_ledger_ids(
        [(900, 7, "BTC", "paper", 101, 102)], ledger, side_by_order)
    assert not probe._reviews_match_ledger_ids(
        [(900, 7, "BTC", "paper", 502, 501)], ledger, side_by_order)


def test_exact_run_audit_categories_are_fixed_and_value_free():
    state = {
        "counts": {"bot_executions": 1, "finn_trade_order_context": 1},
        "bots": [(7, 31, "manual", False, False, 10, 0)],
        "setups": [(1, 31, NAMESPACE, "BTC")],
        "strategies": [(2, 1, 31, NAMESPACE, "BTC")],
        "orders": [(101, 7, 31, "buy", "filled", "paper")],
        "ledger": [(7, 31, "paper_initial_funding", 10, 0, None, 500),
                   (7, 31, "execute", -5, 0.00005, 101, 501)],
        "portfolio": [(7, "BTC", 5, 0.00005)],
        "decisions": [(900, 31, "consider", "run")],
        "links": [(900, 101, 31)],
        "reviews": [], "market": (31,), "runs": [("run", "completed")],
        "namespace": NAMESPACE,
    }
    assert probe._snapshot_audit_categories(**state) == []
    state["portfolio"] = [(7, "BTC", 9, 0.00005)]
    assert probe._snapshot_audit_categories(**state) == ["portfolio_scope"]
    state["portfolio"] = [(7, "BTC", 5, 0.00005)]
    state["links"] = []
    assert probe._snapshot_audit_categories(**state) == ["decision_link"]


def test_null_execution_market_requires_exact_failed_run_order_and_advice_lineage():
    namespace = probe.EXACT_BUY_FAILURE_PREFIX + "d44e1da7"
    state = {
        "bots": [(7, 31, "manual", False, False, 10, 0)],
        "orders": [(101, 7, 31, "buy", "filled", "paper")],
        "ledger": [(7, 31, "paper_initial_funding", 10, 0, None, 500),
                   (7, None, "execute", -5, 0.00005, 101, 501)],
        "decisions": [(900, 31, "consider", "run")],
        "links": [(900, 101, 31)],
    }
    assert probe._exact_null_ledger_market_lineage(namespace, **state)
    assert not probe._exact_null_ledger_market_lineage(NAMESPACE, **state)
    assert not probe._exact_null_ledger_market_lineage(
        probe.EXACT_BUY_FAILURE_PREFIX + "aaaaaaaa", **state)
    changes = (
        {"orders": [(101, 7, 32, "buy", "filled", "paper")]},
        {"orders": [(101, 8, 31, "buy", "filled", "paper")]},
        {"orders": [(101, 7, 31, "sell", "filled", "paper")]},
        {"ledger": [state["ledger"][0], (7, None, "execute", -5, 0.00005, 102, 501)]},
        {"decisions": [(900, 32, "consider", "run")]},
        {"links": [(900, 102, 31)]},
        {"links": [(901, 101, 31)]},
        {"links": []},
    )
    for changed in changes:
        assert not probe._exact_null_ledger_market_lineage(namespace,
                                                            **{**state, **changed})


def test_exact_run_diagnosis_is_only_projected_for_bound_failed_run(monkeypatch):
    monkeypatch.setattr(probe, "_bound", lambda *_args, **_kwargs: 42)
    monkeypatch.setattr(probe, "_origin", lambda *_args: SHA)
    monkeypatch.setattr(probe, "_snapshot", lambda *_args, **_kwargs: {
        "exists": True, "safe": False, "orders": 1,
        "audit_categories": ["portfolio_scope"],
        "buy_observation": {"order_side": "buy", "order_status": "filled",
                            "environment": "paper", "market_match": True,
                            "linked_execution_ledger_decision": True,
                            "choice_chronology": False},
    })
    exact = probe.audit(probe.EXACT_BUY_FAILURE_PREFIX + "d44e1da7", SHA)
    assert exact["failed_checks"] == ["portfolio_scope"]
    assert exact["buy_observation"]["choice_chronology"] is False
    other = probe.audit(NAMESPACE, SHA)
    assert "failed_checks" not in other and "buy_observation" not in other


@pytest.mark.parametrize("namespace,execution_market,portfolio_cash,expected_safe,expected_failed,market_state", [
    (probe.EXACT_BUY_FAILURE_NAMESPACE, 31, 9, False, ["portfolio_scope"], "exact"),
    (probe.EXACT_BUY_FAILURE_NAMESPACE, None, 5, True, [], "legacy_null_exact_link"),
    (probe.EXACT_BUY_FAILURE_PREFIX + "aaaaaaaa", None, 5, False,
     ["execution_ledger"], "null_unverified"),
])
def test_exact_audit_snapshot_handles_naive_order_timestamp(
        monkeypatch, namespace, execution_market, portfolio_cash, expected_safe,
        expected_failed, market_state):
    origin = "8e148aee" + "a" * 32
    now = datetime.now(timezone.utc)
    completed = now - timedelta(minutes=3)
    decided = now - timedelta(minutes=2)
    ordered = (now - timedelta(minutes=1)).replace(tzinfo=None)

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, query, params=()):
            self.query = " ".join(query.split())
            self.params = params
        def fetchone(self):
            query = self.query
            if "SELECT to_regclass" in query:
                return (self.params[0],)
            if "SELECT COUNT(*) FROM" in query:
                table = query.split("FROM ", 1)[1].split(" ", 1)[0]
                return ({"bot_executions": 1,
                         "finn_trade_order_context": 1}.get(table, 0),)
            if "FROM trading_markets" in query:
                return (31,)
            if "COUNT(DISTINCT e.id)" in query:
                return (1, 1, 1)
            raise AssertionError(query)
        def fetchall(self):
            query = self.query
            if "FROM users" in query:
                return [(99, probe._email(namespace), "user", False,
                         {"qa_fixture": probe.MARKER, "qa_namespace": namespace,
                          "qa_bound_owner": 42, "qa_release_sha": origin})]
            if "FROM bot_configs" in query:
                return [(7, 31, "manual", False, False, 10, 0)]
            if "FROM setups" in query:
                return [(1, 31, namespace, "BTC")]
            if "FROM strategies" in query:
                return [(2, 1, 31, namespace, "BTC")]
            if "FROM bot_orders WHERE" in query:
                return [(101, 7, 31, "buy", "filled", "paper")]
            if "FROM bot_ledger WHERE" in query:
                return [(7, 31, "paper_initial_funding", 10, 0, None, 500),
                        (7, execution_market, "execute", -5, 0.00005, 101, 501)]
            if "FROM bot_portfolios" in query:
                return [(7, "BTC", portfolio_cash, 0.00005)]
            if "FROM finn_advice_decisions WHERE" in query:
                return [(900, 31, "consider", "run")]
            if "FROM finn_advice_trade_links" in query:
                return [(900, 101, 31)]
            if "FROM finn_trade_reviews" in query:
                return []
            if "FROM finn_v2_runs WHERE" in query:
                return [("run", "completed")]
            if "FROM finn_advice_decisions d" in query:
                return [(31, "consider", decided, completed, "completed", ordered)]
            raise AssertionError(query)

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    state = probe._snapshot(namespace, origin, 42, diagnose=True)
    assert state["exists"] is True and state["safe"] is expected_safe
    assert state["audit_categories"] == expected_failed
    assert state["buy_observation"]["choice_chronology"] is True
    assert state["buy_observation"]["execution_market_state"] == market_state


def test_cross_sha_recovery_reads_locked_origin(monkeypatch):
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            pass
        def fetchall(self):
            return [(probe._email(NAMESPACE), "user", False,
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
    assert probe._origin(NAMESPACE, "c" * 40, 42) == SHA


def test_spoofed_origin_or_owner_cannot_recover(monkeypatch):
    stored = {"qa_fixture": probe.MARKER, "qa_namespace": NAMESPACE,
              "qa_bound_owner": 42, "qa_release_sha": SHA}

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, *_):
            pass
        def fetchall(self):
            return [(probe._email(NAMESPACE), "user", False, stored)]

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    for changed in ({"qa_release_sha": "c" * 40},
                    {"qa_bound_owner": 7}, {"qa_namespace": "other"},
                    {"qa_fixture": "other"}):
        stored.update(changed)
        with pytest.raises(RuntimeError, match="advice_paper_fixture_unsafe"):
            probe._origin(NAMESPACE, "c" * 40, 42)
        stored.clear()
        stored.update({"qa_fixture": probe.MARKER, "qa_namespace": NAMESPACE,
                       "qa_bound_owner": 42, "qa_release_sha": SHA})


def test_unsafe_child_never_reaches_deletion(monkeypatch):
    class Conn:
        def rollback(self):
            pass
        def close(self):
            pass
    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    monkeypatch.setattr(probe, "_snapshot", lambda *a, **k: {
        "exists": True, "safe": False, "child": 99})
    with pytest.raises(RuntimeError, match="advice_paper_cleanup_failed"):
        probe._cleanup(NAMESPACE, SHA, 42)


def test_no_worker_or_shared_market_write_in_probe():
    from pathlib import Path
    source = Path(probe.__file__).read_text()
    assert "run_trading_bot_execution(" not in source
    assert "execute_manual_decision(" not in source
    assert "INSERT INTO market_data" not in source
    assert "UPDATE market_data" not in source
    assert "_guard_live_exchange()" in source
    assert "_guard_manual_exchange(live_attempts)" in source


def test_direct_manual_exchange_paths_are_blocked_and_restored():
    from backend.services.exchange_service import ExchangeService

    original_client = ExchangeService.__dict__["get_client"]
    original_order = ExchangeService.__dict__["create_order"]
    attempts = []
    with probe._guard_manual_exchange(attempts):
        for operation in (ExchangeService.get_client, ExchangeService.create_order):
            with pytest.raises(RuntimeError, match="advice_paper_fixture_unsafe"):
                asyncio.run(operation())
    assert attempts == [True, True]
    assert ExchangeService.__dict__["get_client"] is original_client
    assert ExchangeService.__dict__["create_order"] is original_order


def test_unsafe_preview_never_calls_paper_order(monkeypatch):
    from backend.infrastructure import database
    from backend.services import bot_service

    calls = []

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass

    class Service:
        def __init__(self, _session):
            pass
        async def get_paper_price_eur(self, *_):
            return {"quote_currency": "EUR", "price_eur": 100000,
                    "source_observed_at": datetime.now(timezone.utc).isoformat()}
        async def preview_manual_order(self, payload, _owner):
            calls.append(("preview", payload.side, payload.advice_decision_id))
            return {"ok": True, "blocked": False, "price_currency": "EUR",
                    "paper_preview_token": "signed-preview", "gross_eur": 11,
                    "is_live": False, "draft": {"paper_or_live": "paper"}}
        async def create_manual_order(self, *_):
            calls.append(("execute",))
            return {"status": "filled", "mode": "manual", "order_id": 1}

    monkeypatch.setattr(database, "async_session_factory", Session)
    monkeypatch.setattr(bot_service, "BotService", Service)
    with pytest.raises(RuntimeError, match="advice_paper_preview_failed"):
        asyncio.run(probe._paper_order(99, 7, 31, side="buy", quantity=0.00005,
                                       amount=5.0, advice_id="finn-advice-" + "a" * 32))
    assert calls == [("preview", "buy", "finn-advice-" + "a" * 32)]


@pytest.mark.parametrize("unsafe", ["live_preview", "live_draft", "live_bot",
                                    "wrong_market", "inactive_bot"])
def test_paper_order_rechecks_preview_and_bot_before_execution(monkeypatch, unsafe):
    from backend.infrastructure import database
    from backend.services import bot_service

    calls = []

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass

    class Repository:
        async def get_bot_config(self, owner, bot):
            calls.append(("bot_read", owner, bot))
            return {"is_live": unsafe == "live_bot", "mode": "manual",
                    "is_active": unsafe != "inactive_bot",
                    "market_id": 32 if unsafe == "wrong_market" else 31}

    class Service:
        def __init__(self, _session):
            self.repository = Repository()
        async def get_paper_price_eur(self, *_):
            return {"quote_currency": "EUR", "price_eur": 100000,
                    "source_observed_at": datetime.now(timezone.utc).isoformat()}
        async def preview_manual_order(self, *_):
            return {"ok": True, "blocked": False, "price_currency": "EUR",
                    "paper_preview_token": "signed-preview", "gross_eur": 5,
                    "quantity": 0.00005, "price": 100000,
                    "is_live": unsafe == "live_preview",
                    "draft": {"paper_or_live": "live" if unsafe == "live_draft" else "paper"}}
        async def create_manual_order(self, *_):
            calls.append(("execute",))
            return {"status": "filled", "mode": "manual", "order_id": 1}

    monkeypatch.setattr(database, "async_session_factory", Session)
    monkeypatch.setattr(bot_service, "BotService", Service)
    with pytest.raises(RuntimeError, match=("advice_paper_preview_failed"
                                            if unsafe in {"live_preview", "live_draft"}
                                            else "advice_paper_fixture_unsafe")):
        asyncio.run(probe._paper_order(99, 7, 31, side="buy", quantity=0.00005,
                                       amount=5.0))
    assert ("execute",) not in calls
    assert ("bot_read", 99, 7) in calls if unsafe not in {"live_preview", "live_draft"} else not calls


def test_cleanup_rechecks_bot_inactive_before_any_delete(monkeypatch):
    calls = []

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, query, *_):
            calls.append(query)
        def fetchone(self):
            return (99, "user", False, {"qa_fixture": probe.MARKER,
                    "qa_namespace": NAMESPACE, "qa_release_sha": SHA,
                    "qa_bound_owner": 42})
        def fetchall(self):
            return [(7, False, True)]

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass
        def close(self):
            pass
        def commit(self):
            raise AssertionError("Unsafe fixture must not commit")

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    monkeypatch.setattr(probe, "_snapshot", lambda *a, **k: {
        "exists": True, "safe": True, "child": 99, "bot": 7})
    with pytest.raises(RuntimeError, match="advice_paper_cleanup_failed"):
        probe._cleanup(NAMESPACE, SHA, 42)
    assert not any("DELETE FROM" in q for q in calls)


@pytest.mark.parametrize("owner_active,bot_live", [(True, False), (False, True)])
def test_deactivate_refuses_unsafe_owner_or_live_bot_without_update(
        monkeypatch, owner_active, bot_live):
    calls = []

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def execute(self, query, *_):
            calls.append(query)
        def fetchone(self):
            if len(calls) == 1:
                return (probe._email(NAMESPACE), "user", owner_active,
                        {"qa_fixture": probe.MARKER, "qa_namespace": NAMESPACE,
                         "qa_release_sha": SHA, "qa_bound_owner": 42})
            return (bot_live,)

    class Conn:
        def cursor(self):
            return Cursor()
        def rollback(self):
            calls.append("ROLLBACK")
        def close(self):
            pass
        def commit(self):
            calls.append("COMMIT")

    monkeypatch.setattr(probe.fixture, "_connection", Conn)
    with pytest.raises(RuntimeError, match="advice_paper_fixture_unsafe"):
        probe._deactivate(NAMESPACE, SHA, 42, 99, 7)
    assert not any(q.lstrip().startswith("UPDATE ") or q == "COMMIT" for q in calls)


def test_dispatch_separates_financial_run_and_read_only_recovery():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[4]
    workflow = (repo / ".github/workflows/finn-production-qa.yml").read_text()
    shell = (repo / "ops/qa/run_finn_production_qa.sh").read_text()
    runner = (repo / "backend/trading-tool-backend/backend/scripts/run_finn_production_qa.py").read_text()
    for profile in ("finn_advice_paper_result_journey",
                    "finn_advice_paper_result_fixture_audit",
                    "finn_advice_paper_result_fixture_cleanup"):
        assert profile in workflow and profile in shell and profile in runner
    assert 'export FINN_QA_ALLOW_ADVICE_PAPER_RESULT=0' in workflow
    assert 'export FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY=0' in workflow
    assert 'export FINN_QA_ALLOW_ADVICE_PAPER_RESULT=1' in workflow
    assert 'export FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY=1' in workflow
    assert '"finn_advice_paper_result_journey"' in runner
    assert '"finn_advice_paper_result_fixture_audit"' in runner
    assert '"finn_advice_paper_result_fixture_cleanup"' in runner


def test_trapped_live_attempt_quarantines_instead_of_cleanup(monkeypatch):
    from backend.scripts import probe_protected_closed_paper_review as review_fixture
    actions = []
    qty = iter((0.00005, 0.0))

    async def coach(_child):
        return "run-1", "completed", {"verifier_status": "passed", "mode": "READ",
                "advice_capture": {"market_id": 31}}

    async def choice(*_):
        return "finn-advice-" + "a" * 32

    async def paper(*_args, **kwargs):
        return {"order_id": 1 if kwargs["side"] == "buy" else 2}

    async def position(*_):
        return next(qty)

    async def review(*_):
        return probe.NOTE

    monkeypatch.setattr(probe, "_source", lambda: 31)
    monkeypatch.setattr(probe, "_seed", lambda *_: (99, 7))
    monkeypatch.setattr(probe, "_worker_invisible", lambda *_: True)
    monkeypatch.setattr(probe, "_coach", coach)
    monkeypatch.setattr(probe, "_choice", choice)
    monkeypatch.setattr(probe, "_paper_order", paper)
    monkeypatch.setattr(probe, "_position", position)
    monkeypatch.setattr(probe, "_review", review)
    monkeypatch.setattr(probe, "_verify_buy", lambda *_: None)
    monkeypatch.setattr(probe, "_deactivate", lambda *_: actions.append("deactivate"))
    monkeypatch.setattr(probe, "_cleanup", lambda *_: actions.append("cleanup"))
    monkeypatch.setattr(review_fixture, "_fixture_review_rollout", lambda *_: nullcontext())
    result = asyncio.run(probe._case(NAMESPACE, SHA, 42, ["trapped"]))
    assert result == {"result": "FAIL", "reason": "advice_paper_fixture_unsafe",
                      "failure_stage": "review"}
    assert actions == ["deactivate"]


@pytest.mark.parametrize("leaked", [False, True])
def test_other_pair_read_is_required_and_leak_quarantines(monkeypatch, leaked):
    from backend.scripts import probe_protected_closed_paper_review as review_fixture
    from backend.scripts import probe_protected_confirmed_lesson_pairs as lesson_fixture

    actions = []
    qty = iter((0.00005, 0.0))

    async def coach(_child):
        return "run-1", "completed", {"verifier_status": "passed", "mode": "READ",
                "advice_capture": {"market_id": 31}}

    async def choice(*_):
        return "finn-advice-" + "a" * 32

    async def paper(*_args, **kwargs):
        return {"order_id": 1 if kwargs["side"] == "buy" else 2}

    async def position(*_):
        return next(qty)

    async def review(*_):
        return probe.NOTE

    async def pair_turn(_child, pair):
        assert pair == "BTC/USDT"
        actions.append("pair_read")
        return {"status": "completed", "proposal": False, "execute_allowed": False,
                "personal_scope": {"asset": "BTC", "pair": pair, "market_scope": "exact"},
                "lesson_rows": [{"status": "completed", "data": {
                    "lessons": [probe.NOTE] if leaked else []}}],
                "text": probe.NOTE if leaked else "Geen gekoppelde tradeles."}

    monkeypatch.setattr(probe, "_source", lambda: 31)
    monkeypatch.setattr(probe, "_seed", lambda *_: (99, 7))
    monkeypatch.setattr(probe, "_worker_invisible", lambda *_: True)
    monkeypatch.setattr(probe, "_coach", coach)
    monkeypatch.setattr(probe, "_choice", choice)
    monkeypatch.setattr(probe, "_paper_order", paper)
    monkeypatch.setattr(probe, "_position", position)
    monkeypatch.setattr(probe, "_review", review)
    monkeypatch.setattr(probe, "_verify_buy", lambda *_: None)
    monkeypatch.setattr(probe, "_deactivate", lambda *_: actions.append("deactivate"))
    monkeypatch.setattr(probe, "_cleanup", lambda *_: actions.append("cleanup"))
    monkeypatch.setattr(review_fixture, "_fixture_review_rollout", lambda *_: nullcontext())
    monkeypatch.setattr(lesson_fixture, "_turn", pair_turn)

    result = asyncio.run(probe._case(NAMESPACE, SHA, 42, []))
    if leaked:
        assert result["reason"] == "advice_paper_pair_isolation_failed"
        assert actions == ["pair_read", "deactivate"]
    else:
        assert result["result"] == "PASS" and result["other_pair_isolated"]
        assert actions == ["pair_read", "deactivate", "cleanup"]
