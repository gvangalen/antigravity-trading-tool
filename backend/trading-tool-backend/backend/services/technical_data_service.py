import asyncio
import logging
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Dict, Any, List, Optional
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException
from backend.infrastructure.database import async_session_factory
from backend.domain.technical_indicator_catalog import (
    get_active_technical_indicator_definitions,
    get_technical_indicator_definition,
)
from backend.infrastructure.repositories.technical_data_repository import TechnicalDataRepository
from backend.schemas.market_provider_schema import AssetRecord
from backend.services.asset_catalog_service import AssetCatalogService
from backend.services.market_data_provider_registry import MarketDataProviderRegistry
from backend.services.technical_indicator_provider_registry import TechnicalIndicatorProviderRegistry
from backend.services.providers.twelve_data_technical_indicator_adapter import TechnicalSourceRateLimited
from backend.utils.technical_interpreter import calculate_rsi, fetch_technical_value
from backend.utils.technical_interpreter import normalize_technical_value_for_rules
from backend.utils.scoring_engine import score_indicator
from backend.utils.scoring_utils import normalize_indicator_name
from backend.utils.db import get_db_connection
from backend.services.onboarding_service import mark_step_completed
from backend.utils.indicator_score_validation import require_indicator_score

logger = logging.getLogger(__name__)

