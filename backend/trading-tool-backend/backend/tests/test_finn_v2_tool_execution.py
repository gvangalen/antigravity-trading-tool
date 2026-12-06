from types import SimpleNamespace
import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock
import pytest

from backend.services.asset_catalog_service import AssetCatalogService
from backend.services.finn_v2_freshness_service import FinnV2FreshnessService
from backend.services.finn_v2_tool_redaction_service import FinnV2ToolRedactionService
from backend.services.finn_v2_tool_execution_service import FinnV2ToolExecutionService
from backend.services import finn_v2_tool_execution_service as execution_module


def test_relation_cache_never_reuses_a_monday_plan_for_selected_friday_bot():
    state = {}
    service = FinnV2ToolExecutionService
    service._reset_relation_cache_for_selector({"asset": "BTC", "setup_id": 11}, state)
    state.update({"asset": "BTC", "setup": {"id": 11}, "strategy": {"id": 301}, "bot": {"id": 170}})
    service._reset_relation_cache_for_selector({"asset": "BTC", "setup_id": 12, "strategy_id": 311, "bot_id": 171}, state)
    assert not any(key in state for key in ("asset", "setup", "strategy", "bot"))
    state.update({"asset": "BTC", "setup": {"id": 12}, "strategy": {"id": 311}, "bot": {"id": 171}})
    service._reset_relation_cache_for_selector({"asset": "BTC", "setup_id": 12, "strategy_id": 311, "bot_id": 171}, state)
    assert state["setup"]["id"] == 12


def test_selected_bot_context_outranks_a_stale_workspace_setup():
    run = SimpleNamespace(
        workspace_hints_json={"setup_id": 11, "bot_id": 171},
        client_context_json={},
    )
    selected = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={}, tool_name="read_active_setup", run=run,
    )
    assert selected == {"bot_id": 171}
    explicit = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"setup_name": "Another saved plan"}, tool_name="read_active_setup", run=run,
    )
    assert explicit == {"setup_name": "Another saved plan"}


class _FakeRunRepo:
    async def get_by_id_for_user(self, *, run_id, user_id):
        return SimpleNamespace(
            id=run_id,
            user_id=user_id,
            status="planned",
            trace_id="trace-1",
            message="Vat mijn setup Resolver Gate Setup samen.",
            workspace_hints_json={},
            client_context_json={},
        )


class _FakeCallRepo:
    def __init__(self):
        self.rows = []

    async def create(self, **kwargs):
        row = SimpleNamespace(**kwargs)
        self.rows.append(row)
        return row

    async def update(self, row, **kwargs):
        for key, value in kwargs.items():
            setattr(row, key, value)
        return row


class _FailingUpdateCallRepo(_FakeCallRepo):
    async def update(self, row, **kwargs):
        raise RuntimeError("tool_call_flush_failed")


class _FakeTraceRepo:
    async def append_event(self, **kwargs):
        return kwargs


class _CollectingTraceRepo:
    def __init__(self):
        self.events = []

    async def append_event(self, **kwargs):
        self.events.append(kwargs)
        return kwargs


class _NestedTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self):
        self.sync_session = SimpleNamespace(is_active=True)
        self._transaction = SimpleNamespace(is_active=True)
        self.rollback_calls = 0
        self.commit_calls = 0

    def begin_nested(self):
        return _NestedTxn()

    def in_transaction(self):
        return True

    def get_transaction(self):
        return self._transaction

    async def rollback(self):
        self.rollback_calls += 1
        self.sync_session.is_active = True
        self._transaction.is_active = True

    async def commit(self):
        self.commit_calls += 1


@dataclass
class _ComplexSummary:
    symbol: str
    captured_at: datetime


def test_tool_execution_returns_feature_disabled_when_registry_off(monkeypatch):
    service = FinnV2ToolExecutionService(session=object())
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: False)

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={}))

    assert result.error_codes == ["tool_feature_disabled"]


