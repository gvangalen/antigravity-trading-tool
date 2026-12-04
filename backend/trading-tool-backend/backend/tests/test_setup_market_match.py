import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.domain.setup_market_match import match_setup, match_setup_from_daily_scores, rank_matches
from backend.services.setup_market_match_service import SetupMarketMatchService
from backend.services.finn_v2_responses_tool_catalog import FinnResponsesToolCatalog
from backend.services import finn_v2_tool_execution_service as execution_module
from backend.engine.decision_engine import decide_amount
from backend.services import setup_market_match_sync
from backend.services.report_service import ReportService
from backend.services.finn_v2_tool_adapters.setup_tool_adapter import SetupToolAdapter
from backend.services.finn_v2_tool_adapters.setup_inventory_tool_adapter import SetupInventoryToolAdapter
from backend.services.finn_v2_tool_adapters.market_tool_adapter import MarketToolAdapter


def setup(setup_id, symbol="BTC", **conditions):
    return {"id": setup_id, "name": f"Setup {setup_id}", "symbol": symbol,
            "timeframe": "4H", "setup_type": "trade", **conditions}


def test_legacy_report_metadata_cannot_restore_retired_setup_score():
    service = ReportService(SimpleNamespace())
    old = {
        "setup_score": 88,
        "best_setup": {"name": "Old AI pick", "score": 88},
        "top_setups": [{"name": "Old AI pick", "score": 88}],
        "meta_json": {"setup_score": 88, "best_setup": {"name": "Old AI pick"},
                      "top_setups": [{"name": "Old AI pick"}]},
    }
    marked = service._mark_daily_setup_semantics(old)
    mobile = service.format_report_for_mobile(marked)
    assert marked["setup_score"] is None
    assert mobile["kpi_metrics"]["setup_score"] is None
    assert mobile["best_setup"] is None
    assert mobile["top_setups"] == []


def test_rank_only_marks_a_matching_setup_as_best():
    scores = {"macro": 50, "technical": 75, "market": 70}
    rows = rank_matches([
        setup(1, min_benchmark_score=80),
        setup(2, min_benchmark_score=60, max_benchmark_score=70),
    ], scores)
    assert [row["setup_id"] for row in rows] == [2, 1]
    assert rows[0]["status"] == "matches"
    assert rows[0]["is_best"] is True
    assert rows[1]["status"] == "outside_conditions"
    assert rows[1]["is_active"] is False


def test_preset_uses_combined_benchmark_not_market_component_alone():
    pressure = setup(1, min_benchmark_score=26, max_benchmark_score=45)
    matching = match_setup(pressure, {"market": 50, "macro": 20, "technical": 50})
    outside = match_setup(pressure, {"market": 33, "macro": 80, "technical": 80})
    assert matching["components"]["benchmark"]["score"] == 40
    assert matching["status"] == "matches"
    assert outside["components"]["benchmark"]["score"] > 45
    assert outside["status"] == "outside_conditions"


def test_weakest_setup_is_not_automatically_active():
    rows = rank_matches([setup(1, min_benchmark_score=90), setup(2, min_macro_score=90)],
                        {"macro": 20, "technical": 50, "market": 20})
    assert all(row["is_best"] is False and row["is_active"] is False for row in rows)


def test_a_valid_boundary_is_not_displayed_as_zero_percent_match():
    matched = match_setup(setup(1, min_benchmark_score=40, max_benchmark_score=60),
                          {"macro": 40, "technical": 40, "market": 40})
    outside = match_setup(setup(2, min_benchmark_score=40, max_benchmark_score=60),
                          {"macro": 39.4, "technical": 39.4, "market": 39.4})
    assert matched["status"] == "matches" and matched["score"] == 60
    assert outside["status"] == "outside_conditions" and outside["score"] <= 59


@pytest.mark.parametrize("boundary", [25, 45, 60, 75])
def test_decimal_benchmark_uses_the_same_rounded_band_as_the_visible_score(boundary):
    lower = setup(1, min_benchmark_score=0, max_benchmark_score=boundary)
    upper = setup(2, min_benchmark_score=boundary + 1, max_benchmark_score=100)
    for measured, displayed, expected in (
        (boundary + 0.4, boundary, 1),
        (boundary + 0.5, boundary + 1, 2),
        (boundary + 0.9, boundary + 1, 2),
    ):
        scores = {"macro": measured, "technical": measured, "market": measured}
        rows = rank_matches([lower, upper], scores)
        assert sum(item["status"] == "matches" for item in rows) == 1
        assert next(item for item in rows if item["is_best"])["setup_id"] == expected
        assert all(item["components"]["benchmark"]["score"] == displayed for item in rows)


def test_missing_data_and_unconfigured_conditions_have_no_match_score():
    configured = setup(1, min_benchmark_score=40)
    assert match_setup(configured, None)["status"] == "insufficient_data"
    assert match_setup(configured, None)["conditions"]["benchmark"] == {
        "minimum": 40.0, "maximum": None,
    }
    assert match_setup(configured, {"macro": 50, "technical": None, "market": 60})["score"] is None
    assert match_setup(setup(2), {"macro": 50, "technical": 50, "market": 50})["status"] == "unconfigured"


