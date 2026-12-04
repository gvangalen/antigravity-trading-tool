import asyncio
import inspect
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.infrastructure.repositories.asset_catalog_repository import AssetCatalogRepository
from backend.services.asset_catalog_service import AssetCatalogService
from backend.services.macro_data_service import MacroDataService
from backend.services.market_data_service import MarketDataService
from backend.services.technical_data_service import TechnicalDataService
from backend.services.workspace_data_service import (
    WorkspaceDataService,
    _aggregate_by_name,
    _latest_by_name,
    _current_indicator_rows,
    _enrich_indicator_rows,
    _include_configured_rows,
    _macro_row,
    _market_row,
    _score_summary,
    _technical_row,
)


def test_indicator_rows_expose_selected_configuration_mode_including_pending_readings():
    readings = [{"name": "RSI", "value": 24.53, "score": 60}]
    eur = [
        SimpleNamespace(indicator="RSI", config_json={"score_mode": "contrarian"}),
        SimpleNamespace(indicator="MA50", config_json={"score_mode": "custom"}),
    ]
    usdt = [SimpleNamespace(indicator="RSI", config_json={"score_mode": "standard"})]

    eur_rows = _include_configured_rows(readings, eur)
    usdt_rows = _include_configured_rows(readings, usdt)

    assert [(row["name"], row["score_mode"]) for row in eur_rows] == [
        ("RSI", "contrarian"), ("MA50", "custom"),
    ]
    assert eur_rows[1]["data_status"] == "pending_refresh"
    assert usdt_rows[0]["score_mode"] == "standard"
    assert "score_mode" not in readings[0]


def test_latest_indicator_revision_uses_source_moment_then_record_id_for_every_category():
    earlier = datetime(2026, 11, 12, tzinfo=timezone.utc)
    candle = datetime(2026, 11, 13, tzinfo=timezone.utc)
    for name_attr in ("indicator", "name"):
        rows = [
            SimpleNamespace(**{name_attr: "sample"}, id=12, timestamp=candle,
                            source_observed_at=candle, value=1.058),
            SimpleNamespace(**{name_attr: "sample"}, id=14, timestamp=earlier,
                            source_observed_at=earlier, value=2.0),
            SimpleNamespace(**{name_attr: "sample"}, id=13, timestamp=candle,
                            source_observed_at=candle, value=1.0502),
        ]
        assert _latest_by_name(rows, name_attr)[0].value == 1.0502


def test_period_aggregate_counts_one_revision_per_source_candle():
    first = datetime(2026, 11, 12, tzinfo=timezone.utc)
    second = datetime(2026, 11, 13, tzinfo=timezone.utc)
    rows = [
        SimpleNamespace(indicator="sample", id=1, timestamp=first,
                        source_observed_at=first, value=0.9, score=30,
                        advies="", uitleg=""),
        SimpleNamespace(indicator="sample", id=2, timestamp=second,
                        source_observed_at=second, value=1.058, score=65,
                        advies="", uitleg=""),
        SimpleNamespace(indicator="sample", id=3, timestamp=second,
                        source_observed_at=second, value=1.0502, score=65,
                        advies="", uitleg=""),
    ]
    result = _aggregate_by_name(rows, "indicator", _technical_row)[0]
    assert result["sample_size"] == 2
    assert result["value"] == 0.9751
    assert result["source_observed_at"] == second.isoformat()


def test_day_indicator_uses_verified_weighted_score_instead_of_legacy_row_score():
    observed = datetime.now(timezone.utc).isoformat()
    raw = [{"name": "price", "value": 100.0, "score": 10,
            "interpretation": "Fallback bucket rule (auto).",
            "source_observed_at": observed,
            "score_history_coverage": {"observed_days": 5, "required_days": 5}}]
    daily = {
        "market": {"score": 30, "source_status": "fresh"},
        "indicator_evidence": {"market": {"price": {
            "value": 100.0, "score": 30, "weight": 1.3,
            "source_observed_at": observed, "rule_origin": "system_template",
            "interpretation": "Relatieve prijspositie in de laatste 30 dagen.",
        }}},
    }
    rows = _current_indicator_rows(raw, "market", daily)
    assert rows[0]["score"] == 30
    assert rows[0]["score_weight"] == 1.3
    assert "Fallback" not in rows[0]["interpretation"]
    category = WorkspaceDataService._category_payload(rows, "day", 36 * 60 * 60, "market_data_indicators")
    assert category["rows"][0]["score_contribution"]["weight"] == 1.0


def test_day_indicator_hides_old_score_when_daily_evidence_is_not_fresh():
    observed = datetime.now(timezone.utc).isoformat()
    raw = [{"name": "price", "value": 100.0, "score": 30,
            "interpretation": "Old score", "source_observed_at": observed}]
    daily = {"market": {"score": None, "source_status": "stale_source"},
             "indicator_evidence": {"market": {"price": {"score": 30}}}}
    rows = _current_indicator_rows(raw, "market", daily)
    assert rows[0]["score"] is None
    assert rows[0]["interpretation"] is None


