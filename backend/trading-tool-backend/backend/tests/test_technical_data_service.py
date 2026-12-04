import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services.technical_data_service import TechnicalDataService
from backend.schemas.market_provider_schema import AssetRecord, OHLCVCandleDTO
from backend.utils.technical_interpreter import calculate_rsi
from backend.services.providers.twelve_data_technical_indicator_adapter import TechnicalSourceRateLimited
from backend.api.technical_data_api import add_technical_indicator as add_technical_indicator_api


@pytest.fixture(autouse=True)
def scoring_rules_already_configured(monkeypatch):
    # These provider and persistence tests exercise indicators with a valid
    # score policy; the missing-policy rejection is covered separately.
    monkeypatch.setattr(TechnicalDataService, "_require_scoring_rules", AsyncMock())


def test_missing_score_rule_rejects_indicator_before_preference_is_saved():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        get_indicator_config=AsyncMock(return_value=None),
        ensure_user_config=AsyncMock(),
    )
    service._get_asset_scope = AsyncMock(return_value={"asset_class": "crypto"})
    service._require_scoring_rules = AsyncMock(side_effect=ValueError("indicator_score_rules_unavailable"))
    service._fetch_indicator_value = AsyncMock()

    with pytest.raises(ValueError, match="indicator_score_rules_unavailable"):
        asyncio.run(service.add_technical_indicator("ADX", 7, symbol="BTC"))

    service.repository.ensure_user_config.assert_not_awaited()
    service._fetch_indicator_value.assert_not_awaited()


def _binance_rsi_candles(*, current_close=40.0, include_today=True):
    today = datetime.now(timezone.utc).date()
    closes = [100.0 + (index % 7) - index * 0.1 for index in range(399)]
    if include_today:
        closes.append(current_close)
    candles = []
    for offset, close in enumerate(closes):
        day = today - timedelta(days=len(closes) - 1 - offset + (0 if include_today else 1))
        candles.append(OHLCVCandleDTO(
            symbol="BTC", provider="binance", provider_symbol="BTCUSDT",
            timeframe="1d", open=close, high=close, low=close, close=close,
            period_start=datetime.combine(day, datetime.min.time(), timezone.utc),
        ))
    return candles


def test_crypto_rsi_uses_live_open_binance_candle_and_long_history():
    candles = _binance_rsi_candles(current_close=60.0)
    trade_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    provider = SimpleNamespace(
        provider_name="binance", fetch_candles=AsyncMock(return_value=candles),
        fetch_latest_trade=AsyncMock(return_value={
            "provider_symbol": "BTCUSDT", "price": 40.0, "observed_at": trade_at,
        }),
    )
    session = SimpleNamespace(execute=AsyncMock(side_effect=AssertionError("no stored snapshots")))
    service = TechnicalDataService(session)
    service.market_provider_registry = SimpleNamespace(resolve_for_asset=lambda _: provider)
    asset = AssetRecord(symbol="BTC", display_name="Bitcoin", asset_class="crypto",
                        primary_provider="binance", provider_symbol="BTCUSDT", quote_currency="USDT")

    reading = asyncio.run(service._rsi_from_live_market_candles(asset))

    assert reading["value"] == calculate_rsi([candle.close for candle in candles[:-1]] + [40.0])
    assert reading["value"] < calculate_rsi([candle.close for candle in candles[:-1]])
    assert reading["observed_at"] == trade_at
    provider.fetch_candles.assert_awaited_once_with(asset, "1d", limit=400)
    provider.fetch_latest_trade.assert_awaited_once_with(asset)
    session.execute.assert_not_awaited()


def test_crypto_rsi_accepts_trade_that_arrives_during_network_fetch():
    async def delayed_trade(_asset):
        trade_at = datetime.now(timezone.utc)
        await asyncio.sleep(0.02)
        return {"provider_symbol": "BTCUSDT", "price": 40.0, "observed_at": trade_at}

    provider = SimpleNamespace(
        provider_name="binance",
        fetch_candles=AsyncMock(return_value=_binance_rsi_candles()),
        fetch_latest_trade=delayed_trade,
    )
    service = TechnicalDataService(AsyncMock())
    service.market_provider_registry = SimpleNamespace(resolve_for_asset=lambda _: provider)
    asset = AssetRecord(symbol="BTC", display_name="Bitcoin", asset_class="crypto",
                        primary_provider="binance", provider_symbol="BTCUSDT", quote_currency="USDT")

    reading = asyncio.run(service._rsi_from_live_market_candles(asset))
    assert reading["observed_at"] <= datetime.now(timezone.utc)