def test_finn_setup_reads_preserve_boundaries_without_selecting_a_strategy():
    async def run():
        saved = setup(9, min_benchmark_score=20, max_benchmark_score=60,
                      min_macro_score=30, max_macro_score=70,
                      min_technical_score=40, max_technical_score=80)
        active = (await SetupToolAdapter().execute(
            setup=saved, resolution_source="explicit_name",
        ))["data"]
        listed = (await SetupInventoryToolAdapter().execute(setups=[saved]))["data"].setups[0]
        assert (active.min_benchmark_score, active.max_benchmark_score) == (20, 60)
        assert (active.min_macro_score, active.max_macro_score) == (30, 70)
        assert (active.min_technical_score, active.max_technical_score) == (40, 80)
        assert listed["min_benchmark_score"] == 20
        assert listed["max_technical_score"] == 80

    asyncio.run(run())


def test_finn_current_score_read_matches_analyse_and_market_snapshot_has_no_score():
    async def run():
        today = date.today()
        row = {"report_date": today, "macro_score": None,
               "technical_score": None, "market_score": 100}
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: row))))
        service = SetupMarketMatchService(session)
        service._source_is_fresh = AsyncMock(return_value=True)
        result = await service.for_asset(7, "BTC", setups=[setup(9, min_benchmark_score=20)])
        assert result["reported_scores"]["market_score"] == 100
        assert result["benchmark_score"] is None
        assert result["matches"][0]["conditions"]["benchmark"]["minimum"] == 20

        adapter = MarketToolAdapter(SimpleNamespace())
        adapter.repository.get_latest_quoted_snapshot = AsyncMock(return_value=SimpleNamespace(
            symbol="BTC", price=100000, change_24h=1, volume=100,
            timestamp=datetime.now(timezone.utc),
            source_observed_at=datetime.now(timezone.utc),
            quote_currency="USDT", price_provider="binance",
        ))
        market = await adapter.execute(asset="BTC", user_id=7)
        assert "saved_market_score" not in market["data"].dict()
        assert market["source"] == "market_data"

        adapter.repository.get_latest_quoted_snapshot = AsyncMock(return_value=None)
        with pytest.raises(LookupError, match="source_unavailable"):
            await adapter.execute(asset="BTC", user_id=7)

    asyncio.run(run())


def test_finn_current_score_read_hides_stale_component_but_retains_source_status():
    async def run():
        today = date.today()
        row = {"report_date": today, "macro_score": None,
               "technical_score": None, "market_score": 30}
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: row))))
        service = SetupMarketMatchService(session)
        service._source_is_fresh = AsyncMock(return_value=False)
        result = await service.for_asset(7, "ETH", setups=[setup(9, symbol="ETH")])
        assert result["reported_scores"]["market_score"] is None
        assert result["component_source_status"]["market_score"] == "stale_source"
        assert result["benchmark_score"] is None
        assert result["matches"][0]["reported_scores"]["market_score"] is None

    asyncio.run(run())


def test_recent_price_reading_can_need_score_rebuild_without_being_stale():
    async def run():
        now = datetime.now(timezone.utc)
        observed = now - timedelta(minutes=4)
        row = {
            "report_date": date.today(), "market_score": 30,
            "macro_score": None, "technical_score": None,
            "calculated_at": now - timedelta(minutes=5),
            "indicator_evidence": {"market": {"price": {
                "value": 100, "source_observed_at": (now - timedelta(hours=1)).isoformat(),
                "rule_origin": "system_template",
            }}},
        }
        session = SimpleNamespace(execute=AsyncMock(side_effect=[
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {"ai_preferences": None})),
            SimpleNamespace(fetchall=lambda: []),
            SimpleNamespace(fetchall=lambda: []),
            SimpleNamespace(fetchall=lambda: []),
            SimpleNamespace(fetchall=lambda: []),
            SimpleNamespace(fetchall=lambda: [("price", now - timedelta(hours=2))]),
            SimpleNamespace(fetchall=lambda: [("price", 101, observed)]),
        ]))
        service = SetupMarketMatchService(session, daily_rows={"ETH": row})
        result = await service.for_asset(7, "ETH", setups=[])
        assert result["reported_scores"]["market_score"] is None
        assert result["component_source_status"]["market_score"] == "score_rebuild_pending"
        assert "recalculate" in result["component_status_explanation"]["market_score"]
        assert result["component_indicator_source_status"]["market"]["price"] == "fresh"
        assert result["component_source_observed_at"]["market"]["price"] == observed.isoformat()
        assert result["benchmark_score"] is None

    asyncio.run(run())