class TechnicalDataService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repository = TechnicalDataRepository(session)
        self.provider_registry = TechnicalIndicatorProviderRegistry()
        self.market_provider_registry = MarketDataProviderRegistry()
        self._live_crypto_rsi: dict[str, dict[str, Any]] = {}

    def _resolve_indicator_config(self, indicator_name: str, db_config: Optional[Any]) -> Optional[Any]:
        catalog_def = get_technical_indicator_definition(indicator_name)
        if catalog_def and catalog_def.get("active"):
            return SimpleNamespace(**catalog_def)
        return db_config

    async def _require_scoring_rules(self, name: str, user_id: int, symbol: str) -> None:
        from backend.infrastructure.repositories.indicator_config_repository import IndicatorConfigRepository
        from backend.services.indicator_config_service import IndicatorConfigService

        service = IndicatorConfigService(IndicatorConfigRepository(self.session))
        await service.require_scoring_rules("technical", name, user_id, symbol)

    async def _get_asset_scope(self, symbol: str) -> dict[str, Any]:
        normalized_symbol = str(symbol or "BTC").strip().upper() or "BTC"

        try:
            async with async_session_factory() as isolated_session:
                asset = await AssetCatalogService(isolated_session).get_asset(normalized_symbol)
                await isolated_session.rollback()
                return asset
        except Exception:
            logger.error(
                "❌ Technical asset scope lookup failed for %s",
                normalized_symbol,
                exc_info=True,
            )
            return AssetCatalogService(self.session)._fallback_asset(normalized_symbol)

    def _score_indicator_with_fallback(self, *, name: str, value: float,
                                       user_id: int, symbol: str = "BTC") -> Dict[str, Any]:
        conn = get_db_connection()
        if not conn:
            raise RuntimeError("Geen database verbinding voor scoring engine.")
        try:
            normalized = normalize_indicator_name(name)
            normalized_value = normalize_technical_value_for_rules(
                conn, normalized, value, user_id, symbol,
            )
            scored = score_indicator(
                conn=conn,
                category="technical",
                indicator=normalized,
                value=normalized_value,
                user_id=user_id,
                symbol=symbol,
            )
        finally:
            conn.close()

        if scored.get("rule_origin") in {"missing", "generated_fallback"}:
            return {
                "score": None,
                "trend": "onbekend",
                "interpretation": "Geen vastgelegde scoreregel voor deze indicator.",
                "action": None,
            }

        try:
            score = require_indicator_score(scored, name)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            score = max(0.0, min(100.0, float(normalized_value)))
            if score >= 75:
                trend = "sterk"
                interpretation = "Indicator noteert in de sterke zone op basis van de genormaliseerde Twelve Data-waarde."
                action = "Actie: trend en momentum krijgen extra bevestiging."
            elif score >= 55:
                trend = "constructief"
                interpretation = "Indicator ondersteunt het huidige technische beeld, maar zonder extreme uitslag."
                action = "Actie: bruikbaar als bevestiging naast structuur en context."
            elif score <= 25:
                trend = "zwak"
                interpretation = "Indicator noteert in een zwakke zone op basis van de genormaliseerde Twelve Data-waarde."
                action = "Actie: defensief blijven tot meer bevestiging terugkomt."
            else:
                trend = "neutraal"
                interpretation = "Indicator zit in een gemengde zone en geeft nog geen duidelijke edge."
                action = "Actie: wacht op extra bevestiging uit trend, momentum of prijsstructuur."
            return {
                "score": score,
                "trend": trend,
                "interpretation": interpretation,
                "action": action,
            }

        return {
            "score": score,
            "trend": scored.get("trend") or "neutral",
            "interpretation": scored.get("interpretation") or "Geen interpretatie beschikbaar",
            "action": scored.get("action") or "Geen actie",
        }

    async def _resolve_asset_scope(
        self,
        symbol: Optional[str] = None,
        asset_class: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        normalized_symbol = str(symbol or "").strip().upper() or None
        normalized_asset_class = str(asset_class or "").strip().lower() or None

        if normalized_symbol and not normalized_asset_class:
            asset = await self._get_asset_scope(normalized_symbol)
            normalized_asset_class = str(asset.get("asset_class") or "").strip().lower() or None

        return normalized_symbol, normalized_asset_class

    async def resolve_effective_preferences(
        self,
        user_id: int,
        *,
        symbol: Optional[str] = None,
        asset_class: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_symbol, normalized_asset_class = await self._resolve_asset_scope(
            symbol=symbol,
            asset_class=asset_class,
        )

        if not normalized_symbol:
            raise ValueError("Een symbool is verplicht voor persoonlijke indicatorconfiguratie.")

        symbol_rows = await self.repository.list_scope_configs(
            user_id,
            symbol=normalized_symbol,
            asset_class=normalized_asset_class,
        )
        if symbol_rows:
            return {
                "scope": "symbol_override",
                "symbol": normalized_symbol,
                "asset_class": normalized_asset_class,
                "rows": symbol_rows,
            }

        return {
            "scope": "empty",
            "symbol": normalized_symbol,
            "asset_class": normalized_asset_class,
            "rows": [],
        }

    async def bootstrap_preferences(
        self,
        user_id: int,
        *,
        symbol: Optional[str] = None,
        asset_class: Optional[str] = None,
        scope: str = "symbol",
        preset: str = "recommended",
    ) -> Dict[str, Any]:
        normalized_symbol, normalized_asset_class = await self._resolve_asset_scope(
            symbol=symbol,
            asset_class=asset_class,
        )
        normalized_scope = str(scope or "symbol").strip().lower()
        normalized_preset = str(preset or "recommended").strip().lower()

        if normalized_preset != "recommended":
            raise ValueError(f"Onbekende preset '{preset}'.")

        if normalized_scope != "symbol":
            raise ValueError("Persoonlijke indicatorconfiguratie ondersteunt uitsluitend scope 'symbol'.")
        if not normalized_symbol:
            raise ValueError("Een symbool is verplicht voor scope 'symbol'.")
        target_symbol = normalized_symbol
        target_asset_class = normalized_asset_class

        rows = await self.repository.replace_scope_configs(
            user_id,
            [],
            symbol=target_symbol,
            asset_class=target_asset_class,
        )
        return {
            "scope": "symbol_override",
            "symbol": target_symbol,
            "asset_class": target_asset_class,
            "rows": rows,
        }

    async def _build_scope_items(self, indicator_names: List[str]) -> List[tuple[str, int]]:
        items: List[tuple[str, int]] = []
        seen: set[str] = set()

        for priority, indicator_name in enumerate(indicator_names, start=1):
            normalized_name = normalize_indicator_name(indicator_name)
            if normalized_name in seen:
                continue

            cfg = self._resolve_indicator_config(
                normalized_name,
                await self.repository.get_indicator_config(normalized_name),
            )
            if not cfg:
                logger.warning("⚠️ Indicator '%s' ontbreekt in indicators tabel en wordt overgeslagen.", normalized_name)
                continue

            items.append((normalized_name, priority))
            seen.add(normalized_name)

        return items

    async def add_technical_indicator(self, name_raw: str, user_id: int, symbol: str = "BTC") -> Dict[str, Any]:
        return await self._add_technical_indicator(
            name_raw,
            user_id,
            symbol=symbol,
            persist_preference=True,
            allow_pending_source=True,
        )

    async def _reset_symbol_indicator_rows(self, user_id: int, symbol: str) -> None:
        normalized_symbol = str(symbol or "BTC").strip().upper()
        existing_rows = await self.repository.get_day_data(user_id, normalized_symbol)
        seen: set[str] = set()
        for row in existing_rows:
            indicator_name = normalize_indicator_name(getattr(row, "indicator", "") or "")
            if not indicator_name or indicator_name in seen:
                continue
            seen.add(indicator_name)
            await self.repository.delete_indicator(indicator_name, user_id, normalized_symbol)

    async def sync_effective_indicators(
        self,
        user_id: int,
        symbol: str,
        *,
        persist_preferences: bool = False,
        explicit_indicators: Optional[List[str]] = None,
        reset_existing: bool = False,
    ) -> Dict[str, Any]:
        resolved_preferences = await self.resolve_effective_preferences(user_id, symbol=symbol)
        asset_class = resolved_preferences["asset_class"]

        if explicit_indicators is not None:
            indicator_names = [normalize_indicator_name(name) for name in explicit_indicators if str(name or "").strip()]
            scope = "explicit"
        else:
            configs = resolved_preferences["rows"]
            indicator_names = [normalize_indicator_name(row.indicator) for row in configs]
            scope = resolved_preferences["scope"]

        results: Dict[str, Any] = {
            "symbol": symbol.upper(),
            "asset_class": asset_class,
            "scope": scope,
            "requested_indicators": indicator_names,
            "synced": [],
            "failed": [],
        }
        if reset_existing:
            await self._reset_symbol_indicator_rows(user_id, symbol)

        for indicator_name in indicator_names:
            try:
                payload = await self._add_technical_indicator(
                    indicator_name,
                    user_id,
                    symbol=symbol,
                    persist_preference=persist_preferences,
                )
                results["synced"].append({"indicator": indicator_name, "payload": payload})
            except Exception as exc:
                error_code = type(exc).__name__
                logger.warning(
                    "Configured technical indicator refresh failed: indicator=%s code=%s",
                    indicator_name, error_code,
                )
                results["failed"].append({
                    "indicator": indicator_name,
                    "error": str(exc),
                    "error_code": error_code,
                })

        return results

    async def _fetch_indicator_value(
        self,
        *,
        name: str,
        source: str | None,
        link: str | None,
        symbol: str,
    ) -> dict[str, Any] | None:
        asset_meta = await AssetCatalogService(self.session).get_asset(symbol)
        asset = AssetRecord(**asset_meta)
        if name == "rsi" and asset.asset_class == "crypto":
            return await self._rsi_from_live_market_candles(asset)
        provider = self.provider_registry.resolve_for_asset(asset, name)
        if provider is not None:
            read = getattr(provider, "fetch_indicator_reading", None)
            if callable(read):
                return await read(asset, name)
            value = await provider.fetch_indicator_value(asset, name)
            return {"value": value, "observed_at": None}

        if isinstance(source, str) and source.strip().lower() == "twelve_data":
            raise ValueError(
                f"Indicator '{name}' wordt momenteel niet ondersteund voor asset class '{asset.asset_class}' ({symbol})."
            )
        if isinstance(link, str) and link.strip().lower().startswith("twelve_data:"):
            raise ValueError(
                f"Indicator '{name}' wordt momenteel niet ondersteund voor asset class '{asset.asset_class}' ({symbol})."
            )

        return await fetch_technical_value(
            name=name,
            source=source,
            link=link,
            symbol=symbol,
        )

    async def _rsi_from_live_market_candles(self, asset: AssetRecord) -> dict[str, Any]:
        """Match the chart's 1D venue series, including its current open candle.

        The stored base-asset history contains snapshots as well as daily closes.
        Selecting one row per day there cannot reproduce a venue RSI.
        """
        provider = self.market_provider_registry.resolve_for_asset(asset)
        expected_symbol = str(asset.provider_symbol or f"{asset.symbol}{asset.quote_currency or 'USDT'}").upper()
        cache_key = f"{provider.provider_name}:{expected_symbol}"
        if cache_key in self._live_crypto_rsi:
            return self._live_crypto_rsi[cache_key]

        candles = await provider.fetch_candles(asset, "1d", limit=400)
        latest_trade = getattr(provider, "fetch_latest_trade", None)
        if not callable(latest_trade):
            raise ValueError(f"Geen verifieerbaar handelsmoment voor RSI ({asset.symbol}).")
        trade = await latest_trade(asset)
        checked_at = datetime.now(timezone.utc)
        today = checked_at.date()
        trade_at = trade.get("observed_at") if isinstance(trade, dict) else None
        trade_price = trade.get("price") if isinstance(trade, dict) else None
        if (not isinstance(trade, dict) or trade.get("provider_symbol") != expected_symbol
                or not isinstance(trade_at, datetime) or trade_at.tzinfo is None
                or not isinstance(trade_price, (int, float)) or not isfinite(trade_price)
                or trade_price <= 0 or trade_at.date() != today
                or not timedelta(0) <= checked_at - trade_at <= timedelta(minutes=15)):
            raise ValueError(f"Geen recente geverifieerde trade voor RSI ({asset.symbol}).")
        by_day: dict[object, float] = {}
        for candle in candles:
            if (candle.timeframe != "1d" or candle.provider != provider.provider_name
                    or candle.provider_symbol != expected_symbol
                    or candle.period_start.date() > today):
                continue
            close = float(candle.close)
            if isfinite(close) and close > 0:
                by_day[candle.period_start.date()] = close
        if today not in by_day:
            raise ValueError(f"Geen actuele dagkaars voor RSI ({asset.symbol}).")
        # A kline contains no last-update timestamp. Its open-day close is
        # replaced with the venue's timestamped last trade, the same price
        # that a chart uses for its current open daily candle.
        by_day[today] = float(trade_price)
        value = calculate_rsi([by_day[day] for day in sorted(by_day)], period=14)
        if value is None:
            raise ValueError(f"Onvoldoende dagkaarsen voor RSI ({asset.symbol}).")
        reading = {"value": float(value), "observed_at": trade_at}
        self._live_crypto_rsi[cache_key] = reading
        return reading

    async def _add_technical_indicator(
        self,
        name_raw: str,
        user_id: int,
        *,
        symbol: str = "BTC",
        persist_preference: bool = True,
        allow_pending_source: bool = False,
    ) -> Dict[str, Any]:
        name = normalize_indicator_name(name_raw)
        asset_scope = await self._get_asset_scope(symbol)

        cfg = self._resolve_indicator_config(
            name,
            await self.repository.get_indicator_config(name),
        )
        if not cfg:
            raise ValueError(f"Indicator '{name}' niet gevonden of niet actief.")

        if persist_preference:
            await self._require_scoring_rules(name, user_id, symbol)
            await self.repository.ensure_user_config(
                user_id,
                name,
                symbol=symbol,
                asset_class=asset_scope.get("asset_class"),
            )

        try:
            result = await self._fetch_indicator_value(
                name=name,
                source=cfg.source,
                link=cfg.link,
                symbol=symbol,
            )
        except TechnicalSourceRateLimited:
            if not allow_pending_source or not persist_preference:
                raise
            # The saved owner-scoped configuration is useful even while the
            # provider refuses a measurement. The workspace projects it with
            # null value/score until a later refresh succeeds.
            logger.warning(
                "Configured technical indicator awaits source: indicator=%s code=TechnicalSourceRateLimited",
                name,
            )
            return {
                "status": "pending_source",
                "indicator": name,
                "symbol": symbol,
                "value": None,
                "score": None,
                "message": "Indicator opgeslagen; meetwaarde wacht op de databron. Probeer later te verversen.",
            }
        if not result:
            raise ValueError(f"Geen waarde ontvangen voor '{name}' ({symbol}).")

        val = float(result["value"] if isinstance(result, dict) else result)

        scored = await asyncio.to_thread(
            self._score_indicator_with_fallback,
            name=name,
            value=val,
            user_id=user_id,
            symbol=symbol,
        )
        score = float(scored["score"]) if scored.get("score") is not None else None
        advies = scored.get("trend") or "neutral"
        uitleg = scored.get("interpretation") or "Geen interpretatie beschikbaar"

        new_ind = await self.repository.add_indicator(
            name=name,
            value=val,
            score=score,
            advies=advies,
            uitleg=uitleg,
            user_id=user_id,
            symbol=symbol,
            observed_at=(result.get("observed_at") if isinstance(result, dict) else None),
        )
        if score is not None:
            await mark_step_completed(user_id, "technical", self.session)

        return {
            "message": f"Indicator '{name}' toegevoegd.",
            "id": new_ind.id,
            "value": float(new_ind.value),
            "score": float(new_ind.score) if new_ind.score is not None else None,
            "advies": new_ind.advies,
            "uitleg": new_ind.uitleg,
        }

    async def get_indicators(self, user_id: int, symbol: Optional[str] = None) -> List[Any]:
        return await self.repository.get_latest_for_user(user_id, symbol)

    async def get_day_indicators(self, user_id: int, symbol: Optional[str] = None) -> List[Any]:
        return await self.repository.get_day_data(user_id, symbol)

    async def delete_indicator(self, name_raw: str, user_id: int, symbol: Optional[str] = None) -> int:
        name = normalize_indicator_name(name_raw)
        asset_scope = await AssetCatalogService(self.session).get_asset(symbol or "BTC") if symbol else None
        await self.repository.remove_user_config(
            user_id,
            name,
            category="technical",
            symbol=symbol,
            asset_class=(asset_scope or {}).get("asset_class"),
        )
        return await self.repository.delete_indicator(name, user_id, symbol)

    async def get_indicator_rules(self, name_raw: str, user_id: int) -> List[Any]:
        name = normalize_indicator_name(name_raw)
        return await self.repository.get_rules_for_indicator(name, user_id)

    async def get_all_indicators(self) -> List[dict[str, str]]:
        rows = await self.repository.get_all_indicators()
        merged: dict[str, dict[str, str]] = {}

        for definition in get_active_technical_indicator_definitions():
            merged[str(definition["name"])] = {
                "name": str(definition["name"]),
                "display_name": str(definition["display_name"]),
            }

        for row in rows:
            if row["name"] in merged:
                continue
            merged[row["name"]] = row

        return sorted(merged.values(), key=lambda row: row["display_name"].lower())