def test_day_indicator_rejects_evidence_for_a_different_observation():
    observed = datetime.now(timezone.utc).isoformat()
    raw = [{"name": "price", "value": 101.0, "score": 80,
            "source_observed_at": observed}]
    daily = {"market": {"score": 30, "source_status": "fresh"},
             "indicator_evidence": {"market": {"price": {
                 "value": 100.0, "score": 30, "source_observed_at": observed,
                 "rule_origin": "system_template",
             }}}}
    assert _current_indicator_rows(raw, "market", daily)[0]["score"] is None


def test_day_macro_hides_legacy_owner_wide_score_until_asset_rebuild():
    observed = datetime.now(timezone.utc).isoformat()
    raw = [{"name": "dxy", "value": 102.3, "score": 20,
            "source_observed_at": observed}]
    evidence = {"value": 102.3, "score": 20,
                "source_observed_at": observed, "rule_origin": "system_template"}
    daily = {"macro": {"score": 20, "source_status": "fresh"},
             "indicator_evidence": {"macro": {"dxy": evidence}}}

    assert _current_indicator_rows(raw, "macro", daily, symbol="AAPL")[0]["score"] is None
    evidence.update({"source_symbol": "AAPL", "history_scope_version": "asset_history_v1"})
    assert _current_indicator_rows(raw, "macro", daily, symbol="AAPL")[0]["score"] == 20
    assert _current_indicator_rows(raw, "macro", daily, symbol="BTC")[0]["score"] is None


def test_day_indicator_matches_equivalent_utc_source_moments():
    observed = datetime.now(timezone.utc).isoformat()
    raw = [{"name": "RSI", "value": 31.91, "score": None,
            "source_observed_at": observed}]
    daily = {
        "technical": {"score": 40, "source_status": "fresh"},
        "indicator_evidence": {"technical": {"rsi": {
            "value": 31.91, "score": 40, "weight": 1,
            "source_observed_at": observed.replace("+00:00", "Z"),
            "rule_origin": "system_template",
        }}},
    }
    rows = _current_indicator_rows(raw, "technical", daily)
    assert rows[0]["score"] == 40
    contribution = WorkspaceDataService._category_payload(
        rows, "day", 36 * 60 * 60, "technical_indicators"
    )["rows"][0]["score_contribution"]
    assert contribution["weighted_points"] == 40


def test_day_macro_freshness_uses_dxy_source_window_instead_of_generic_day_window():
    observed = (datetime.now(timezone.utc) - timedelta(hours=60)).isoformat()
    rows = _enrich_indicator_rows(
        [{"name": "DXY", "value": 102.24, "score": 20,
          "source_observed_at": observed}],
        period="day", threshold=36 * 60 * 60, source="macro_data", symbol="ETH",
    )
    assert rows[0]["freshness"]["stale"] is False
    assert rows[0]["score_unavailable_reason"] is None


def test_sp500_can_have_fresh_source_and_enough_history_but_missing_score_rule():
    observed = (datetime.now(timezone.utc) - timedelta(hours=60)).isoformat()
    raw = [{"name": "sp500", "value": 5800.0, "score": None,
            "interpretation": "Geen scoreregel match (fallback).",
            "source_observed_at": observed,
            "score_history_coverage": {"observed_days": 63, "required_days": 5,
                                       "window_days": 90}}]
    rows = _current_indicator_rows(raw, "macro", None)
    enriched = _enrich_indicator_rows(
        rows, period="day", threshold=36 * 60 * 60,
        source="macro_data", symbol="BTC",
    )
    assert enriched[0]["score"] is None
    assert enriched[0]["freshness"]["stale"] is False
    assert enriched[0]["score_unavailable_reason"] == "missing_rule"
    assert enriched[0]["score_history_coverage"]["observed_days"] == 63


def test_missing_indicator_data_never_becomes_an_artificial_score():
    summary = _score_summary(
        [{"name": "volume", "value": None, "score": 10}],
        "day",
    )

    assert summary == {
        "score": None,
        "period": "day",
        "basis": "indicator_average",
        "status": "insufficient_data",
        "reason": "no_scored_indicators",
        "sample_size": 0,
    }


def test_old_generated_bucket_score_is_hidden_until_a_rule_is_configured():
    rows = _enrich_indicator_rows(
        [{"name": "price", "value": 100.0, "score": 10.0,
          "interpretation": "Fallback bucket rule (auto).",
          "source_observed_at": datetime.now(timezone.utc).isoformat()}],
        period="day", threshold=36 * 60 * 60, source="market_data_indicators",
    )
    assert rows[0]["score"] is None
    assert rows[0]["score_unavailable_reason"] == "missing_rule"
    assert _score_summary(rows, "day")["score"] is None