def test_exact_pair_24_hour_score_waits_for_latest_quote():
    async def run():
        now = datetime.now(timezone.utc).replace(microsecond=0)
        observed = now - timedelta(minutes=8)
        current = now - timedelta(minutes=1)
        class Result:
            def __init__(self, rows):
                self.rows = rows
            def fetchall(self):
                return self.rows
            def first(self):
                return self.rows[0] if self.rows else None
            def all(self):
                return self.rows
        session = SimpleNamespace(execute=AsyncMock(side_effect=[
            Result([("change_24h", now - timedelta(hours=1))]),
            Result([("change_24h", 14.5, observed)]),
            Result([(SimpleNamespace(id=1, symbol="BTC", price=100000,
                                     quote_currency="EUR", price_provider="binance",
                                     source_observed_at=current, timestamp=current,
                                     change_24h=0.02), "BTC", "EUR")]),
        ]))
        source = {"calculated_at": now - timedelta(minutes=2),
                  "indicator_evidence": {"market": {"change_24h": {
                      "value": 14.5, "source_observed_at": observed.isoformat(),
                      "rule_origin": "system_template", "score": 50,
                  }}}}
        diagnostics = {}
        fresh = await SetupMarketMatchService(session)._source_is_fresh(
            7, "BTC", "market", source, diagnostics=diagnostics, market_id=43)
        assert fresh is False
        assert diagnostics["market_score"] == "score_rebuild_pending"
        assert diagnostics["market_verified_indicators"] == []
    asyncio.run(run())


def test_setup_fit_uses_current_benchmark_weights_but_preserves_hard_conditions():
    conditions = setup(1, min_benchmark_score=55, max_benchmark_score=60)
    scores = {"macro": 50, "technical": 50, "market": 80}
    weights = {"macro_score": 0.8, "market_score": 0.2, "technical_score": 0.0}
    weighted = match_setup(conditions, scores, weights)
    equal = match_setup(conditions, scores)
    assert weighted["components"]["benchmark"]["score"] == 56
    assert equal["components"]["benchmark"]["score"] == 60
    assert weighted["score"] != equal["score"]
    assert weighted["status"] == "matches"
    outside = match_setup(conditions, {**scores, "macro": 20}, weights)
    assert outside["status"] == "outside_conditions"
    assert outside["is_active"] is False


def test_total_benchmark_is_distinct_from_setup_fit():
    async def run():
        pref = {"ai_preferences": {"intelligence_weights": {
            "market": 0.2, "macro": 0.8, "technical": 0.0}}}
        daily = {"report_date": date.today(), "macro_score": 50,
                 "technical_score": 50, "market_score": 80}
        session = SimpleNamespace(execute=AsyncMock(side_effect=[
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: pref)),
            SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: daily)),
        ]))
        service = SetupMarketMatchService(session)
        service._source_is_fresh = AsyncMock(return_value=True)
        assessment = await service.for_asset(7, "BTC", setups=[
            setup(1, min_macro_score=40, max_macro_score=60,
                  min_benchmark_score=40, max_benchmark_score=80)])
        assert assessment["benchmark_score"] == 56.0
        assert assessment["matches"][0]["score"] == 92
        assert assessment["matches"][0]["benchmark_weights"]["macro_score"] == 0.8

    asyncio.run(run())


def test_batch_reader_accepts_previous_day_score_with_fresh_sources():
    async def run():
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: {"ai_preferences": None}),
        )))
        service = SetupMarketMatchService(session, daily_rows={
            "BTC": {"report_date": date.today() - timedelta(days=1),
                    "macro_score": 70, "technical_score": 70, "market_score": 70},
        })
        service._source_is_fresh = AsyncMock(return_value=True)
        result = await service.for_asset(7, "BTC", setups=[setup(1, min_benchmark_score=60)])
        assert result["source_status"] == "available"
        assert result["benchmark_score"] == 70
        assert result["matches"][0]["status"] == "matches"
        assert service._source_is_fresh.await_count == 3

    asyncio.run(run())


def test_partial_benchmark_uses_only_verified_indicators_without_enabling_setup_match():
    async def run():
        now = datetime.now(timezone.utc)
        evidence = {
            "macro": {
                "dxy": {"score": 20, "weight": 1},
                "sp500": {"score": 50, "weight": 1},
            }
        }
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: {"ai_preferences": None}),
        )))
        service = SetupMarketMatchService(session, daily_rows={
            "BTC": {"report_date": date.today(), "macro_score": None,
                    "market_score": 60, "technical_score": 40,
                    "calculated_at": now, "indicator_evidence": evidence},
        })

        async def source(_owner, _symbol, category, _row, _moments, diagnostics, **_kwargs):
            diagnostics[f"{category}_configured_indicators"] = (
                ["dxy", "sp500", "us02y", "us10y"] if category == "macro" else [category])
            diagnostics[f"{category}_verified_indicators"] = (
                ["dxy", "sp500"] if category == "macro" else [category])
            return category != "macro"

        service._source_is_fresh = source
        result = await service.for_asset(7, "BTC", setups=[setup(1, min_benchmark_score=35)])
        assert result["benchmark_score"] is None
        assert result["indicative_component_scores"] == {"market": 60, "macro": 35, "technical": 40}
        assert result["indicative_benchmark_score"] == 45.0
        assert result["missing_indicators"]["macro"] == ["us02y", "us10y"]
        assert result["matches"][0]["status"] == "insufficient_data"

    asyncio.run(run())