def test_crypto_rsi_rejects_missing_live_day_instead_of_reusing_old_score():
    provider = SimpleNamespace(
        provider_name="binance",
        fetch_candles=AsyncMock(return_value=_binance_rsi_candles(include_today=False)),
        fetch_latest_trade=AsyncMock(return_value={
            "provider_symbol": "BTCUSDT", "price": 40.0,
            "observed_at": datetime.now(timezone.utc),
        }),
    )
    service = TechnicalDataService(AsyncMock())
    service.market_provider_registry = SimpleNamespace(resolve_for_asset=lambda _: provider)
    asset = AssetRecord(symbol="BTC", display_name="Bitcoin", asset_class="crypto",
                        primary_provider="binance", provider_symbol="BTCUSDT", quote_currency="USDT")

    with pytest.raises(ValueError, match="Geen actuele dagkaars"):
        asyncio.run(service._rsi_from_live_market_candles(asset))


@pytest.mark.parametrize("trade", [
    {"provider_symbol": "BTCEUR", "price": 40.0, "observed_at": datetime.now(timezone.utc)},
    {"provider_symbol": "BTCUSDT", "price": 40.0,
     "observed_at": datetime.now(timezone.utc) - timedelta(minutes=16)},
    {"provider_symbol": "BTCUSDT", "price": 40.0, "observed_at": None},
])
def test_crypto_rsi_requires_recent_trade_from_exact_pair(trade):
    provider = SimpleNamespace(
        provider_name="binance",
        fetch_candles=AsyncMock(return_value=_binance_rsi_candles()),
        fetch_latest_trade=AsyncMock(return_value=trade),
    )
    service = TechnicalDataService(AsyncMock())
    service.market_provider_registry = SimpleNamespace(resolve_for_asset=lambda _: provider)
    asset = AssetRecord(symbol="BTC", display_name="Bitcoin", asset_class="crypto",
                        primary_provider="binance", provider_symbol="BTCUSDT", quote_currency="USDT")

    with pytest.raises(ValueError, match="Geen recente geverifieerde trade"):
        asyncio.run(service._rsi_from_live_market_candles(asset))


def test_crypto_rsi_uses_venue_candles_instead_of_stored_market_history(monkeypatch):
    service = TechnicalDataService(AsyncMock())
    service._rsi_from_live_market_candles = AsyncMock(return_value={
        "value": 54.0, "observed_at": datetime.now(timezone.utc),
    })
    service.provider_registry = SimpleNamespace(resolve_for_asset=lambda *_: (
        _ for _ in ()).throw(AssertionError("provider must not be called"))
    )

    class _Catalog:
        def __init__(self, _session):
            pass

        async def get_asset(self, _symbol):
            return {"symbol": "ETH", "display_name": "Ethereum", "asset_class": "crypto"}

    monkeypatch.setattr("backend.services.technical_data_service.AssetCatalogService", _Catalog)

    reading = asyncio.run(service._fetch_indicator_value(
        name="rsi", source="twelve_data", link="twelve_data:rsi", symbol="ETH",
    ))

    assert reading["value"] == 54.0
    service._rsi_from_live_market_candles.assert_awaited_once()


def test_get_all_technical_indicators_merges_canonical_catalog_with_db_rows():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        get_all_indicators=AsyncMock(
            return_value=[
                {"name": "rsi", "display_name": "RSI"},
                {"name": "legacy_indicator", "display_name": "Legacy Indicator"},
            ]
        )
    )

    async def run():
        return await service.get_all_indicators()

    rows = asyncio.run(run())
    names = {row["name"] for row in rows}

    assert "rsi" in names
    assert "ma_50" in names
    assert "ma_200" in names
    assert "ema_20_gap_pct" in names
    assert "ema_50_gap_pct" in names
    assert "macd_hist_pct" in names
    assert "atr_pct" in names
    assert "adx" in names
    assert "legacy_indicator" in names