def test_period_rows_are_aggregated_and_expose_their_sample_size():
    rows = [
        SimpleNamespace(
            name="volume",
            value=Decimal("10"),
            score=Decimal("20"),
            trend="stable",
            interpretation="older",
            action="wait",
            timestamp=datetime(2026, 7, 18, tzinfo=timezone.utc),
        ),
        SimpleNamespace(
            name="volume",
            value=Decimal("30"),
            score=Decimal("60"),
            trend="improving",
            interpretation="latest",
            action="monitor",
            timestamp=datetime(2026, 7, 19, tzinfo=timezone.utc),
        ),
    ]

    result = _aggregate_by_name(rows, "name", _market_row)

    assert result == [
        {
            "name": "volume",
            "value": 20.0,
            "score": 40.0,
            "trend": "improving",
            "interpretation": "latest",
            "action": "monitor",
            "timestamp": "2026-07-19T00:00:00+00:00",
            "source_observed_at": None,
            "sample_size": 2,
            "period_aggregate": True,
        }
    ]


def test_indicator_rows_expose_source_period_freshness_and_score_contribution():
    recent = datetime.now(timezone.utc).isoformat()
    rows = _enrich_indicator_rows(
        [
            {"name": "rsi", "value": 54.0, "score": 50.0, "timestamp": recent, "source_observed_at": recent},
            {"name": "ma_200", "value": 0.9, "score": 70.0, "timestamp": recent, "source_observed_at": recent},
            {"name": "missing", "value": None, "score": 10.0, "timestamp": None},
        ],
        period="day",
        threshold=36 * 60 * 60,
        source="technical_indicators",
    )

    assert rows[0]["source"] == "technical_indicators"
    assert rows[0]["period"] == "day"
    assert rows[0]["freshness"]["status"] == "available"
    assert rows[0]["score_contribution"] == {
        "status": "available",
        "basis": "equal_indicator_average",
        "weight": 0.5,
        "weighted_points": 25.0,
    }
    assert rows[2]["data_status"] == "insufficient_data"
    assert rows[2]["score_contribution"]["weighted_points"] is None


def test_expired_crypto_rsi_is_visible_as_dated_value_without_current_score():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    rows = _enrich_indicator_rows([
        {"name": "rsi", "value": 17.96, "score": 40.0,
         "source_observed_at": expired},
        {"name": "ma_200", "value": 0.9, "score": 70.0,
         "source_observed_at": recent},
    ], period="day", threshold=36 * 60 * 60,
        source="technical_indicators", symbol="BTC")

    assert rows[0]["value"] == 17.96
    assert rows[0]["freshness"]["stale"] is True
    assert rows[0]["score"] is None
    assert rows[0]["score_unavailable_reason"] == "stale_source"
    assert rows[0]["score_contribution"]["status"] == "insufficient_data"
    assert rows[1]["score_contribution"]["weight"] == 1.0


def test_indicator_source_moment_is_distinct_from_receipt_time():
    receipt = datetime.now(timezone.utc)
    source = datetime(2026, 9, 22, tzinfo=timezone.utc)
    raw = _market_row(SimpleNamespace(
        name="price", value=Decimal("100"), score=None, trend=None,
        interpretation=None, action=None, timestamp=receipt,
        source_observed_at=source,
    ))
    category = WorkspaceDataService._category_payload(
        [raw], "day", 36 * 60 * 60, "market_data_indicators"
    )

    assert raw["timestamp"] == receipt.isoformat()
    assert raw["source_observed_at"] == source.isoformat()
    assert category["rows"][0]["freshness"]["as_of"] == source.isoformat()
    assert category["rows"][0]["freshness"]["stale"] is True
    assert category["freshness"]["as_of"] == source.isoformat()


def test_missing_source_moment_does_not_use_recent_receipt_as_evidence():
    raw = _market_row(SimpleNamespace(
        name="price", value=Decimal("100"), score=None, trend=None,
        interpretation=None, action=None, timestamp=datetime.now(timezone.utc),
        source_observed_at=None,
    ))
    category = WorkspaceDataService._category_payload(
        [raw], "day", 36 * 60 * 60, "market_data_indicators"
    )

    assert category["rows"][0]["freshness"]["status"] == "insufficient_data"
    assert category["freshness"]["as_of"] is None


def test_macro_and_technical_rows_keep_the_actual_source_moment():
    observed_at = datetime(2026, 10, 6, 6, 20, tzinfo=timezone.utc)
    receipt = datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)
    macro = _macro_row(SimpleNamespace(
        name="dxy", value=Decimal("99"), score=None, trend=None,
        interpretation=None, action=None, timestamp=receipt,
        source_observed_at=observed_at,
    ))
    technical = _technical_row(SimpleNamespace(
        indicator="rsi", value=Decimal("50"), score=None,
        advies=None, uitleg=None, timestamp=receipt,
        source_observed_at=observed_at,
    ))

    assert macro["source_observed_at"] == observed_at.isoformat()
    assert technical["source_observed_at"] == observed_at.isoformat()