def test_new_asset_shows_partial_score_when_missing_category_has_no_saved_evidence():
    async def run():
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: {"ai_preferences": None}),
        )))
        service = SetupMarketMatchService(session, daily_rows={
            "AAPL": {"report_date": date.today(), "macro_score": None,
                     "market_score": 60, "technical_score": 40,
                     "calculated_at": datetime.now(timezone.utc),
                     "indicator_evidence": {}},
        })

        async def source(_owner, _symbol, category, _row, _moments, diagnostics, **_kwargs):
            diagnostics[f"{category}_configured_indicators"] = (
                ["dxy", "sp500"] if category == "macro" else [category])
            diagnostics[f"{category}_verified_indicators"] = (
                [] if category == "macro" else [category])
            return category != "macro"

        service._source_is_fresh = source
        result = await service.for_asset(7, "AAPL", setups=[])
        assert result["benchmark_score"] is None
        assert result["indicative_benchmark_score"] is not None
        assert result["indicative_component_scores"] == {"market": 60, "technical": 40}
        assert result["missing_indicators"]["macro"] == ["dxy", "sp500"]

    asyncio.run(run())


def test_empty_new_day_row_does_not_hide_fresh_prior_score():
    async def run():
        complete = {
            "report_date": date(2026, 11, 6), "macro_score": 20,
            "technical_score": 40, "market_score": 30,
            "indicator_evidence": {},
        }
        queries = []

        async def execute(query, params):
            queries.append((str(query), params))
            if "ai_preferences" in str(query):
                return SimpleNamespace(mappings=lambda: SimpleNamespace(
                    first=lambda: {"ai_preferences": None}))
            # A new 7 November row exists with null components. PostgreSQL
            # returns the older complete row first under this ordering.
            assert "macro_score IS NOT NULL OR technical_score IS NOT NULL" in str(query)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: complete))

        service = SetupMarketMatchService(SimpleNamespace(execute=execute))
        service._source_is_fresh = AsyncMock(return_value=True)
        result = await service.for_asset(
            7, "BTC", setups=[setup(1, min_benchmark_score=20)], market_id=None,
        )
        assert result["as_of"] == date(2026, 11, 6)
        assert result["reported_scores"] == {
            "macro_score": 20, "technical_score": 40, "market_score": 30,
        }
        assert result["benchmark_score"] is not None
        service._source_is_fresh = AsyncMock(return_value=False)
        stale = await service.for_asset(7, "BTC", setups=[], market_id=None)
        assert stale["benchmark_score"] is None
        assert stale["source_status"] == "stale_sources"

    asyncio.run(run())


def test_new_partial_score_row_remains_newest_for_indicator_diagnostics():
    async def run():
        partial = {
            "report_date": date(2026, 11, 7), "macro_score": None,
            "technical_score": None, "market_score": 30,
        }

        async def execute(query, params):
            if "ai_preferences" in str(query):
                return SimpleNamespace(mappings=lambda: SimpleNamespace(
                    first=lambda: {"ai_preferences": None}))
            assert "macro_score IS NOT NULL OR technical_score IS NOT NULL" in str(query)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: partial))

        service = SetupMarketMatchService(SimpleNamespace(execute=execute))
        service._source_is_fresh = AsyncMock(return_value=True)
        result = await service.for_asset(7, "BTC", setups=[])
        assert result["as_of"] == date(2026, 11, 7)
        assert result["reported_scores"]["market_score"] == 30
        assert result["benchmark_score"] is None

    asyncio.run(run())


def test_batch_reader_rejects_previous_day_score_with_stale_sources():
    async def run():
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: {"ai_preferences": None}),
        )))
        service = SetupMarketMatchService(session, daily_rows={
            "BTC": {"report_date": date.today() - timedelta(days=1),
                    "macro_score": 70, "technical_score": 70, "market_score": 70},
        })
        service._source_is_fresh = AsyncMock(return_value=False)
        result = await service.for_asset(7, "BTC", setups=[setup(1, min_benchmark_score=60)])
        assert result["benchmark_score"] is None
        assert result["matches"][0]["status"] == "insufficient_data"

    asyncio.run(run())


def test_bot_and_report_score_adapter_requires_fresh_complete_sources():
    conditions = setup(9, min_benchmark_score=40, max_benchmark_score=80)
    values = {"market": 70, "macro": 50, "technical": 60,
              "_source_available": {"market_score": True, "macro_score": True,
                                    "technical_score": True}}
    weights = {"market_score": 0.5, "macro_score": 0.25, "technical_score": 0.25}
    measured = match_setup_from_daily_scores(conditions, values, weights)
    assert measured["status"] == "matches"
    assert measured["score"] is not None
    stale = match_setup_from_daily_scores(conditions, {
        **values, "_source_available": {**values["_source_available"], "market_score": False},
    }, weights)
    assert stale["status"] == "insufficient_data"
    assert stale["score"] is None