def test_tool_execution_logs_successful_profile_call(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    service.profile_adapter.execute = lambda **_kwargs: asyncio.sleep(0, result={"data": {"ok": True}, "summary": {"title": "profile"}, "as_of": None})

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={}))

    assert result.success is True
    assert service.calls.rows[-1].status == "completed"


def test_tool_execution_preserves_source_as_of_for_responses_projection(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    captured = datetime.now(timezone.utc)

    async def dispatch(**_kwargs):
        return {"data": {"price": 100}, "summary": {"title": "market"},
                "as_of": captured, "source": "synthetic_market"}

    monkeypatch.setattr(service, "_dispatch_tool", dispatch)
    result = asyncio.run(service.execute_tool(
        run_id="run-1", user_id=7, tool_name="read_market_snapshot", selector={"asset": "BTC"},
    ))
    assert result.success is True
    assert result.as_of == captured
    assert result.freshness_status == "fresh"


def test_confirmed_lessons_disabled_is_unavailable_not_empty_success(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    service.review_adapter.confirmed_lessons = AsyncMock(side_effect=LookupError("trade_review_disabled"))

    result = asyncio.run(service.execute_tool(
        run_id="run-1", user_id=7, tool_name="read_confirmed_lessons", selector={},
    ))
    assert result.success is False
    assert result.availability == "unavailable"
    assert result.error_codes == ["trade_review_disabled"]


def test_tool_execution_preserves_initially_empty_shared_state(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)

    async def dispatch(**kwargs):
        kwargs["shared_state"].update({"asset": "BTC", "resolution_source": "selected_asset"})
        return {"data": {"symbol": "BTC"}, "summary": {"title": "asset"}, "as_of": None}

    monkeypatch.setattr(service, "_dispatch_tool", dispatch)
    shared_state = {}
    result = asyncio.run(service.execute_tool(
        run_id="run-1", user_id=7, tool_name="read_active_asset",
        selector={}, shared_state=shared_state,
    ))
    assert result.success is True
    assert shared_state == {"asset": "BTC", "resolution_source": "selected_asset"}


def test_active_asset_read_keeps_verified_symbol_when_saved_pairs_are_ambiguous():
    for symbol, reason in (
        ("BTC", "market_pair_ambiguous"),
        ("BTC", "market_pair_not_supported"),
        ("AAPL", "market_quote_not_supported"),
    ):
        service = FinnV2ToolExecutionService(session=_FakeSession())
        run = SimpleNamespace(workspace_hints_json={"symbol": symbol}, client_context_json={})
        service.resolver.resolve_asset = AsyncMock(return_value={
            "asset": symbol, "resolution_source": "workspace_state",
        })
        service._resolve_read_market_scope = AsyncMock(side_effect=LookupError(reason))
        service.asset_adapter.execute = AsyncMock(return_value={"data": {"symbol": symbol, "pair": None}})
        state = {}

        result = asyncio.run(service._dispatch_tool(
            tool_name="read_active_asset", user_id=7, selector={}, run=run, shared_state=state,
        ))

        assert result["data"] == {"symbol": symbol, "pair": None}
        service.asset_adapter.execute.assert_awaited_once_with(
            asset=symbol, resolution_source="workspace_state", market_id=None, quote_currency=None,
        )
        assert state["asset"] == symbol


def test_match_read_filters_workspace_asset_without_borrowing_its_pair(monkeypatch):
    seen = []

    class Context:
        def __init__(self, session):
            pass

            self.matches = self

        async def for_all_assets(self, user_id):
            seen.append(user_id)
            return {"symbol": "ALL", "as_of": None, "source_status": "per_asset",
                    "matches": [
                        {"setup_id": 1, "symbol": "ETH", "benchmark_score": 40},
                        {"setup_id": 2, "symbol": "BTC", "benchmark_score": None},
                    ]}

    monkeypatch.setattr(execution_module, "FinnSharedContextService", Context)
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service._resolve_read_market_scope = AsyncMock(return_value={"market_id": None, "quote_currency": None})
    result = asyncio.run(service._dispatch_tool(
        tool_name="read_setup_market_matches", user_id=7,
        selector={"asset": None}, run=SimpleNamespace(),
        shared_state={"asset": "ETH", "resolution_source": "selected_asset"},
    ))
    assert seen == [7]
    assert result["data"].symbol == "ETH"
    assert [row["setup_id"] for row in result["data"].matches] == [1]


def test_tool_execution_releases_primary_connection_around_durable_call_sessions(monkeypatch):
    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.persistence_session_factory = object()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "should_run_block3_shadow", lambda _user_id: False)

    events = []

    async def _create_tool_call(**_kwargs):
        events.append(("create", session.commit_calls))
        return SimpleNamespace(id=41), 41

    async def _complete_tool_call(**_kwargs):
        events.append(("complete", session.commit_calls))
        return SimpleNamespace(id=41), False

    service._create_tool_call = _create_tool_call
    service._complete_tool_call = _complete_tool_call
    service.profile_adapter.execute = lambda **_kwargs: asyncio.sleep(
        0,
        result={"data": {"ok": True}, "summary": {"title": "profile"}, "as_of": None},
    )

    result = asyncio.run(
        service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={})
    )

    assert result.success is True
    assert events == [("create", 1), ("complete", 2)]