def test_history_coverage_counts_distinct_source_days_in_scoring_windows():
    service = object.__new__(WorkspaceDataService)
    # The grouped macro row carries the count at index zero, as SQLAlchemy rows do.
    class MacroRow:
        name = "dxy"

        def __getitem__(self, index):
            assert index == 0
            return 4

    responses = iter((
        SimpleNamespace(one=lambda: SimpleNamespace(price_days=2, volume_days=3)),
        SimpleNamespace(all=lambda: [MacroRow()]),
    ))
    service.session = SimpleNamespace(execute=AsyncMock(side_effect=lambda _: next(responses)))
    market = [{"name": "price"}, {"name": "volume"}, {"name": "change_24h"}]
    macro = [{"name": "dxy"}, {"name": "inflation_rate"}]

    asyncio.run(service._add_score_history_coverage(7, "BTC", market, macro))

    assert market[0]["score_history_coverage"] == {
        "observed_days": 2, "required_days": 5, "window_days": 30,
    }
    assert market[1]["score_history_coverage"]["observed_days"] == 3
    assert macro[0]["score_history_coverage"] == {
        "observed_days": 4, "required_days": 5, "window_days": 90,
    }
    assert "score_history_coverage" not in market[2]
    assert "score_history_coverage" not in macro[1]
    statements = [call.args[0] for call in service.session.execute.await_args_list]
    assert len(statements) == 2
    assert all("count(distinct(date(" in str(statement).lower() for statement in statements)
    assert "macro_data.user_id" in str(statements[-1])
    assert 7 in statements[-1].compile().params.values()


def test_configured_indicator_pending_status_survives_workspace_projection():
    service = object.__new__(WorkspaceDataService)
    service.technical_service = SimpleNamespace(
        resolve_effective_preferences=AsyncMock(
            return_value={"rows": [SimpleNamespace(indicator="adx")]}
        )
    )
    service.technical = SimpleNamespace(get_day_data=AsyncMock(return_value=[]))

    raw_rows = asyncio.run(service._technical_rows(7, "BTC", "day"))
    category = service._category_payload(
        raw_rows,
        period="day",
        threshold=36 * 60 * 60,
        source="technical_indicators",
    )

    assert category["rows"][0]["name"] == "adx"
    assert category["rows"][0]["value"] is None
    assert category["rows"][0]["score"] is None
    assert category["rows"][0]["data_status"] == "pending_refresh"
    assert category["score"]["status"] == "insufficient_data"


def test_watchlist_uses_one_batch_for_quotes_and_scores_then_assesses_each_asset(monkeypatch):
    service = object.__new__(WorkspaceDataService)
    service.session = None
    service.market = SimpleNamespace(
        get_latest_snapshots=AsyncMock(
            return_value=[
                SimpleNamespace(
                    symbol="BTC",
                    price=Decimal("64000"),
                    change_24h=Decimal("1.5"),
                    timestamp=datetime.now(timezone.utc),
                )
            ]
        )
    )
    service.scores = SimpleNamespace(
        fetch_daily_scores_batch=AsyncMock(
            return_value={
                "BTC": {
                    "market_score": Decimal("40"),
                    "macro_score": Decimal("50"),
                    "technical_score": Decimal("60"),
                    "report_date": date.today(),
                }
            }
        )
    )
    service.users = SimpleNamespace(
        get_by_id=AsyncMock(
            return_value=SimpleNamespace(
                ai_preferences={
                    "intelligence_weights": {"market": 0.2, "macro": 0.3, "technical": 0.5}
                }
            )
        )
    )
    class FakeMatchService:
        def __init__(self, _session, *, daily_rows):
            self.daily_rows = daily_rows

        async def for_asset(self, _user_id, symbol, *, setups):
            assert setups == []
            row = self.daily_rows.get(symbol)
            return {"benchmark_score": 53.0 if row else None,
                    "source_status": "available" if row else "missing_scores",
                    "as_of": row["report_date"] if row else None}

    monkeypatch.setattr("backend.services.setup_market_match_service.SetupMarketMatchService", FakeMatchService)

    result = asyncio.run(service.get_watchlist(7, ["btc", "BTC", "eth"]))

    service.market.get_latest_snapshots.assert_awaited_once_with(["BTC", "ETH"])
    service.scores.fetch_daily_scores_batch.assert_awaited_once_with(7, ["BTC", "ETH"])
    service.users.get_by_id.assert_awaited_once_with(7)
    assert result["ai_calls"] == 0
    assert result["rows"][0]["score"] == 53.0
    assert result["rows"][1]["score"] is None
    assert result["rows"][1]["score_status"] == "missing_scores"
    assert result["rows"][0]["score_freshness"]["source"] == "daily_scores"


def test_workspace_quote_reads_do_not_fall_back_to_live_provider_calls():
    service = object.__new__(WorkspaceDataService)
    service.market = SimpleNamespace(get_latest_snapshots=AsyncMock(return_value=[]))
    service.session = object()

    result = asyncio.run(service._resolve_quote_map(["BTC", "ETH"]))

    service.market.get_latest_snapshots.assert_awaited_once_with(["BTC", "ETH"])
    assert result == {}