def test_sync_report_adapter_uses_same_owner_scoped_match_and_weights(monkeypatch):
    class Connection:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            assert params[0] == 7
            if "FROM users" in sql:
                self.row = ({"intelligence_weights": {
                    "macro": 0.8, "market": 0.2, "technical": 0}},)
            elif "FROM daily_scores" in sql:
                assert params == (7, "BTC")
                self.row = (date.today(), 50, 50, 80)
            elif "FROM setups" in sql:
                assert params == (7, "BTC")
                self.rows = [tuple(setup(1, min_macro_score=40, max_macro_score=60,
                                         min_benchmark_score=40, max_benchmark_score=80).get(key)
                                   for key in setup_market_match_sync.SETUP_COLUMNS)]
            else:
                raise AssertionError(sql)

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    monkeypatch.setattr(setup_market_match_sync, "_fresh", lambda *_: True)
    result = setup_market_match_sync.current_setup_market_assessment(Connection(), 7, "BTC")
    assert result["benchmark_score"] == 56
    assert result["matches"][0]["score"] == 92
    assert result["matches"][0]["is_best"] is True


def test_historical_ai_setup_score_is_not_served_as_current_match():
    old = ReportService._mark_daily_setup_semantics({
        "setup_score": 91, "best_setup": {"name": "Old AI choice"},
        "top_setups": [{"name": "Old AI choice", "score": 91}],
        "setup_validation": "De actieve setup matcht vandaag met 91.",
    })
    assert old["setup_score"] is None
    assert old["best_setup"] is None
    assert "geen geverifieerde Score 2.0-setupmatch" in old["setup_validation"]
    current = ReportService._mark_daily_setup_semantics({
        "setup_score": 76, "top_setups": [{
            "name": "Saved setup", "score": 76,
            "score_semantics": "benchmark_setup_match_v1",
        }],
        "setup_validation": "Een bevestigde actuele setupmatch van 76.",
    })
    assert current["setup_score"] == 76
    assert current["setup_score_semantics"] == "benchmark_setup_match_v1"
    assert current["setup_validation"] == "Een bevestigde actuele setupmatch van 76."
    empty = ReportService._mark_daily_setup_semantics({
        "setup_score": None, "best_setup": None, "top_setups": [],
        "setup_validation": "Er is geen bevestigde actuele setupmatch.",
    })
    assert "geen geverifieerde Score 2.0-setupmatch" in empty["setup_validation"]


def test_daily_preview_does_not_revive_legacy_setup_claims_from_metadata(monkeypatch):
    from backend.services import report_service as report_module

    old = {
        "report_date": datetime.utcnow().date(),
        "setup_score": 81,
        "best_setup": {"name": "Old setup"},
        "setup_validation": "Actieve setupmatch 81.",
        "meta_json": {
            "setup_score": 81,
            "best_setup": {"name": "Old setup"},
            "setup_validation": "Actieve setupmatch 81 volgens oude metadata.",
        },
    }
    repository = SimpleNamespace(get_latest_report=AsyncMock(return_value=old))
    service = ReportService(repository)
    service._get_user_locale = AsyncMock(return_value="nl")
    monkeypatch.setattr(report_module, "localize_report_payload", AsyncMock(side_effect=lambda value, _: value))
    report_module._daily_report_preview_cache.pop(991991, None)
    first = asyncio.run(service.preview_daily_report(991991))
    cached = asyncio.run(service.preview_daily_report(991991))
    for response in (first, cached):
        preview = response["report"]
        assert preview.get("setup_score") is None
        assert preview.get("best_setup") is None
        assert "geen geverifieerde Score 2.0-setupmatch" in preview["setup_validation"]
    report_module._daily_report_preview_cache.pop(991991, None)


def test_missing_match_does_not_apply_weak_setup_size_penalty():
    result = decide_amount(
        {"base_amount": 100, "execution_mode": "fixed"},
        {"market_score": 60, "macro_score": 60, "technical_score": 60},
    )
    assert result["sized_amount"] == 100


def test_finn_can_select_the_owner_scoped_match_read():
    catalog = FinnResponsesToolCatalog()
    call = catalog.validate("get_setup_market_matches", {"asset": "BTC"})
    assert call.read_tools == ("read_setup_market_matches",)
    definition = next(row for row in catalog.definitions()
                      if row.get("name") == "get_setup_market_matches")
    assert "entry" in definition["description"].lower()


def test_asset_match_is_owner_scoped_and_requires_fresh_sources():
    async def run():
        row = {"report_date": date.today(), "macro_score": 50,
               "technical_score": 75, "market_score": 70}
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
            mappings=lambda: SimpleNamespace(first=lambda: row))))
        service = SetupMarketMatchService(session)
        service._source_is_fresh = AsyncMock(return_value=True)
        owned = [setup(1, "BTC", min_benchmark_score=60),
                 setup(2, "AAPL", min_benchmark_score=60)]

        result = await service.for_asset(7, "BTC", setups=owned)
        assert result["source_status"] == "available"
        assert [item["setup_id"] for item in result["matches"]] == [1]
        assert result["matches"][0]["is_best"] is True

        service._source_is_fresh = AsyncMock(return_value=False)
        stale = await service.for_asset(7, "BTC", setups=owned)
        assert stale["source_status"] == "stale_sources"
        assert stale["matches"][0]["status"] == "insufficient_data"
        assert stale["matches"][0]["is_best"] is False

    asyncio.run(run())