def test_tool_execution_releases_connection_after_owner_scoped_selector_enrichment(monkeypatch):
    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.persistence_session_factory = object()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "should_run_block3_shadow", lambda _user_id: False)

    events = []

    async def _enrich(**_kwargs):
        events.append(("enrich", session.commit_calls))
        return {"setup_id": 8}

    async def _create_tool_call(**_kwargs):
        events.append(("create", session.commit_calls))
        return SimpleNamespace(id=42), 42

    async def _complete_tool_call(**_kwargs):
        events.append(("complete", session.commit_calls))
        return SimpleNamespace(id=42), False

    async def _dispatch_tool(**_kwargs):
        return {
            "data": {"setup_id": 8, "name": "Resolver Gate Setup"},
            "summary": {"setup_id": 8, "name": "Resolver Gate Setup"},
            "entity_type": "setup",
            "entity_id": 8,
            "as_of": None,
        }

    service.resolver.enrich_tool_selector_from_message = _enrich
    service._create_tool_call = _create_tool_call
    service._complete_tool_call = _complete_tool_call
    service._dispatch_tool = _dispatch_tool

    result = asyncio.run(
        service.execute_tool(
            run_id="run-1",
            user_id=7,
            tool_name="read_active_setup",
            selector={},
        )
    )

    assert result.success is True
    assert events == [("enrich", 0), ("create", 1), ("complete", 2)]