def test_workspace_and_finn_select_the_same_provider_dated_quote():
    observed = datetime(2026, 10, 23, 19, 59, tzinfo=timezone.utc)
    quoted = SimpleNamespace(
        symbol="AAPL", price=Decimal("347.72501"), change_24h=Decimal("1.01"),
        volume=None, timestamp=observed + timedelta(minutes=2), source_observed_at=observed,
        quote_currency="USD", price_provider="Twelve Data",
    )
    service = object.__new__(WorkspaceDataService)
    service.market = SimpleNamespace(
        get_latest_quoted_snapshots=AsyncMock(return_value=[quoted]),
        get_latest_snapshots=AsyncMock(side_effect=AssertionError("unverified receipt-time row")),
    )

    result = asyncio.run(service._resolve_quote_map(["AAPL"]))

    service.market.get_latest_quoted_snapshots.assert_awaited_once_with(["AAPL"])
    service.market.get_latest_snapshots.assert_not_awaited()
    assert result["AAPL"]["price"] == 347.72501
    assert result["AAPL"]["timestamp"] == observed
    assert result["AAPL"]["quote_currency"] == "USD"


def test_workspace_macro_rows_follow_active_asset_symbol():
    service = object.__new__(WorkspaceDataService)
    service.macro = SimpleNamespace(
        get_active_day_macro_data=AsyncMock(
            return_value=[
                SimpleNamespace(
                    name="fear_greed_index",
                    value=Decimal("42"),
                    score=Decimal("55"),
                    trend="neutral",
                    interpretation="ok",
                    action="hold",
                    timestamp=datetime(2026, 8, 7, tzinfo=timezone.utc),
                )
            ]
        ),
        _get_data_by_days=AsyncMock(return_value=[]),
    )

    rows = asyncio.run(service._macro_rows(7, "BTC", "day"))

    service.macro.get_active_day_macro_data.assert_awaited_once_with(7, "BTC")
    assert rows == [
        {
            "name": "fear_greed_index",
            "value": 42.0,
            "score": 55.0,
            "trend": "neutral",
            "interpretation": "ok",
            "action": "hold",
            "timestamp": "2026-08-07T00:00:00+00:00",
            "source_observed_at": None,
            "sample_size": 1,
            "period_aggregate": False,
        }
    ]


def test_workspace_projects_configured_macro_without_live_observation():
    service = object.__new__(WorkspaceDataService)
    service.macro_service = SimpleNamespace(
        resolve_effective_preferences=AsyncMock(
            return_value={"rows": [SimpleNamespace(indicator="dxy")]}
        )
    )
    service.macro = SimpleNamespace(
        get_active_day_macro_data=AsyncMock(return_value=[]),
        _get_data_by_days=AsyncMock(return_value=[]),
    )

    rows = asyncio.run(service._macro_rows(7, "BTC", "day"))

    assert rows == [{
        "name": "dxy",
        "score_mode": "standard",
        "value": None,
        "score": None,
        "trend": None,
        "interpretation": None,
        "action": None,
        "timestamp": None,
        "sample_size": 0,
        "period_aggregate": False,
        "configured": True,
        "data_status": "pending_refresh",
    }]


def test_workspace_projects_configured_technical_without_live_observation():
    service = object.__new__(WorkspaceDataService)
    service.technical_service = SimpleNamespace(
        resolve_effective_preferences=AsyncMock(
            return_value={"rows": [SimpleNamespace(indicator="rsi"), SimpleNamespace(indicator="ma_200")]}
        )
    )
    service.technical = SimpleNamespace(
        get_day_data=AsyncMock(return_value=[]),
    )

    rows = asyncio.run(service._technical_rows(7, "BTC", "day"))

    assert [row["name"] for row in rows] == ["rsi", "ma_200"]
    assert all(row["configured"] is True for row in rows)
    assert all(row["data_status"] == "pending_refresh" for row in rows)
    assert all(row["value"] is None and row["score"] is None for row in rows)


def test_workspace_projects_arbitrary_configured_market_indicator_without_live_observation():
    service = object.__new__(WorkspaceDataService)
    service.market_service = SimpleNamespace(
        resolve_effective_preferences=AsyncMock(
            return_value={"rows": [SimpleNamespace(indicator="funding_spread_30d")]}
        )
    )
    service.market = SimpleNamespace(get_active_day_indicators=AsyncMock(return_value=[]))

    rows = asyncio.run(service._market_rows(7, "BTC", "day"))

    assert rows[0]["name"] == "funding_spread_30d"
    assert rows[0]["configured"] is True
    assert rows[0]["data_status"] == "pending_refresh"


def test_workspace_constructor_uses_category_services_for_saved_preferences():
    session = object()

    service = WorkspaceDataService(session)

    assert service.market_service.session is session
    assert service.macro_service.session is session
    assert service.technical_service.session is session
    assert callable(service.market_service.resolve_effective_preferences)
    assert callable(service.macro_service.resolve_effective_preferences)
    assert callable(service.technical_service.resolve_effective_preferences)