def test_positive_match_uses_saved_evidence_for_each_selected_source():
    now = datetime.now(timezone.utc)
    observed = now - timedelta(minutes=5)
    readings = {"market": ("price", 76000), "macro": ("dxy", 100), "technical": ("rsi", 55)}
    evidence = {
        category: {name: {"value": value, "source_observed_at": observed.isoformat(),
                          "rule_origin": "system_template"}}
        for category, (name, value) in readings.items()
    }
    evidence["macro"]["dxy"].update({
        "source_symbol": "BTC", "history_scope_version": "asset_history_v1",
    })
    row = {"report_date": date.today(), "calculated_at": now,
           "market_score": 70, "macro_score": 50, "technical_score": 75,
           "indicator_evidence": evidence}

    async def execute(statement, params):
        sql = str(statement)
        if "FROM user_indicator_configs" in sql:
            name, _ = readings[params["category"]]
            return SimpleNamespace(fetchall=lambda: [(name, now - timedelta(hours=2))])
        category = next(category for category, table in (
            ("market", "market_data_indicators"), ("macro", "macro_data"),
            ("technical", "technical_indicators")) if f"FROM {table}" in sql)
        name, value = readings[category]
        return SimpleNamespace(fetchall=lambda: [(name, value, observed)])

    async def run():
        service = SetupMarketMatchService(SimpleNamespace(execute=execute), daily_rows={"BTC": row})
        service._weights_by_user[(7, None, "BTC")] = {"market_score": 1 / 3, "macro_score": 1 / 3,
                                       "technical_score": 1 / 3}
        owned = [setup(1, "BTC", min_benchmark_score=60, max_benchmark_score=80),
                 setup(2, "AAPL", min_benchmark_score=60)]
        result = await service.for_asset(7, "BTC", setups=owned)
        assert result["source_status"] == "available"
        assert result["benchmark_score"] == 65
        assert [item["setup_id"] for item in result["matches"]] == [1]
        assert result["matches"][0]["status"] == "matches"
        assert result["matches"][0]["is_best"] is True

        row["indicator_evidence"] = {**evidence, "market": {"price": {
            "value": 76000, "source_observed_at": observed.isoformat(),
        }}}
        legacy = await service.for_asset(7, "BTC", setups=owned)
        assert legacy["benchmark_score"] is None
        assert legacy["matches"][0]["status"] == "insufficient_data"

        row["indicator_evidence"] = {**evidence, "macro": {"dxy": {
            "value": 100, "source_observed_at": (observed - timedelta(days=14)).isoformat(),
            "rule_origin": "system_template"}}}
        stale = await service.for_asset(7, "BTC", setups=owned)
        assert stale["benchmark_score"] is None
        assert stale["matches"][0]["status"] == "insufficient_data"

    asyncio.run(run())


def test_all_asset_match_keeps_each_asset_and_source_status():
    async def run():
        service = SetupMarketMatchService(SimpleNamespace(), daily_rows={})
        service.setups.get_all_setups = AsyncMock(return_value=[setup(1, "BTC"), setup(2, "AAPL")])

        async def for_asset(_user_id, symbol, *, setups):
            return {"as_of": date.today(), "source_status": "available" if symbol == "BTC" else "missing_scores",
                    "matches": [match_setup(row, {"macro": 50, "technical": 50, "market": 70}
                                            if symbol == "BTC" else None)
                                for row in setups if row["symbol"] == symbol]}

        service.for_asset = for_asset
        result = await service.for_all_assets(7)
        assert result["symbol"] == "ALL"
        assert {row["symbol"] for row in result["matches"]} == {"BTC", "AAPL"}
        assert {row["symbol"]: row["source_status"] for row in result["matches"]} == {
            "BTC": "available", "AAPL": "missing_scores"}

    asyncio.run(run())


def test_same_asset_exact_markets_use_separate_score_rows_and_setups():
    async def run():
        evidence = {"report_date": date.today(), "macro_score": 30,
                    "technical_score": 30, "market_score": 30,
                    "calculated_at": datetime.now(timezone.utc),
                    "indicator_evidence": {}}
        service = SetupMarketMatchService(SimpleNamespace(), daily_rows={
            ("BTC", 23): dict(evidence),
            ("BTC", 24): {**evidence, "macro_score": 80,
                          "technical_score": 80, "market_score": 80},
        })
        service._benchmark_weights = AsyncMock(return_value={"market_score": 0.4, "macro_score": 0.3, "technical_score": 0.3})
        service._source_is_fresh = AsyncMock(return_value=True)
        plans = [setup(1, "BTC", market_id=23, quote_currency="EUR",
                       min_benchmark_score=20, max_benchmark_score=40),
                 setup(2, "BTC", market_id=24, quote_currency="USDT",
                       min_benchmark_score=20, max_benchmark_score=40)]
        result = await service.for_all_assets(7, setups=plans)

        by_id = {row["setup_id"]: row for row in result["matches"]}
        assert by_id[1]["market_id"] == 23
        assert by_id[1]["trading_pair"] == "BTC/EUR"
        assert by_id[1]["status"] == "matches"
        assert by_id[2]["market_id"] == 24
        assert by_id[2]["trading_pair"] == "BTC/USDT"
        assert by_id[2]["status"] == "outside_conditions"
        assert by_id[1]["benchmark_score"] == 30
        assert by_id[2]["benchmark_score"] == 80

    asyncio.run(run())