def test_tool_execution_dispatches_watchlist_adapter(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    service.asset_adapter.execute = lambda **_kwargs: asyncio.sleep(
        0,
        result={
            "data": {"asset": "ETH"},
            "summary": {"title": "active_asset", "symbol": "ETH"},
            "resolution_source": "selector",
            "entity_type": "asset",
            "entity_id": "ETH",
            "asset": "ETH",
            "as_of": None,
        },
    )
    service.watchlist_adapter.execute = lambda **_kwargs: asyncio.sleep(
        0,
        result={
            "data": {"target_asset": "ETH", "contains_target_asset": False, "symbols": []},
            "summary": {"target_asset": "ETH", "contains_target_asset": False, "symbol_count": 0},
            "resolution_source": "user_watchlist",
            "entity_type": "watchlist",
            "entity_id": "7",
            "asset": "ETH",
            "as_of": None,
        },
    )

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_watchlist", selector={"asset": "ETH"}))

    assert result.success is True
    assert result.result["target_asset"] == "ETH"
    assert result.result["contains_target_asset"] is False
    assert service.calls.rows[-1].tool_name == "read_watchlist"
    assert service.calls.rows[-1].status == "completed"


def test_setup_reads_use_the_workspace_setup_reference_without_overriding_selector_intent():
    run = SimpleNamespace(
        workspace_hints_json={"setup_id": 326},
        client_context_json={"setup_id": 999},
    )

    derived = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={}, tool_name="read_active_setup", run=run
    )
    explicit = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"setup_id": 777}, tool_name="read_active_setup", run=run
    )
    unrelated = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={}, tool_name="read_watchlist", run=run
    )
    explicit_strategy = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"strategy_id": 42}, tool_name="read_active_setup", run=run
    )
    explicit_bot = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"bot_name": "Safe Paper Bot"}, tool_name="read_active_setup", run=run
    )
    collection = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"asset": "BTC", "setup_collection_requested": True},
        tool_name="read_active_setup",
        run=run,
    )

    assert derived == {"setup_id": 326}
    assert explicit == {"setup_id": 777}
    assert unrelated == {}
    assert explicit_strategy == {"strategy_id": 42}
    assert explicit_bot == {"bot_name": "Safe Paper Bot"}
    assert collection == {"asset": "BTC", "setup_collection_requested": True}


def test_relation_ids_discard_stale_workspace_asset_for_canonical_reads():
    run = SimpleNamespace(
        workspace_hints_json={"asset": "BTC", "setup_id": 11},
        client_context_json={"asset": "BTC"},
    )

    strategy = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"asset": "BTC", "setup_id": 42, "strategy_id": 73},
        tool_name="read_linked_strategy",
        run=run,
    )
    bot = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"asset": "BTC", "bot_id": 91},
        tool_name="read_linked_bot",
        run=run,
    )
    asset = FinnV2ToolExecutionService._with_workspace_setup_reference(
        selector={"asset": "BTC", "strategy_id": 73},
        tool_name="read_active_asset",
        run=run,
    )

    assert strategy == {"setup_id": 42, "strategy_id": 73}
    assert bot == {"bot_id": 91}
    assert asset == {"strategy_id": 73}