def test_watchlist_materializes_quotes_before_asset_catalog_fallback_rolls_back(monkeypatch):
    class ExpiringQuote:
        def __init__(self, symbol: str, price: Decimal):
            self._symbol = symbol
            self._price = price
            self._change_24h = Decimal("1.5")
            self._timestamp = datetime.now(timezone.utc)
            self.expired = False

        @property
        def symbol(self):
            if self.expired:
                raise RuntimeError("quote expired after rollback")
            return self._symbol

        @property
        def price(self):
            if self.expired:
                raise RuntimeError("quote price expired after rollback")
            return self._price

        @property
        def change_24h(self):
            if self.expired:
                raise RuntimeError("quote change expired after rollback")
            return self._change_24h

        @property
        def timestamp(self):
            if self.expired:
                raise RuntimeError("quote timestamp expired after rollback")
            return self._timestamp

    quote = ExpiringQuote("BTC", Decimal("64000"))
    service = object.__new__(WorkspaceDataService)
    service.session = object()
    service.market = SimpleNamespace(get_latest_snapshots=AsyncMock(return_value=[quote]))
    service.scores = SimpleNamespace(
        fetch_daily_scores_batch=AsyncMock(
            return_value={
                "BTC": {
                    "market_score": Decimal("40"),
                    "macro_score": Decimal("50"),
                    "technical_score": Decimal("60"),
                    "report_date": date(2026, 8, 6),
                }
            }
        )
    )

    class FakeAssetCatalogService:
        def __init__(self, _session):
            pass

        async def get_assets(self, _symbols):
            quote.expired = True
            return {}

    class FakeMatchService:
        def __init__(self, _session, *, daily_rows):
            self.daily_rows = daily_rows

        async def for_asset(self, _user_id, symbol, *, setups):
            return {"benchmark_score": None, "source_status": "stale_scores",
                    "as_of": self.daily_rows[symbol]["report_date"]}

    monkeypatch.setattr("backend.services.setup_market_match_service.SetupMarketMatchService", FakeMatchService)
    with patch("backend.services.workspace_data_service.AssetCatalogService", FakeAssetCatalogService):
        result = asyncio.run(service._build_watchlist_payload(7, ["BTC"]))

    assert result["rows"][0]["symbol"] == "BTC"
    assert result["rows"][0]["price"] == 64000.0


def test_asset_workspace_materializes_quote_before_asset_catalog_lookup():
    class ExpiringQuote:
        def __init__(self):
            self._price = Decimal("64000")
            self._change_24h = Decimal("1.5")
            self._volume = Decimal("1200")
            self._timestamp = datetime.now(timezone.utc)
            self.expired = False

        @property
        def price(self):
            if self.expired:
                raise RuntimeError("quote price expired after lookup")
            return self._price

        @property
        def change_24h(self):
            if self.expired:
                raise RuntimeError("quote change expired after lookup")
            return self._change_24h

        @property
        def volume(self):
            if self.expired:
                raise RuntimeError("quote volume expired after lookup")
            return self._volume

        @property
        def timestamp(self):
            if self.expired:
                raise RuntimeError("quote timestamp expired after lookup")
            return self._timestamp

        source_observed_at = None
        quote_currency = "USD"
        price_provider = "QA provider"

    quote = ExpiringQuote()
    service = object.__new__(WorkspaceDataService)
    service.session = SimpleNamespace(execute=AsyncMock())
    service.market = SimpleNamespace(get_latest_snapshot=AsyncMock(return_value=quote))
    service.macro = SimpleNamespace()
    service.technical = SimpleNamespace()
    service.scores = SimpleNamespace()
    service.users = SimpleNamespace()
    service.score_service = SimpleNamespace(
        get_master_score=AsyncMock(return_value=SimpleNamespace(dict=lambda: {"weights": {}, "date": None}))
    )
    service.intelligence = SimpleNamespace(get_market_intelligence=AsyncMock(
        side_effect=AssertionError("Retired intelligence must not run for a workspace")))
    service._market_rows = AsyncMock(return_value=[])
    service._macro_rows = AsyncMock(return_value=[])
    service._technical_rows = AsyncMock(return_value=[])
    service._daily_scores = AsyncMock(return_value=None)
    service._build_watchlist_payload = AsyncMock(return_value={"rows": []})

    class FakeAssetCatalogService:
        def __init__(self, _session):
            pass

        async def get_asset(self, _symbol):
            return {"asset_class": "etf" if _symbol == "SPY" else "crypto"}

        async def get_assets(self, _symbols):
            quote.expired = True
            return {
                "BTC": {"display_name": "Bitcoin", "asset_class": "crypto"},
                "SPY": {"display_name": "SPDR S&P 500 ETF", "asset_class": "etf", "quote_currency": "USD"},
            }

    with patch("backend.services.workspace_data_service.AssetCatalogService", FakeAssetCatalogService):
        result = asyncio.run(service.get_asset_workspace(7, "BTC", "day", "day", "day", ["BTC"]))

    assert result["quote"]["price"] == 64000.0
    assert result["quote"]["change_24h"] == 1.5
    assert result["quote"]["volume"] == 1200.0
    assert result["quote"]["quote_currency"] == "USD"
    assert "regime" not in result
    assert "finn" not in result
    service.intelligence.get_market_intelligence.assert_not_awaited()
    for method in (service._market_rows, service._macro_rows, service._technical_rows):
        assert method.await_args.kwargs["asset_class"] == "crypto"
    service.market.get_latest_snapshot.assert_awaited_once_with("BTC")
    assert service._build_watchlist_payload.await_args.kwargs["quote_map"]["BTC"]["price"] == 64000.0

    # Legacy ETF quotes can have a price and source moment but no stored currency.
    quote.expired = False
    quote.quote_currency = None
    with patch("backend.services.workspace_data_service.AssetCatalogService", FakeAssetCatalogService):
        etf_result = asyncio.run(service.get_asset_workspace(7, "SPY", "day", "day", "day", ["SPY"]))
    assert etf_result["quote"]["price"] == 64000.0
    assert etf_result["quote"]["quote_currency"] == "USD"


