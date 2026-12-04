import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from backend.services.finn_v2_freshness_service import FinnV2FreshnessService
from backend.services.finn_v2_tool_adapters.technical_tool_adapter import TechnicalToolAdapter
from backend.services.finn_v2_tool_adapters.macro_tool_adapter import MacroToolAdapter, _display_value
from backend.services.finn_v2_tool_adapters.market_tool_adapter import MarketToolAdapter
from backend.services.finn_v2_tool_adapters.display_source_moment import (
    amsterdam_source_moment, display_source_moment,
)
from backend.services.finn_v2_responses_read_executor import FinnResponsesReadExecutor
from backend.utils.scoring_utils import score_source_is_fresh


def test_display_source_moment_uses_utc_for_database_and_offset_times():
    naive_database_time = datetime(2026, 11, 6, 8, 59, 25, 987654)
    offset_time = datetime.fromisoformat("2026-11-06T09:59:25.987654+01:00")

    assert display_source_moment(naive_database_time) == datetime(2026, 11, 6, 8, 59, 25, tzinfo=timezone.utc)
    assert display_source_moment(offset_time) == datetime(2026, 11, 6, 8, 59, 25, tzinfo=timezone.utc)
    assert display_source_moment(offset_time.isoformat()) == "2026-11-06T08:59:25+00:00"
    assert amsterdam_source_moment(naive_database_time) == "2026-11-06 09:59:25 CET"
    assert amsterdam_source_moment(datetime(2026, 7, 6, 8, 59, 25)) == "2026-07-06 10:59:25 CEST"


def test_freshness_service_marks_market_data_stale_after_threshold():
    service = FinnV2FreshnessService()
    stale = datetime.now(timezone.utc) - timedelta(seconds=901)
    fresh = datetime.now(timezone.utc) - timedelta(seconds=100)

    assert service.freshness_for("read_market_snapshot", stale) == "stale"
    assert service.freshness_for("read_market_snapshot", fresh) == "fresh"


def test_market_snapshot_uses_provider_source_moment_not_receipt_time():
    adapter = MarketToolAdapter(None)
    now = datetime.now(timezone.utc)
    observed = now - timedelta(minutes=4)

    async def latest(_asset):
        return SimpleNamespace(symbol="ETH", price=2500, change_24h=1,
                               volume=100, timestamp=now,
                               source_observed_at=observed,
                               quote_currency="USDT", price_provider="binance")

    adapter.repository.get_latest_quoted_snapshot = latest
    result = asyncio.run(adapter.execute(asset="ETH", user_id=1))
    assert result["as_of"] == observed.replace(microsecond=0)
    assert result["data"].source_observed_at == observed.replace(microsecond=0)
    assert result["data"].quote_currency == "USDT"
    assert FinnV2FreshnessService().freshness_for("read_market_snapshot", result["as_of"]) == "fresh"

    async def missing_source(_asset):
        return SimpleNamespace(symbol="ETH", price=2500, change_24h=1,
                               volume=100, timestamp=now, source_observed_at=None)

    adapter.repository.get_latest_quoted_snapshot = missing_source
    missing = asyncio.run(adapter.execute(asset="ETH", user_id=1))
    assert missing["as_of"] is None
    assert FinnV2FreshnessService().freshness_for("read_market_snapshot", missing["as_of"]) == "unknown"


def test_responses_read_exposes_typed_aapl_direction_and_withholds_mismatched_quote():
    now = datetime.now(timezone.utc)
    results = [
        {"scope": "read_market_snapshot", "status": "completed",
         "data": {"symbol": "AAPL", "price": 346.61,
                  "quote_currency": "USD", "as_of": now.isoformat()}},
        {"scope": "read_linked_strategy", "status": "completed",
         "data": {"strategy_id": 130, "symbol": "AAPL", "entry": 347.14,
                  "price_currency": "USD", "price_currency_status": "confirmed"}},
    ]
    FinnResponsesReadExecutor._add_plan_price_comparisons(results)
    assert results[1]["data"]["market_price_comparison"]["relation_to_entry"] == "below"
    results[0]["data"]["quote_currency"] = "USDT"
    FinnResponsesReadExecutor._add_plan_price_comparisons(results)
    assert results[1]["data"]["market_price_comparison"]["status"] == "unavailable"


def test_responses_comparison_joins_separate_plan_and_market_reads():
    now = datetime.now(timezone.utc)
    plan_read = {"scope": "read_linked_strategy", "status": "completed", "data": {
        "setup_id": 8, "strategy_id": 130, "symbol": "AAPL", "entry": 347.14,
        "price_currency": "USD", "price_currency_status": "confirmed",
    }}
    market_read = {"scope": "read_market_snapshot", "status": "completed", "data": {
        "symbol": "AAPL", "price": 346.61, "quote_currency": "USD",
        "as_of": now.isoformat(),
    }}
    # These rows arrive from two separate Responses tool calls.
    assert FinnResponsesReadExecutor._current_plan_price_comparisons([plan_read])[0]["status"] == "unavailable"
    together = FinnResponsesReadExecutor._current_plan_price_comparisons([plan_read, market_read])
    assert together[0]["relation_to_entry"] == "below"
    market_read["data"]["quote_currency"] = "USDT"
    assert FinnResponsesReadExecutor._current_plan_price_comparisons([plan_read, market_read])[0]["status"] == "unavailable"
    market_read["data"]["quote_currency"] = "USD"
    invalid_later = {"scope": "read_market_snapshot", "status": "completed", "data": {
        "symbol": "AAPL", "price": 999.0, "quote_currency": "EUR",
        "as_of": (now + timedelta(seconds=1)).isoformat(),
    }}
    selected = FinnResponsesReadExecutor._current_plan_price_comparisons(
        [plan_read, market_read, invalid_later]
    )
    assert selected[0]["relation_to_entry"] == "below"