def test_active_setup_read_resolves_the_single_owner_setup_without_a_workspace_asset(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    run = SimpleNamespace(workspace_hints_json={}, client_context_json={})
    service.resolver.resolve_setup = AsyncMock(
        return_value={
            "setup": {"id": 326, "name": "FINN DCA Flow", "symbol": "BTC"},
            "resolution_source": "single_user_setup",
        }
    )
    service.setup_adapter.execute = AsyncMock(return_value={"data": {"setup_id": 326}})

    result = asyncio.run(
        service._dispatch_tool(
            tool_name="read_active_setup",
            user_id=7,
            selector={},
            run=run,
            shared_state={},
        )
    )

    assert result == {"data": {"setup_id": 326}}
    service.resolver.resolve_setup.assert_awaited_once_with(user_id=7, selector={}, asset=None)
    service.setup_adapter.execute.assert_awaited_once_with(
        setup={"id": 326, "name": "FINN DCA Flow", "symbol": "BTC"},
        resolution_source="single_user_setup",
    )


def test_linked_strategy_collection_reads_every_owner_strategy_without_selecting_one():
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service._ensure_setup = AsyncMock(return_value={
        "setup": {"id": 42, "name": "BTC Breakout Full", "symbol": "BTC"},
        "resolution_source": "explicit_setup_name",
    })
    service.resolver.strategies.query_strategies = AsyncMock(return_value=[
        {"id": 71, "setup_id": 42, "user_id": 7, "name": "BTC Breakout Full Strategy", "base_amount": 250},
        {"id": 72, "setup_id": 42, "user_id": 7, "name": "BTC Breakout Variant", "base_amount": 130},
        {"id": 73, "setup_id": 42, "user_id": 8, "name": "Foreign Strategy", "base_amount": 999},
    ])
    result = asyncio.run(service._dispatch_tool(
        tool_name="read_linked_strategies", user_id=7, selector={"setup_name": "BTC Breakout Full"},
        run=SimpleNamespace(workspace_hints_json={}, client_context_json={}), shared_state={},
    ))
    assert result["data"].strategy_count == 2
    assert [item.name for item in result["data"].strategies] == [
        "BTC Breakout Full Strategy", "BTC Breakout Variant",
    ]
    assert result["data"].complete is True
    service.resolver.strategies.query_strategies.assert_awaited_once_with(7, {"setup_id": 42})


def test_setup_inventory_carries_owner_scoped_strategy_and_bot_relationships_for_comparison():
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.resolver.setups.get_user_setups = AsyncMock(return_value=[
        {"id": 41, "name": "ETH DCA", "symbol": "ETH", "timeframe": "1D"},
        {"id": 42, "name": "ETH Trade", "symbol": "ETH", "timeframe": "4H"},
    ])
    service.resolver.strategies.query_strategies = AsyncMock(return_value=[
        {"id": 71, "setup_id": 41, "user_id": 7, "name": "ETH DCA Strategy"},
        {"id": 72, "setup_id": 42, "user_id": 7, "name": "ETH Trade Strategy"},
        {"id": 73, "setup_id": 42, "user_id": 8, "name": "Foreign Strategy"},
    ])
    service.resolver.bots.get_bot_configs = AsyncMock(return_value=[
        {"id": 91, "strategy_id": 71, "name": "ETH Paper", "mode": "manual", "is_live": False},
        {"id": 92, "strategy_id": 73, "name": "Foreign Bot", "mode": "auto", "is_live": True},
    ])

    result = asyncio.run(service._dispatch_tool(
        tool_name="read_saved_setup_inventory", user_id=7, selector={"asset": "ETH"},
        run=SimpleNamespace(workspace_hints_json={}, client_context_json={}), shared_state={},
    ))

    rows = {row["name"]: row for row in result["data"].setups}
    assert rows["ETH DCA"]["linked_strategies"] == [
        {"strategy_id": 71, "name": "ETH DCA Strategy"},
    ]
    assert rows["ETH DCA"]["linked_bots"] == [
        {"bot_id": 91, "name": "ETH Paper", "strategy_id": 71,
         "mode": "manual", "is_live": False},
    ]
    assert rows["ETH Trade"]["linked_strategies"] == [
        {"strategy_id": 72, "name": "ETH Trade Strategy"},
    ]
    assert rows["ETH Trade"]["linked_bots"] == []
    service.resolver.strategies.query_strategies.assert_awaited_once_with(7, {})


def test_setup_inventory_pair_selector_reads_base_asset_without_hiding_other_pairs():
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.resolver.setups.get_user_setups = AsyncMock(return_value=[
        {"id": 41, "name": "BTC EUR", "symbol": "BTC", "market_id": 1,
         "quote_currency": "EUR", "timeframe": "4H"},
        {"id": 42, "name": "BTC USDT", "symbol": "BTC", "market_id": 2,
         "quote_currency": "USDT", "timeframe": "4H"},
        {"id": 43, "name": "SPY", "symbol": "SPY", "timeframe": "1D"},
    ])
    service.resolver.strategies.query_strategies = AsyncMock(return_value=[])

    result = asyncio.run(service._dispatch_tool(
        tool_name="read_saved_setup_inventory", user_id=7,
        selector={"asset": "BTC/EUR"},
        run=SimpleNamespace(workspace_hints_json={}, client_context_json={}),
        shared_state={},
    ))

    assert result["data"].asset_filter == "BTC"
    assert {row["name"] for row in result["data"].setups} == {"BTC EUR", "BTC USDT"}
    assert result["data"].complete is True


def test_setup_inventory_rejects_non_crypto_pair_selector_before_owner_read():
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.resolver.setups.get_user_setups = AsyncMock()

    with pytest.raises(LookupError, match="market_quote_not_supported"):
        asyncio.run(service._dispatch_tool(
            tool_name="read_saved_setup_inventory", user_id=7,
            selector={"asset": "SPY/EUR"},
            run=SimpleNamespace(workspace_hints_json={}, client_context_json={}),
            shared_state={},
        ))
    service.resolver.setups.get_user_setups.assert_not_awaited()


def test_tool_redaction_service_serializes_nested_objects():
    service = FinnV2ToolRedactionService()

    payload = service.redact_result_summary(
        {
            "snapshot": _ComplexSummary(symbol="BTC", captured_at=datetime(2026, 8, 18, 10, 30, tzinfo=timezone.utc)),
            "items": [_ComplexSummary(symbol="AAPL", captured_at=datetime(2026, 8, 18, 11, 0, tzinfo=timezone.utc))],
        }
    )

    assert payload["snapshot"]["symbol"] == "BTC"
    assert payload["snapshot"]["captured_at"] == "2026-08-18T10:30:00+00:00"
    assert payload["items"][0]["symbol"] == "AAPL"


def test_complete_tool_call_uses_captured_id_when_update_fails(monkeypatch):
    service = FinnV2ToolExecutionService(session=_FakeSession())
    service.calls = _FailingUpdateCallRepo()

    result, rolled_back = asyncio.run(
        service._complete_tool_call(
            tool_call=SimpleNamespace(id=77),
            tool_call_id=77,
            result=SimpleNamespace(
                tool_name="read_profile",
                status="completed",
                success=True,
                resolution_source=None,
                freshness_status="fresh",
                result_summary={"ok": True},
                error_codes=[],
            ),
            duration_ms=5,
            run_id="run-1",
            user_id=7,
            trace_id="trace-1",
        )
    )

    assert result is None
    assert rolled_back is True


def test_state_pipeline_rolls_back_before_failure_trace():
    class _Session:
        def __init__(self):
            self.rollback_calls = 0

        async def rollback(self):
            self.rollback_calls += 1

    class _TraceRepo:
        def __init__(self):
            self.events = []

        async def append_event(self, **kwargs):
            self.events.append(kwargs)
            return kwargs

    service = FinnV2ToolExecutionService(session=_Session())
    service.runs = _FakeRunRepo()
    service.traces = _TraceRepo()

    async def _explode(**_kwargs):
        raise TypeError("Object of type datetime is not JSON serializable")

    service.snapshots.assemble_for_run = _explode

    snapshot, validation = asyncio.run(service.run_state_pipeline(run_id="run-1", user_id=7))

    assert snapshot is None
    assert validation is None
    assert service.session.rollback_calls == 1
    assert [event["event_type"] for event in service.traces.events] == [
        "state_assembly_started",
        "state_assembly_failed",
    ]


def test_asset_catalog_fallback_rolls_back_failed_session():
    service = AssetCatalogService(AsyncMock())

    class _Repo:
        async def get_assets(self, _symbols):
            raise RuntimeError("extended read failed")

    service.repository = _Repo()

    result = asyncio.run(service.get_assets(["BTC"]))

    service.session.rollback.assert_awaited_once()
    assert result["BTC"]["symbol"] == "BTC"


def test_freshness_service_accepts_date_values_for_daily_tools():
    service = FinnV2FreshnessService()

    freshness = service.freshness_for("read_asset_scores", datetime.now(timezone.utc).date())

    assert freshness == "fresh"


def test_tool_execution_rolls_back_failed_session_before_tool_call_completion(monkeypatch):
    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)

    async def _explode(**_kwargs):
        session.sync_session.is_active = False
        session.get_transaction().is_active = False
        raise RuntimeError("db_read_failed")

    service.profile_adapter.execute = _explode

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={}))

    assert result.success is False
    assert result.error_codes == ["tool_internal_error"]
    assert session.rollback_calls == 1