def test_add_technical_indicator_uses_canonical_twelve_data_config_when_db_row_is_stale():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        ensure_user_config=AsyncMock(),
        get_indicator_config=AsyncMock(
            return_value=SimpleNamespace(
                name="adx",
                source="legacy",
                link="https://stale.example/adx",
                display_name="Old ADX",
                active=True,
            )
        ),
        add_indicator=AsyncMock(
            return_value=SimpleNamespace(
                id=17,
                value=23.4,
                score=61.0,
                advies="constructief",
                uitleg="ok",
            )
        ),
    )
    service._score_indicator_with_fallback = lambda **_: {
        "score": 61,
        "trend": "constructief",
        "interpretation": "ok",
        "action": "watch",
    }

    fetch_calls = []

    async def fake_fetch_indicator_value(**kwargs):
        fetch_calls.append(kwargs)
        return {"value": 23.4, "observed_at": datetime(2026, 10, 2)}

    service._fetch_indicator_value = fake_fetch_indicator_value

    async def fake_get_asset(_symbol):
        return {"asset_class": "crypto"}

    async def run():
        from unittest.mock import patch

        with patch("backend.services.technical_data_service.AssetCatalogService") as asset_catalog_cls, patch(
            "backend.services.technical_data_service.mark_step_completed",
            AsyncMock(),
        ):
            asset_catalog_cls.return_value.get_asset = AsyncMock(side_effect=fake_get_asset)
            return await service.add_technical_indicator("ADX", 7, symbol="BTC")

    result = asyncio.run(run())

    service.repository.ensure_user_config.assert_awaited_once_with(
        7,
        "adx",
        symbol="BTC",
        asset_class="crypto",
    )
    assert fetch_calls == [
        {
            "name": "adx",
            "source": "twelve_data",
            "link": "twelve_data:adx",
            "symbol": "BTC",
        }
    ]
    assert result["id"] == 17
    assert result["score"] == 61.0
    assert service.repository.add_indicator.await_args.kwargs["observed_at"] == datetime(2026, 10, 2)


def test_rate_limited_user_add_keeps_configuration_without_inventing_a_score():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        ensure_user_config=AsyncMock(),
        get_indicator_config=AsyncMock(return_value=None),
        add_indicator=AsyncMock(),
    )
    service._get_asset_scope = AsyncMock(return_value={"asset_class": "stock"})
    service._fetch_indicator_value = AsyncMock(side_effect=TechnicalSourceRateLimited())

    result = asyncio.run(service.add_technical_indicator("MA 200", 7, symbol="AAPL"))

    assert result["status"] == "pending_source"
    assert result["value"] is None
    assert result["score"] is None
    service.repository.ensure_user_config.assert_awaited_once_with(
        7, "ma_200", symbol="AAPL", asset_class="stock",
    )
    service.repository.add_indicator.assert_not_awaited()


def test_rate_limited_refresh_remains_a_failed_read():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        get_indicator_config=AsyncMock(return_value=None),
        add_indicator=AsyncMock(),
    )
    service._get_asset_scope = AsyncMock(return_value={"asset_class": "stock"})
    service._fetch_indicator_value = AsyncMock(side_effect=TechnicalSourceRateLimited())

    try:
        asyncio.run(service._add_technical_indicator(
            "MA 200", 7, symbol="AAPL", persist_preference=False,
        ))
    except TechnicalSourceRateLimited:
        pass
    else:
        raise AssertionError("A refresh must not report a rate-limited read as synced")

    service.repository.add_indicator.assert_not_awaited()


def test_rate_limited_add_api_commits_pending_configuration():
    from unittest.mock import patch

    session = AsyncMock()
    request = SimpleNamespace(json=AsyncMock(return_value={
        "indicator": "MA 200", "symbol": "AAPL",
    }))
    service = SimpleNamespace(add_technical_indicator=AsyncMock(return_value={
        "status": "pending_source", "indicator": "ma_200", "score": None,
    }))

    async def run():
        with patch("backend.api.technical_data_api.TechnicalDataService", return_value=service):
            return await add_technical_indicator_api(
                request, current_user={"id": 7}, session=session,
            )

    result = asyncio.run(run())
    assert result["status"] == "pending_source"
    assert result["score"] is None
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