def test_twenty_assets_keep_distinct_owner_setup_ids():
    async def run():
        owned = [setup(index, f"ASSET{index}", min_benchmark_score=50)
                 for index in range(1, 21)]
        service = SetupMarketMatchService(SimpleNamespace(), daily_rows={})
        service.setups.get_all_setups = AsyncMock(return_value=owned)

        async def for_asset(_user_id, symbol, *, setups):
            selected = [item for item in setups if item["symbol"] == symbol]
            return {"as_of": date.today(), "source_status": "available",
                    "matches": rank_matches(selected, {"macro": 60, "technical": 60, "market": 60})}

        service.for_asset = for_asset
        result = await service.for_all_assets(7)
        assert len(result["matches"]) == 20
        assert {item["setup_id"]: item["symbol"] for item in result["matches"]} == {
            index: f"ASSET{index}" for index in range(1, 21)
        }

    asyncio.run(run())


def test_macro_source_freshness_uses_the_selected_asset_reading():
    async def run():
        now = datetime.now(timezone.utc).replace(microsecond=0)
        observed = now - timedelta(minutes=1)
        other_asset_observed = now
        queries = []

        class Result:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

        async def execute(query, params):
            sql = str(query)
            queries.append((sql, params))
            if "FROM user_indicator_configs" in sql:
                return Result([("dxy", now - timedelta(minutes=2))])
            assert "FROM macro_data" in sql
            # A newer BTC row exists for this owner. AAPL must not use it.
            if "AND symbol = :symbol" not in sql or params["symbol"] != "AAPL":
                return Result([("dxy", 103.0, other_asset_observed)])
            return Result([("dxy", 102.3, observed)])

        source = {"calculated_at": now, "indicator_evidence": {"macro": {
            "dxy": {"value": 102.3, "source_observed_at": observed.isoformat(),
                    "rule_origin": "system_template", "score": 20,
                    "source_symbol": "AAPL", "history_scope_version": "asset_history_v1"},
        }}}
        service = SetupMarketMatchService(SimpleNamespace(execute=execute))
        assert await service._source_is_fresh(7, "AAPL", "macro", source) is True
        old_evidence = {"calculated_at": now, "indicator_evidence": {"macro": {
            "dxy": {"value": 102.3, "source_observed_at": observed.isoformat(),
                    "rule_origin": "system_template", "score": 20},
        }}}
        assert await service._source_is_fresh(7, "AAPL", "macro", old_evidence) is False
        assert len(queries) == 4
        assert all("AND symbol = :symbol" in queries[index][0] for index in (1, 3))

    asyncio.run(run())


def test_source_freshness_rejects_missing_configured_indicator():
    async def run():
        now = datetime.now(timezone.utc)
        results = [
            SimpleNamespace(fetchall=lambda: [("rsi", now - timedelta(hours=2)),
                                              ("macd", now - timedelta(hours=2))]),
            SimpleNamespace(fetchall=lambda: [("rsi", 45, now - timedelta(hours=1))]),
        ]
        session = SimpleNamespace(execute=AsyncMock(side_effect=results))
        service = SetupMarketMatchService(session)
        assert await service._source_is_fresh(7, "BTC", "technical", {
            "calculated_at": now,
            "indicator_evidence": {"technical": {
                "rsi": {"value": 45, "source_observed_at": (now - timedelta(hours=1)).isoformat()},
            }},
        }) is False

    asyncio.run(run())


def test_source_moment_is_reported_from_configured_indicator_observation():
    async def run():
        now = datetime.now(timezone.utc)
        observed = now - timedelta(hours=1)
        results = [
            SimpleNamespace(fetchall=lambda: [("rsi", now)]),
            SimpleNamespace(fetchall=lambda: [("rsi", 45, observed),
                                              ("unconfigured", 20, observed)]),
        ]
        service = SetupMarketMatchService(SimpleNamespace(
            execute=AsyncMock(side_effect=results),
        ))
        moments = {}
        await service._source_is_fresh(7, "BTC", "technical", {
            "calculated_at": now,
            "indicator_evidence": {"technical": {
                "rsi": {"value": 45, "source_observed_at": observed.isoformat()},
            }},
        }, moments)
        assert moments == {"technical": {"rsi": observed.isoformat()}}

    asyncio.run(run())


def test_finn_match_tool_returns_scoped_typed_evidence(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()

        async def asset(**_kwargs):
            return {"asset": "BTC"}

        async def assessment(_user_id):
            return {"symbol": "BTC", "market_id": None, "as_of": date.today(), "source_status": "available",
                    "matches": [match_setup(setup(1, min_benchmark_score=50),
                                            {"macro": 50, "technical": 50, "market": 70})]}

        service._ensure_asset = asset
        service._resolve_read_market_scope = AsyncMock(return_value={"market_id": None, "quote_currency": None})
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(matches=SimpleNamespace(for_all_assets=assessment)))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": "BTC"}, run=SimpleNamespace(), shared_state={},
        )
        assert payload["schema_name"] == "SetupMarketMatchesData"
        assert payload["data"].matches[0]["status"] == "matches"
        assert payload["asset"] == "BTC"

    asyncio.run(run())