def test_watchlist_reuses_only_matching_owner_and_symbol_assessment(monkeypatch):
    assessed = []

    class FakeMatchService:
        def __init__(self, _session, *, daily_rows):
            self.daily_rows = daily_rows

        async def for_asset(self, user_id, symbol, *, setups):
            assessed.append((user_id, symbol, setups))
            row = self.daily_rows.get(symbol) or {}
            return {"benchmark_score": 20, "source_status": "stale_scores" if row else "available",
                    "as_of": row.get("report_date")}

    monkeypatch.setattr("backend.services.setup_market_match_service.SetupMarketMatchService", FakeMatchService)
    service = object.__new__(WorkspaceDataService)
    service.session = object()
    service.scores = SimpleNamespace(fetch_daily_scores_batch=AsyncMock(return_value={}))
    service._resolve_quote_map = AsyncMock(side_effect=AssertionError("quotes already fetched"))
    selected = {"benchmark_score": 80, "source_status": "available", "as_of": None}
    quotes = {"BTC": {"price": 50000, "change_24h": 1, "timestamp": None}}

    result = asyncio.run(service._build_watchlist_payload(
        7, ["BTC", "ETH"], asset_catalog={}, quote_map=quotes,
        selected_assessment=(7, "BTC", selected, None),
    ))
    assert [(row["symbol"], row["score"]) for row in result["rows"]] == [("BTC", 80), ("ETH", 20)]
    assert assessed == [(7, "ETH", [])]

    etf = asyncio.run(service._build_watchlist_payload(
        7, ["SPY"],
        asset_catalog={"SPY": {"asset_class": "etf", "quote_currency": "USD"}},
        quote_map={"SPY": {"price": 754.25, "quote_currency": None, "timestamp": None}},
        selected_assessment=(7, "SPY", selected, None),
    ))
    assert etf["rows"][0]["price"] == 754.25
    assert etf["rows"][0]["quote_currency"] == "USD"

    asyncio.run(service._build_watchlist_payload(
        8, ["BTC"], asset_catalog={}, quote_map=quotes,
        selected_assessment=(7, "BTC", selected, None),
    ))
    assert assessed[-1] == (8, "BTC", [])

    service.scores.fetch_daily_scores_batch.return_value = {
        "BTC": {"report_date": date.today() - timedelta(days=1)}
    }
    stale = asyncio.run(service._build_watchlist_payload(
        7, ["BTC"], asset_catalog={}, quote_map=quotes,
        selected_assessment=(7, "BTC", selected, None),
    ))
    assert assessed[-1] == (7, "BTC", [])
    assert stale["rows"][0]["score_status"] == "stale_scores"
    assert stale["rows"][0]["score_freshness"]["as_of"] == str(date.today() - timedelta(days=1))

    calculated_at = datetime.now(timezone.utc)
    service.scores.fetch_daily_scores_batch.return_value = {
        "BTC": {"report_date": date.today(), "calculated_at": calculated_at}
    }
    current_assessment = {**selected, "as_of": date.today()}
    source_row = {"report_date": date.today(), "calculated_at": calculated_at}
    assessed_before = len(assessed)
    current = asyncio.run(service._build_watchlist_payload(
        7, ["BTC"], asset_catalog={}, quote_map=quotes,
        selected_assessment=(7, "BTC", current_assessment, source_row),
    ))
    assert current["rows"][0]["score"] == 80
    assert len(assessed) == assessed_before

    updated_source_row = {**source_row, "market_score": 10}
    asyncio.run(service._build_watchlist_payload(
        7, ["BTC"], asset_catalog={}, quote_map=quotes,
        selected_assessment=(7, "BTC", current_assessment, updated_source_row),
    ))
    assert len(assessed) == assessed_before + 1


def test_prefetched_workspace_asset_class_skips_isolated_scope_reads():
    async def check():
        for service_class in (MarketDataService, MacroDataService, TechnicalDataService):
            service = service_class(AsyncMock())
            service._get_asset_scope = AsyncMock(side_effect=AssertionError("nested asset lookup"))
            repository = SimpleNamespace(list_scope_configs=AsyncMock(return_value=[]))
            if isinstance(service, TechnicalDataService):
                service.repository = repository
            else:
                service.preference_repository = repository
            result = await service.resolve_effective_preferences(
                7, symbol="BTC", asset_class="crypto",
            )
            assert result["asset_class"] == "crypto"
            service._get_asset_scope.assert_not_awaited()
            repository.list_scope_configs.assert_awaited_once()

    asyncio.run(check())