def test_resolve_effective_preferences_returns_empty_without_user_scope_rows():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        list_scope_configs=AsyncMock(return_value=[]),
    )

    async def fake_get_asset(_symbol):
        return {"asset_class": "crypto"}

    async def run():
        from unittest.mock import patch

        with patch("backend.services.technical_data_service.AssetCatalogService") as asset_catalog_cls:
            asset_catalog_cls.return_value.get_asset = AsyncMock(side_effect=fake_get_asset)
            return await service.resolve_effective_preferences(7, symbol="BTC")

    result = asyncio.run(run())

    assert result["scope"] == "empty"
    assert result["symbol"] == "BTC"
    assert result["asset_class"] == "crypto"
    assert result["rows"] == []


def test_bootstrap_preferences_clears_scope_instead_of_creating_defaults():
    service = TechnicalDataService(AsyncMock())
    service.repository = SimpleNamespace(
        replace_scope_configs=AsyncMock(return_value=[]),
    )

    async def fake_get_asset(_symbol):
        return {"asset_class": "crypto"}

    async def run():
        from unittest.mock import patch

        with patch("backend.services.technical_data_service.AssetCatalogService") as asset_catalog_cls:
            asset_catalog_cls.return_value.get_asset = AsyncMock(side_effect=fake_get_asset)
            return await service.bootstrap_preferences(7, symbol="BTC", scope="symbol")

    result = asyncio.run(run())

    service.repository.replace_scope_configs.assert_awaited_once_with(
        7,
        [],
        symbol="BTC",
        asset_class="crypto",
    )
    assert result["rows"] == []


def test_add_technical_indicator_uses_isolated_asset_scope_lookup(monkeypatch):
    outer_session = AsyncMock(name="outer_session")
    isolated_session = AsyncMock(name="isolated_session")
    service = TechnicalDataService(outer_session)
    service.repository = SimpleNamespace(
        ensure_user_config=AsyncMock(),
        get_indicator_config=AsyncMock(
            return_value=SimpleNamespace(
                name="rsi",
                source="twelve_data",
                link="twelve_data:rsi",
                display_name="RSI",
                active=True,
            )
        ),
        add_indicator=AsyncMock(
            return_value=SimpleNamespace(
                id=9,
                value=54.0,
                score=62.0,
                advies="constructief",
                uitleg="ok",
            )
        ),
    )
    service._score_indicator_with_fallback = lambda **_: {
        "score": 62,
        "trend": "constructief",
        "interpretation": "ok",
        "action": "watch",
    }
    service._fetch_indicator_value = AsyncMock(return_value={"value": 54.0})

    class _FactoryContext:
        async def __aenter__(self):
            return isolated_session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(
        "backend.services.technical_data_service.async_session_factory",
        lambda: _FactoryContext(),
    )

    async def fake_get_asset(symbol):
        assert symbol == "BTC"
        return {"asset_class": "crypto"}

    async def run():
        from unittest.mock import patch

        with patch("backend.services.technical_data_service.AssetCatalogService") as asset_catalog_cls, patch(
            "backend.services.technical_data_service.mark_step_completed",
            AsyncMock(),
        ):
            asset_catalog_cls.return_value.get_asset = AsyncMock(side_effect=fake_get_asset)
            return await service.add_technical_indicator("RSI", 7, symbol="BTC")

    result = asyncio.run(run())

    assert result["id"] == 9
    service.repository.ensure_user_config.assert_awaited_once_with(
        7,
        "rsi",
        symbol="BTC",
        asset_class="crypto",
    )
    isolated_session.rollback.assert_awaited()
    outer_session.rollback.assert_not_awaited()


def test_technical_asset_scope_falls_back_when_isolated_session_factory_fails(monkeypatch):
    service = TechnicalDataService(AsyncMock())

    class _FailingFactoryContext:
        async def __aenter__(self):
            raise RuntimeError("factory boom")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(
        "backend.services.technical_data_service.async_session_factory",
        lambda: _FailingFactoryContext(),
    )

    async def run():
        from unittest.mock import patch

        with patch("backend.services.technical_data_service.AssetCatalogService") as asset_catalog_cls:
            asset_catalog_cls.return_value._fallback_asset.return_value = {"asset_class": "crypto"}
            return await service._get_asset_scope("BTC")

    result = asyncio.run(run())

    assert result == {"asset_class": "crypto"}