def test_finn_match_tool_preserves_selected_market_identity(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()
        service._ensure_asset = AsyncMock(return_value={"asset": "BTC"})
        service._resolve_read_market_scope = AsyncMock(return_value={
            "market_id": 73, "quote_currency": "EUR"})
        assessment = AsyncMock(return_value={
            "symbol": "BTC", "market_id": 73, "as_of": None,
            "source_status": "missing_scores",
            "matches": [],
        })
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(benchmark_for_asset=assessment))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": "BTC", "quote_currency": "EUR"},
            run=SimpleNamespace(), shared_state={},
        )
        assessment.assert_awaited_once_with(7, "BTC", market_id=73)
        assert payload["data"].market_id == 73
        assert payload["data"].pair == "BTC/EUR"

    asyncio.run(run())


def test_finn_asset_match_read_keeps_both_owned_pairs_separate(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()
        service._resolve_read_market_scope = AsyncMock(side_effect=AssertionError("workspace pair used"))
        rows = [
            {"setup_id": 1, "name": "BTC EUR", "symbol": "BTC", "market_id": 73,
             "trading_pair": "BTC/EUR", "benchmark_score": 40, "source_status": "available"},
            {"setup_id": 2, "name": "BTC USDT", "symbol": "BTC", "market_id": 74,
             "trading_pair": "BTC/USDT", "benchmark_score": None, "source_status": "missing_scores"},
            {"setup_id": 3, "name": "AAPL", "symbol": "AAPL", "market_id": None,
             "benchmark_score": 57.3, "source_status": "available"},
        ]
        all_assets = AsyncMock(return_value={"symbol": "ALL", "as_of": None,
            "source_status": "per_asset", "matches": rows})
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(matches=SimpleNamespace(for_all_assets=all_assets)))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": "BTC"},
            run=SimpleNamespace(workspace_hints_json={"symbol": "BTC", "quote_currency": "USDT"}),
            shared_state={},
        )
        assert [(row["trading_pair"], row["benchmark_score"]) for row in payload["data"].matches] == [
            ("BTC/EUR", 40), ("BTC/USDT", None),
        ]
        all_assets.assert_awaited_once_with(7)

    asyncio.run(run())


def test_finn_match_read_with_pair_in_asset_uses_that_market(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()
        service._ensure_asset = AsyncMock(return_value={"asset": "BTC"})
        service._resolve_read_market_scope = AsyncMock(return_value={
            "market_id": 73, "quote_currency": "EUR"})
        assessment = AsyncMock(return_value={"symbol": "BTC", "market_id": 73,
            "as_of": None, "source_status": "available", "matches": []})
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(benchmark_for_asset=assessment))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": "BTC/EUR"}, run=SimpleNamespace(), shared_state={},
        )
        assessment.assert_awaited_once_with(7, "BTC", market_id=73)
        assert payload["data"].pair == "BTC/EUR"

    asyncio.run(run())


def test_finn_match_tool_limits_a_verified_setup_reference_to_one_owner_match(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()
        service.resolver = SimpleNamespace(_coerce_int=lambda value: int(value) if value else None)

        async def asset(**_kwargs):
            return {"asset": "BTC"}

        async def assessment(_user_id, _symbol):
            return {
                "symbol": "BTC", "as_of": date.today(), "source_status": "available",
                "matches": [
                    match_setup(setup(1, min_benchmark_score=26, max_benchmark_score=45),
                                {"macro": 65, "technical": 40, "market": 40}),
                    match_setup(setup(2, min_benchmark_score=34, max_benchmark_score=55),
                                {"macro": 65, "technical": 40, "market": 40}),
                ],
            }

        service._ensure_asset = asset
        service._resolve_read_market_scope = AsyncMock(return_value={"market_id": None, "quote_currency": None})
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(benchmark_for_asset=assessment))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": "BTC", "setup_id": 1}, run=SimpleNamespace(), shared_state={},
        )
        assert [row["setup_id"] for row in payload["data"].matches] == [1]
        assert payload["summary"]["count"] == 1
        with pytest.raises(LookupError, match="setup_not_resolved"):
            await service._dispatch_tool(
                tool_name="read_setup_market_matches", user_id=7,
                selector={"asset": "BTC", "setup_id": 99}, run=SimpleNamespace(), shared_state={},
            )

    asyncio.run(run())


def test_finn_match_tool_can_read_all_owned_setup_assets(monkeypatch):
    async def run():
        service = object.__new__(execution_module.FinnV2ToolExecutionService)
        service.session = object()
        all_assets = AsyncMock(return_value={"symbol": "ALL", "as_of": None,
            "source_status": "per_asset", "matches": []})
        monkeypatch.setattr(execution_module, "FinnSharedContextService",
                            lambda _session: SimpleNamespace(matches=SimpleNamespace(for_all_assets=all_assets)))
        payload = await service._dispatch_tool(
            tool_name="read_setup_market_matches", user_id=7,
            selector={"asset": None}, run=SimpleNamespace(), shared_state={},
        )
        all_assets.assert_awaited_once_with(7)
        assert payload["data"].symbol == "ALL"

    asyncio.run(run())