def test_freshness_service_returns_not_applicable_for_profile():
    service = FinnV2FreshnessService()

    assert service.freshness_for("read_profile", None) == "not_applicable"


def test_daily_score_report_uses_report_day_not_rolling_midnight_age():
    service = FinnV2FreshnessService()
    today = datetime.now(timezone.utc).date()
    for tool in ("read_asset_scores", "read_setup_market_matches"):
        assert service.freshness_for(tool, today) == "fresh"
        assert service.freshness_for(tool, today - timedelta(days=1)) == "stale"


def test_technical_snapshot_does_not_reuse_old_live_crypto_rsi_advice():
    observed = datetime.now(timezone.utc) - timedelta(hours=12)
    adapter = TechnicalToolAdapter(None)

    async def readings(_user_id, *, symbol):
        assert symbol == "ETH"
        return [SimpleNamespace(indicator="RSI", value=31.91, score=40,
                                advies="Koop", uitleg="Oude uitleg", timestamp=observed,
                                source_observed_at=observed)]

    adapter.service.get_day_indicators = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["freshness_status"] == "stale"
    assert result["data"].items[0].value == 31.91
    assert result["data"].items[0].score is None
    assert result["data"].items[0].source_status == "stale"
    assert result["data"].items[0].advice is None
    assert result["data"].items[0].explanation is None


def test_macro_snapshot_uses_score_2_source_window_for_dxy():
    observed = datetime.now(timezone.utc) - timedelta(hours=12)
    assert score_source_is_fresh("macro", "DXY", observed, symbol="ETH")
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        assert symbol == "ETH"
        return [SimpleNamespace(name="DXY", value=102.24, score=20,
                                trend=None, timestamp=observed,
                                source_observed_at=observed)]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["freshness_status"] == "fresh"
    assert result["data"].items[0].source_status == "fresh"
    assert result["data"].items[0].score == 20
    # No six-hour tool TTL may reclassify this measured macro source.
    assert FinnV2FreshnessService().freshness_for("read_macro_snapshot", observed) == "unknown"


def test_macro_snapshot_hides_binary_float_storage_noise():
    observed = datetime.now(timezone.utc).replace(microsecond=123456)
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        return [SimpleNamespace(name="DXY", value=102.13999938964844, score=20,
                                trend=None, timestamp=observed,
                                source_observed_at=observed)]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["data"].items[0].value == 102.14
    assert result["data"].items[0].source_observed_at == observed.replace(microsecond=0)
    assert result["data"].items[0].timestamp == observed.replace(microsecond=0)
    assert result["as_of"] == observed.replace(microsecond=0)


def test_macro_snapshot_dxy_matches_analysis_display_precision():
    observed = datetime.now(timezone.utc).replace(microsecond=987654)
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        return [SimpleNamespace(name="DXY", value=102.231, score=20,
                                trend=None, timestamp=observed,
                                source_observed_at=observed)]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["data"].items[0].value == 102.23
    assert result["data"].items[0].source_observed_at.isoformat().endswith("+00:00")
    assert "." not in result["data"].items[0].source_observed_at.isoformat()
    assert _display_value("DXY", 102.235) == 102.24


def test_macro_snapshot_keeps_individual_freshness_when_sources_differ():
    current = datetime.now(timezone.utc)
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        return [
            SimpleNamespace(name="DXY", value=102.24, score=20, trend=None,
                            timestamp=current, source_observed_at=current - timedelta(days=1)),
            SimpleNamespace(name="SP500", value=5500, score=80, trend=None,
                            timestamp=current, source_observed_at=current - timedelta(days=5)),
            SimpleNamespace(name="Inflation Rate", value=None, score=None, trend=None,
                            timestamp=current, source_observed_at=None),
        ]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    # A mixed macro snapshot has no single truthful source age.
    assert result["freshness_status"] == "unknown"
    assert [item.source_status for item in result["data"].items] == ["fresh", "stale", "unknown"]
    assert [item.score for item in result["data"].items] == [20, None, None]


def test_macro_snapshot_without_source_moment_is_unknown():
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        return [SimpleNamespace(name="DXY", value=102.24, score=20,
                                trend=None, timestamp=datetime.now(timezone.utc),
                                source_observed_at=None)]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["freshness_status"] == "unknown"
    assert result["data"].items[0].source_status == "unknown"
    assert result["data"].items[0].score is None


def test_macro_snapshot_preserves_monthly_release_window():
    observed = datetime.now(timezone.utc) - timedelta(days=30)
    assert score_source_is_fresh("macro", "Inflation Rate", observed, symbol="ETH")
    adapter = MacroToolAdapter(None)

    async def readings(_user_id, *, symbol):
        return [SimpleNamespace(name="Inflation Rate", value=2.4, score=50,
                                trend=None, timestamp=observed,
                                source_observed_at=observed)]

    adapter.repository.get_active_day_macro_data = readings
    result = asyncio.run(adapter.execute(user_id=1, asset="ETH"))
    assert result["freshness_status"] == "fresh"
    assert result["data"].items[0].source_status == "fresh"
    assert result["data"].items[0].score == 50