def test_asset_catalog_read_failure_rolls_back_before_default_fallback():
    service = AssetCatalogService(AsyncMock())
    service.repository = SimpleNamespace(get_assets=AsyncMock(side_effect=RuntimeError("db read failed")))

    result = asyncio.run(service.get_assets(["btc", "ETH"]))

    service.session.rollback.assert_awaited_once()
    assert result["BTC"]["display_name"] == "Bitcoin"
    assert result["ETH"]["display_name"] == "Ethereum"


def test_asset_catalog_repository_rolls_back_before_legacy_query_after_primary_failure():
    class _Session:
        def __init__(self):
            self.rollback_calls = 0

        def in_transaction(self):
            return False

        async def rollback(self):
            self.rollback_calls += 1

    repo = AssetCatalogRepository(_Session())
    attempts = []

    async def _primary():
        attempts.append("primary")
        raise RuntimeError("extended query failed")

    async def _fallback():
        assert repo.session.rollback_calls == 1
        attempts.append("fallback")
        return [{"symbol": "BTC"}]

    result = asyncio.run(repo._with_legacy_fallback(primary=_primary, fallback=_fallback))

    assert result == [{"symbol": "BTC"}]
    assert attempts == ["primary", "fallback"]


def test_asset_catalog_repository_uses_savepoints_for_legacy_fallback_inside_transaction():
    class _NestedTxn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Session:
        def __init__(self):
            self.begin_nested_calls = 0

        def in_transaction(self):
            return True

        def begin_nested(self):
            self.begin_nested_calls += 1
            return _NestedTxn()

    repo = AssetCatalogRepository(_Session())
    attempts = []

    async def _primary():
        attempts.append("primary")
        raise RuntimeError("extended query failed")

    async def _fallback():
        attempts.append("fallback")
        return [{"symbol": "BTC"}]

    result = asyncio.run(repo._with_legacy_fallback(primary=_primary, fallback=_fallback))

    assert result == [{"symbol": "BTC"}]
    assert attempts == ["primary", "fallback"]
    assert repo.session.begin_nested_calls == 2


def test_asset_catalog_repository_does_not_materialize_a_transaction_proxy():
    class _Session:
        def in_transaction(self):
            return False

        def get_transaction(self):
            raise NotImplementedError("async proxy is unavailable")

    repo = AssetCatalogRepository(_Session())

    async def _value(value):
        return value

    result = asyncio.run(repo._with_legacy_fallback(
        primary=lambda: _value([{"symbol": "BTC"}]),
        fallback=lambda: _value([]),
    ))

    assert result == [{"symbol": "BTC"}]


def test_workspace_reads_do_not_parallelize_a_shared_async_session():
    asset_source = inspect.getsource(WorkspaceDataService.get_asset_workspace)
    watchlist_source = inspect.getsource(WorkspaceDataService.get_watchlist)

    assert "asyncio.gather" not in asset_source
    assert "asyncio.gather" not in watchlist_source


def test_frontend_workspace_reads_are_centralized_and_ai_is_explicit():
    root = Path(__file__).resolve().parents[4]
    workspace = (
        root
        / "frontend"
        / "trading-tool-frontend"
        / "components"
        / "workspaces"
        / "asset"
        / "AssetWorkspaceV3.jsx"
    ).read_text()
    hook = (
        root
        / "frontend"
        / "trading-tool-frontend"
        / "hooks"
        / "useAssetWorkspaceData.js"
    ).read_text()

    assert "useAssetWorkspaceData" in workspace
    assert "fetchLatestPrice" not in workspace
    assert "getDailyScores" not in workspace
    assert "useOverviewSnapshot" not in workspace
    assert "workspace?.quote" in workspace
    assert "assetLive?.as_of ? formatAmsterdamTimestamp(assetLive.as_of, locale) : null" in workspace
    assert "assetLive?.as_of || workspace?.generated_at" not in workspace
    assert "fetchAssetWorkspace" in hook
    assert "watchlistSymbols" in hook
    assert "fetchWorkspaceWatchlist" not in hook
    assert "assistantChat" not in hook
    assert "openFinnContext({" not in workspace
    assert "onClick={requestFinnContext}" not in workspace
    assert "requestIndicatorContext" not in workspace


def test_each_explicit_review_flow_uses_one_ai_request():
    root = Path(__file__).resolve().parents[4] / "frontend" / "trading-tool-frontend"
    review_surfaces = [
        root / "components" / "strategy" / "StrategyCard.jsx",
    ]

    for surface in review_surfaces:
        source = surface.read_text()
        assert source.count("assistantChat(") == 1, surface
        assert "Promise.all([\n          assistantChat(" not in source

    plan_workflow = (root / "components" / "workflows" / "MyPlanWorkflow.jsx").read_text()
    assert "openFinnContext({" in plan_workflow
    assert "assistantChat(" not in plan_workflow

    order_preview = (root / "components" / "bot" / "OrderPreviewModal.jsx").read_text()
    assert "assistantChat(" not in order_preview
