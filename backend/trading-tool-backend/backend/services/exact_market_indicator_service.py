"""Materialize owner-selected indicators from one verified trading pair."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta, timezone
from math import isfinite

from sqlalchemy import and_, or_, select, text

from backend.domain.exact_market_technical import calculate_exact_market_technical
from backend.infrastructure.models import (
    MarketData, MarketDataIndicator, TechnicalDataIndicator, UserIndicatorConfig,
)
from backend.services.trading_market_service import TradingMarket
from backend.services.pair_indicator_config_service import effective_pair_configs
from backend.schemas.market_provider_schema import AssetRecord
from backend.services.technical_data_service import TechnicalDataService
from backend.utils.scoring_utils import normalize_indicator_name, score_exact_market_measurement

PAIR_MATERIALIZATION_LOCK_NAMESPACE = 271025


class ExactMarketIndicatorService:
    def __init__(self, session):
        self.session = session

    async def _configured_owners(self, market: TradingMarket, owner_ids: set[int] | None = None,
                                 *, only_owner: bool = False) -> dict[int, dict[str, set[str]]]:
        # A watched pair needs its own readings even before the owner creates a
        # plan or pair-specific indicator configuration. Base indicator choices
        # carry over unless this pair has been isolated.
        owner_ids = set(owner_ids or ())
        if not only_owner:
            owners_result = await self.session.execute(text("""
                SELECT user_id FROM setups WHERE market_id = :market_id
                UNION
                SELECT user_id FROM watchlists WHERE market_id = :market_id
            UNION
            SELECT w.user_id FROM watchlists w
            JOIN asset_catalog a ON a.symbol = :asset_symbol
            WHERE w.symbol = :asset_symbol AND w.market_id IS NULL
              AND a.quote_currency = :quote_currency
            """), {"market_id": market.id, "asset_symbol": market.asset_symbol,
                    "quote_currency": market.quote_currency})
            owner_ids.update(int(row[0]) for row in owners_result.fetchall())
            configured_result = await self.session.execute(select(UserIndicatorConfig.user_id).where(
                UserIndicatorConfig.market_id == market.id,
            ).distinct())
            owner_ids.update(int(row[0]) for row in configured_result.all())
            if owner_ids:
                eligible = await self.session.execute(text("""
                    SELECT id FROM users
                    WHERE id = ANY(CAST(:ids AS integer[]))
                      AND COALESCE(ai_preferences->>'qa_fixture', '')
                          <> 'manual_trade_temporary_v1'
                """), {"ids": sorted(owner_ids)})
                owner_ids = {int(row[0]) for row in eligible.all()}
        if not owner_ids:
            return {}
        result = await self.session.execute(select(UserIndicatorConfig).where(
            UserIndicatorConfig.user_id.in_(owner_ids),
            UserIndicatorConfig.symbol == market.asset_symbol,
            or_(UserIndicatorConfig.market_id == market.id,
                and_(UserIndicatorConfig.market_id.is_(None), text("""
                    NOT EXISTS (SELECT 1 FROM user_market_benchmark_weights w
                    WHERE w.user_id=user_indicator_configs.user_id
                      AND w.market_id=:chosen_market_id AND w.indicators_isolated=TRUE)
                """).bindparams(chosen_market_id=market.id))),
            UserIndicatorConfig.category.in_(("market", "technical")),
        ))
        by_owner: dict[int, dict[str, set[str]]] = {
            owner_id: {"market": set(), "technical": set()} for owner_id in owner_ids
        }
        for config in effective_pair_configs(result.scalars().all()).values():
            by_owner[int(config.user_id)][str(config.category)].add(
                normalize_indicator_name(config.indicator))
        return by_owner

    async def _live_rsi_reading(self, market: TradingMarket) -> dict:
        if (str(market.provider or "").lower() != "binance"
                or str(market.venue or "").upper() != "BINANCE"
                or str(market.provider_symbol or "").upper()
                    != f"{market.asset_symbol}{market.quote_currency}".upper()):
            raise ValueError("exact_market_rsi_source_invalid")
        asset = AssetRecord(
            symbol=market.asset_symbol,
            display_name=market.asset_symbol,
            asset_class="crypto",
            provider=market.provider,
            primary_provider=market.provider,
            fallback_provider=None,
            provider_symbol=market.provider_symbol,
            exchange=market.venue,
            quote_currency=market.quote_currency,
        )
        return await TechnicalDataService(self.session)._rsi_from_live_market_candles(asset)

    async def _source_values(self, market: TradingMarket, *, include_live_rsi: bool = False,
                             live_rsi_reading: dict | None = None) -> tuple[dict, dict, datetime | None, datetime | dict | None]:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        latest = (await self.session.execute(select(MarketData).where(
            MarketData.market_id == market.id,
            MarketData.source_observed_at.is_not(None),
            MarketData.source_observed_at <= now,
        ).order_by(MarketData.source_observed_at.desc(), MarketData.id.desc()).limit(1))).scalars().first()
        if latest is None:
            return {}, {}, None, None
        market_values = {"price": latest.price, "volume": latest.volume,
                         "change_24h": latest.change_24h}
        today = datetime.combine(now.date(), time.min)
        result = await self.session.execute(select(MarketData).where(
            MarketData.market_id == market.id,
            MarketData.source_observed_at >= today - timedelta(days=400),
            MarketData.source_observed_at < today,
            MarketData.price.is_not(None),
        ).order_by(MarketData.source_observed_at, MarketData.id))
        by_day = {}
        for row in result.scalars().all():
            moment = row.source_observed_at
            if moment and all(value is not None for value in (row.high, row.low, row.price)):
                by_day[moment.date()] = {"high": row.high, "low": row.low,
                                         "close": row.price, "observed_at": moment}
        candles = [by_day[day] for day in sorted(by_day)]
        technical_values = calculate_exact_market_technical(candles)
        technical_moment = candles[-1]["observed_at"] if candles else None
        if include_live_rsi:
            # Completed candles still supply the other technical indicators.
            # RSI on a 24/7 pair follows the venue's current open day and uses
            # the last trade's timestamp, never a new receipt timestamp.
            technical_values.pop("rsi", None)
            if live_rsi_reading is not None:
                technical_values["rsi"] = live_rsi_reading["value"]
                technical_moment = {"_default": technical_moment,
                                    "rsi": live_rsi_reading["observed_at"]}
        return market_values, technical_values, latest.source_observed_at, technical_moment

    async def _upsert_reading(self, model, *, market: TradingMarket, user_id: int,
                              name: str, value: float, observed_at: datetime,
                              scored: dict) -> None:
        # PostgreSQL columns are naive UTC. Compare and persist in that form
        # even when the venue supplies a timezone-aware trade timestamp.
        observed_at = observed_at.astimezone(timezone.utc).replace(tzinfo=None) if observed_at.tzinfo else observed_at
        column = model.name if model is MarketDataIndicator else model.indicator
        existing = (await self.session.execute(select(model).where(
            model.user_id == user_id, model.market_id == market.id,
            column == name,
        ).order_by(model.source_observed_at.desc(), model.id.desc()).limit(1)
          .with_for_update())).scalars().first()
        fields = {"value": value, "score": scored.get("score"),
                  "source_observed_at": observed_at, "timestamp": observed_at}
        if model is MarketDataIndicator:
            fields.update({"trend": scored.get("trend"),
                           "interpretation": scored.get("interpretation"),
                           "action": scored.get("action")})
        else:
            fields.update({"advies": scored.get("trend"),
                           "uitleg": scored.get("interpretation")})
        if (existing is not None and existing.source_observed_at is not None
                and existing.source_observed_at > observed_at):
            # Shared source refresh and owner repair can overlap. Never let
            # a repair based on an older quote replace the newer row.
            return
        if (existing is not None and existing.source_observed_at is not None
                and existing.source_observed_at.date() == observed_at.date()):
            for key, field_value in fields.items():
                setattr(existing, key, field_value)
            return
        self.session.add(model(
            user_id=user_id, symbol=market.asset_symbol, market_id=market.id,
            **({"name": name} if model is MarketDataIndicator else {"indicator": name}),
            **fields,
        ))

    async def materialize(self, market: TradingMarket, owner_ids: set[int] | None = None,
                          *, only_owner: bool = False,
                          live_rsi_reading: dict | None = None) -> dict:
        # Shared refresh and owner repair may run on different Celery queues.
        # Serialize pair writes before reading sources or looking for existing
        # indicator rows, including the first insert for a new owner.
        await self.session.execute(text(
            "SELECT pg_advisory_xact_lock(:namespace, :market_id)"),
            {"namespace": PAIR_MATERIALIZATION_LOCK_NAMESPACE,
             "market_id": market.id},
        )
        owners = await self._configured_owners(market, owner_ids, only_owner=only_owner)
        if only_owner:
            owners = {owner_id: owners[owner_id] for owner_id in (owner_ids or set())
                      if owner_id in owners}
        if not owners:
            await self.session.commit()
            return {"market_id": market.id, "owners": [], "written": 0}
        include_live_rsi = any("rsi" in categories["technical"] for categories in owners.values())
        market_values, technical_values, market_at, technical_at = await self._source_values(
            market, include_live_rsi=include_live_rsi,
            live_rsi_reading=live_rsi_reading)
        written = 0
        for user_id, categories in owners.items():
            for category, values, observed_at, model in (
                ("market", market_values, market_at, MarketDataIndicator),
                ("technical", technical_values, technical_at, TechnicalDataIndicator),
            ):
                if observed_at is None:
                    continue
                for name in categories[category]:
                    raw = values.get(name)
                    if raw is None:
                        continue
                    source_at = observed_at.get(name, observed_at.get("_default")) if isinstance(observed_at, dict) else observed_at
                    if source_at is None:
                        continue
                    value = float(raw)
                    if not isfinite(value):
                        continue
                    scored = await asyncio.to_thread(
                        score_exact_market_measurement, category, name, value,
                        user_id, market.asset_symbol, market.id)
                    await self._upsert_reading(
                        model, market=market, user_id=user_id, name=name,
                        value=value, observed_at=source_at, scored=scored)
                    written += 1
        await self.session.commit()
        return {"market_id": market.id, "owners": sorted(owners), "written": written}