def test_tool_timeout_rolls_back_before_evidence_reuses_session(monkeypatch):
    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    service.evidence.ingest_tool_result = AsyncMock(side_effect=AssertionError("timeout must skip evidence ingestion"))
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "should_run_block3_shadow", lambda _user_id: True)

    async def _hang(**_kwargs):
        await asyncio.sleep(0.01)

    service.profile_adapter.execute = _hang

    result = asyncio.run(
        service.execute_tool(
            run_id="run-1",
            user_id=7,
            tool_name="read_profile",
            selector={},
            timeout_seconds=0.001,
        )
    )

    assert result.success is False
    assert result.error_codes == ["tool_timeout"]
    assert session.rollback_calls == 1
    assert service.evidence.ingest_tool_result.await_count == 0


def test_tool_execution_rolls_back_poisoned_session_before_next_tool_call(monkeypatch):
    session = _FakeSession()
    session.sync_session.is_active = False
    session.get_transaction().is_active = False
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.calls = _FakeCallRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    service.profile_adapter.execute = lambda **_kwargs: asyncio.sleep(
        0,
        result={"data": {"ok": True}, "summary": {"title": "profile"}, "as_of": None},
    )

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={}))

    assert result.success is True
    assert session.rollback_calls == 1
    assert service.calls.rows[-1].status == "completed"


def test_evidence_ingestion_rolls_back_poisoned_session(monkeypatch):
    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.traces = _FakeTraceRepo()
    monkeypatch.setattr(service.flags, "should_run_block3_shadow", lambda _user_id: True)

    async def _explode(**_kwargs):
        session.sync_session.is_active = False
        session.get_transaction().is_active = False
        raise RuntimeError("artifact_flush_failed")

    service.evidence.ingest_tool_result = _explode

    result = SimpleNamespace(
        tool_name="read_profile",
        status="completed",
        success=True,
        selector={},
        result={"ok": True},
        result_summary={"title": "profile"},
        resolution_source=None,
        freshness_status="fresh",
        error_codes=[],
        source="internal",
        schema_name="read_profile",
        schema_version="2026-08-17.block2",
        availability="available",
        entity_type="profile",
        entity_id=None,
        asset=None,
        tool_call_id=12,
    )

    asyncio.run(service._ingest_evidence(run_id="run-1", user_id=7, trace_id="trace-1", result=result))

    assert session.rollback_calls == 1


def test_tool_execution_skips_evidence_ingestion_after_tool_call_completion_rollback(monkeypatch):
    class _PoisoningUpdateCallRepo(_FakeCallRepo):
        def __init__(self, session):
            super().__init__()
            self.session = session

        async def update(self, row, **kwargs):
            self.session.sync_session.is_active = False
            self.session.get_transaction().is_active = False
            raise RuntimeError("tool_call_flush_failed")

    session = _FakeSession()
    service = FinnV2ToolExecutionService(session=session)
    service.runs = _FakeRunRepo()
    service.calls = _PoisoningUpdateCallRepo(session)
    service.traces = _CollectingTraceRepo()
    service.evidence.ingest_tool_result = AsyncMock(side_effect=AssertionError("evidence ingestion should be skipped"))
    monkeypatch.setattr(service.flags, "is_tool_registry_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_registry_readonly", lambda: True)
    monkeypatch.setattr(service.flags, "is_tool_call_logging_enabled", lambda: True)
    monkeypatch.setattr(service.flags, "should_run_block3_shadow", lambda _user_id: True)
    service.profile_adapter.execute = lambda **_kwargs: asyncio.sleep(
        0,
        result={"data": {"ok": True}, "summary": {"title": "profile"}, "as_of": None},
    )

    result = asyncio.run(service.execute_tool(run_id="run-1", user_id=7, tool_name="read_profile", selector={}))

    assert result.success is True
    assert session.rollback_calls == 1
    assert service.evidence.ingest_tool_result.await_count == 0
    assert service.traces.events == []
