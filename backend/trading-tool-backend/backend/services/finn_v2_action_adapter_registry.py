from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select, text
from fastapi import HTTPException

from backend.infrastructure.repositories.indicator_config_repository import IndicatorConfigRepository
from backend.infrastructure.repositories.user_repository import UserRepository
from backend.infrastructure.models import TradingMarket, UserIndicatorConfig
from backend.schemas.bot_schema import BotConfigCreateSchema, BotConfigUpdateSchema, TradePlanUpsertSchema
from backend.schemas.trading_schema import SetupCreateSchema, StrategyCreateSchema
from backend.services.bot_service import BotService
from backend.services.indicator_config_service import IndicatorConfigService
from backend.services.pair_indicator_config_service import PairIndicatorConfigService
from backend.services.indicator_score_refresh_service import queue_indicator_score_refresh
from backend.services.asset_catalog_service import AssetCatalogService, DEFAULT_ASSET_CATALOG
from backend.utils.scoring_utils import normalize_indicator_name
from backend.services.macro_data_service import MacroDataService
from backend.services.market_data_service import MarketDataService
from backend.services.market_data_ingestion_service import MarketDataIngestionService
from backend.services.setup_service import SetupService
from backend.services.strategy_service import StrategyService
from backend.services.technical_data_service import TechnicalDataService
from backend.services.finn_v2_flag_service import FinnV2FlagService
from backend.services.trading_market_service import TradingMarketService


AdapterFn = Callable[[int, dict], Awaitable[dict]]
logger = logging.getLogger(__name__)


class FinnV2ActionAdapterRegistry:
    def __init__(self, session, *, flag_service: Optional[FinnV2FlagService] = None):
        self.session = session
        self.flags = flag_service or FinnV2FlagService()
        self.indicators = IndicatorConfigService(IndicatorConfigRepository(session))
        self.pair_indicators = PairIndicatorConfigService(session)
        self.macro_indicators = MacroDataService(session)
        self.market_indicators = MarketDataService(session)
        self.market_data_ingestion = MarketDataIngestionService(session)
        self.technical_indicators = TechnicalDataService(session)
        self.users = UserRepository(session)
        self.setups = SetupService(session)
        self.strategies = StrategyService(session)
        self.bots = BotService(session)

    def get(self, operation_type: str) -> Optional[AdapterFn]:
        mapping = {
            "save_trader_profile": self._save_trader_profile,
            "select_asset": self._select_asset,
            "create_indicator_configuration": self._create_indicator_configuration,
            "update_indicator_configuration": self._update_indicator_configuration,
            "delete_indicator_configuration": self._delete_indicator_configuration,
            "create_setup": self._create_setup,
            "create_strategy": self._create_strategy,
            "update_setup": self._update_setup,
            "delete_setup": self._delete_setup,
            "update_strategy": self._update_strategy,
            "delete_strategy": self._delete_strategy,
            "create_bot": self._create_bot,
            "update_bot": self._update_bot,
            "delete_bot": self._delete_bot,
            "deactivate_bot": self._deactivate_bot,
            "watchlist_add": self._watchlist_add,
            "watchlist_remove": self._watchlist_remove,
            "save_trade_plan": self._save_trade_plan,
            "create_manual_trade_plan": self._create_manual_trade_plan,
            "activate_paper_bot": self._activate_paper_bot,
            "activate_live_bot": self._activate_live_bot,
        }
        return mapping.get(operation_type)

    async def _select_asset(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_asset_selection_enabled():
            raise ValueError("execution_adapter_unavailable")
        asset = str(payload["change"].get("asset") or payload.get("target", {}).get("asset") or "").strip().upper()
        if not asset:
            raise ValueError("asset_required")
        user = await self.users.update_ai_preferences(user_id, {"selected_asset": asset})
        if user is None:
            raise LookupError("user_not_found")
        return {"ok": True, "asset": asset, "operation": "select_asset"}

    async def _save_trader_profile(self, user_id: int, payload: dict) -> dict:
        from backend.domain.finn_trader_profile_action_contract import validate_profile_fields

        change = payload.get("change") or {}
        fields = validate_profile_fields(change.get("profile_fields") or {})
        append_context = change.get("context_update_mode") == "append"
        if append_context and set(fields) != {"trader_context"}:
            raise ValueError("profile_append_context_only")
        user = await self.users.update_ai_preferences(
            user_id, fields, commit=False, **({"append_trader_context": True} if append_context else {}),
        )
        if user is None:
            raise LookupError("user_not_found")
        if append_context:
            fields = {"trader_context": user.ai_preferences["trader_context"]}
        return {"ok": True, "operation": "save_trader_profile", "profile_fields": fields}

    async def _create_indicator_configuration(self, user_id: int, payload: dict) -> dict:
        return await self._apply_indicator_configuration(user_id, payload, default_operation="add")

    async def postcondition_hash(self, operation_type: str, *, user_id: int, payload: dict) -> str:
        observed: dict[str, Any] = {"operation_type": operation_type}
        if operation_type == "save_trader_profile":
            user = await self.users.get_by_id(user_id)
            if user is None:
                raise ValueError("profile_postcondition_failed")
            saved = dict(getattr(user, "ai_preferences", {}) or {})
            fields = dict(payload.get("profile_fields") or {})
            if not fields or any(saved.get(key) != value for key, value in fields.items()):
                raise ValueError("profile_postcondition_failed")
            observed["profile_fields"] = {key: saved[key] for key in sorted(fields)}
        elif operation_type == "create_manual_trade_plan":
            row = await self.session.execute(text(
                "SELECT id,plan_json FROM finn_manual_trade_plans "
                "WHERE user_id=:user_id AND id=:plan_id"
            ), {"user_id": user_id, "plan_id": payload.get("id")})
            saved = row.mappings().one_or_none()
            if (saved is None or saved["plan_json"].get("executable") is not False
                    or saved["plan_json"].get("asset") != payload.get("asset")
                    or saved["plan_json"].get("quote_currency") != payload.get("quote_currency")):
                raise ValueError("manual_trade_plan_postcondition_failed")
            observed.update({"id": saved["id"], "plan": dict(saved["plan_json"])})
        elif operation_type in {"watchlist_add", "watchlist_remove"}:
            asset = str(payload.get("asset") or "").strip().upper()
            market_id = payload.get("market_id")
            result = await self.session.execute(
                text("SELECT 1 FROM watchlists WHERE user_id = :user_id AND symbol = :symbol "
                     "AND market_id IS NOT DISTINCT FROM :market_id LIMIT 1"),
                {"user_id": user_id, "symbol": asset, "market_id": market_id},
            )
            exists = result.first() is not None
            expected = operation_type == "watchlist_add"
            if exists != expected:
                raise ValueError("watchlist_postcondition_failed")
            observed.update({"asset": asset, "market_id": market_id, "exists": exists})
        elif operation_type in {
            "create_indicator_configuration",
            "update_indicator_configuration",
            "delete_indicator_configuration",
        }:
            asset = str(payload.get("asset") or "").strip().upper()
            category = str(payload.get("category") or "").strip().lower()
            indicator = str(payload.get("indicator") or "").strip().lower()
            quote_currency = str(payload.get("quote_currency") or "").strip().upper()
            if quote_currency:
                market = await self._exact_indicator_market(asset, quote_currency)
                result = await self.session.execute(select(UserIndicatorConfig).where(
                    UserIndicatorConfig.user_id == user_id,
                    UserIndicatorConfig.market_id == market.id,
                    UserIndicatorConfig.category == category,
                    UserIndicatorConfig.indicator == indicator,
                ))
                row = result.scalars().first()
                if row is None or not row.enabled:
                    raise ValueError("indicator_configuration_postcondition_failed")
                expected_weight = (payload.get("configuration") or {}).get("weight")
                config = dict(row.config_json or {})
                if expected_weight is not None and float(config.get("weight", -1)) != float(expected_weight):
                    raise ValueError("indicator_configuration_postcondition_failed")
                observed.update({
                    "asset": asset, "quote_currency": quote_currency, "market_id": market.id,
                    "category": category, "indicator": indicator,
                    "exists": True, "config": config,
                })
                canonical = json.dumps(observed, sort_keys=True, default=str)
                return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            rows = await self.indicators.product_repository.get_user_configs(
                user_id,
                category,
                symbol=asset,
            )
            row = next(
                (item for item in rows if str(getattr(item, "indicator", "") or "").strip().lower() == indicator),
                None,
            )
            exists = row is not None
            expected = operation_type != "delete_indicator_configuration"
            if exists != expected:
                raise ValueError("indicator_configuration_postcondition_failed")
            materialized = await self._indicator_is_materialized(
                user_id=user_id,
                category=category,
                indicator=indicator,
                symbol=asset,
            )
            observed.update({
                "asset": asset,
                "category": category,
                "indicator": indicator,
                "exists": exists,
                "data_materialized": materialized,
                "config": dict(getattr(row, "config_json", {}) or {}) if row is not None else None,
            })
        else:
            observed["payload"] = payload
        canonical = json.dumps(observed, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def _indicator_is_materialized(
        self,
        *,
        user_id: int,
        category: str,
        indicator: str,
        symbol: str,
    ) -> bool:
        if category == "macro":
            rows = await self.macro_indicators.get_macro_indicators(user_id, symbol=symbol)
            values = (getattr(row, "name", None) for row in rows)
        elif category == "market":
            rows = await self.market_indicators.list_user_market_indicators(user_id, symbol=symbol)
            values = (getattr(row, "name", None) for row in rows)
        elif category == "technical":
            rows = await self.technical_indicators.get_indicators(user_id, symbol=symbol)
            values = (getattr(row, "indicator", None) for row in rows)
        else:
            raise ValueError("indicator_category_invalid")
        normalized = indicator.strip().lower()
        return any(str(value or "").strip().lower() == normalized for value in values)

    async def _materialize_indicator(
        self,
        *,
        user_id: int,
        category: str,
        indicator: str,
        symbol: str,
    ) -> bool:
        try:
            if category == "macro":
                await self.macro_indicators.add_macro_indicator(
                    user_id,
                    indicator,
                    payload_value=None,
                    symbol=symbol,
                    persist_preference=False,
                )
            elif category == "market":
                await self.market_indicators.add_user_market_indicator(
                    user_id,
                    indicator,
                    value=None,
                    symbol=symbol,
                    persist_preference=False,
                )
            elif category == "technical":
                result = await self.technical_indicators.sync_effective_indicators(
                    user_id,
                    symbol,
                    persist_preferences=False,
                    explicit_indicators=[indicator],
                )
                if result.get("failed"):
                    return False
            else:
                raise ValueError("indicator_category_invalid")
        except HTTPException as exc:
            return exc.status_code == 409
        except (LookupError, RuntimeError, ValueError):
            # Configuration persistence is the action contract. Live signal
            # acquisition is an independent, retryable read concern and must
            # not erase a valid confirmed preference when a provider is down.
            return False

        return await self._indicator_is_materialized(
            user_id=user_id,
            category=category,
            indicator=indicator,
            symbol=symbol,
        )

    async def _update_indicator_configuration(self, user_id: int, payload: dict) -> dict:
        return await self._apply_indicator_configuration(user_id, payload, default_operation="update")

    async def _exact_indicator_market(self, asset: str, quote_currency: str) -> TradingMarket:
        result = await self.session.execute(select(TradingMarket).where(
            TradingMarket.asset_symbol == asset,
            TradingMarket.quote_currency == quote_currency,
            TradingMarket.venue == "BINANCE",
            TradingMarket.is_active.is_(True),
        ))
        markets = result.scalars().all()
        if len(markets) != 1:
            raise ValueError("exact_indicator_market_unavailable")
        return markets[0]

    async def _apply_indicator_configuration(self, user_id: int, payload: dict, *, default_operation: str) -> dict:
        if not self.flags.execute_indicator_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        after = change.get("after") or {}
        symbol = str(
            after.get("symbol")
            or change.get("asset")
            or payload.get("target", {}).get("asset")
            or ""
        ).strip().upper()
        if not symbol:
            raise ValueError("asset_required")
        category = str(after.get("category") or change.get("category") or "technical").strip().lower()
        indicator = str(after.get("indicator_id") or change.get("indicator_id") or "").strip().lower()
        if not indicator:
            raise ValueError("indicator_required")
        quote_currency = str(after.get("quote_currency") or "").strip().upper()
        if (
            default_operation == "update"
            and str(DEFAULT_ASSET_CATALOG.get(symbol, {}).get("asset_class") or "").lower() == "crypto"
            and not quote_currency
        ):
            raise ValueError("indicator_pair_required")
        if quote_currency:
            if default_operation != "update":
                raise ValueError("pair_indicator_operation_unsupported")
            if quote_currency not in {"EUR", "USDT"}:
                raise ValueError("invalid_indicator_pair")
            market = await self._exact_indicator_market(symbol, quote_currency)
            indicator = normalize_indicator_name(indicator)
            current = await self.pair_indicators.get(user_id, market, category, indicator)
            score_mode = str(after.get("score_mode") or current.get("score_mode") or "standard")
            weight = float(after.get("weight") if after.get("weight") is not None else current.get("weight", 1.0))
            await self.pair_indicators.save(
                user_id, market, category, indicator, mode="edit",
                score_mode=score_mode, weight=weight,
                rules=list(after.get("rules") if after.get("rules") is not None else current.get("rules") or []),
            )
            queue_indicator_score_refresh(user_id, symbol, market_id=int(market.id))
            return {
                "ok": True, "operation": "update_indicator_configuration",
                "asset": symbol, "quote_currency": quote_currency,
                "pair": f"{symbol}/{quote_currency}", "market_id": market.id,
                "category": category, "indicator": indicator,
                "configuration": {"score_mode": score_mode, "weight": weight},
                "data_status": "pending_refresh",
            }
        if "rules" in after:
            await self.indicators.save_custom_rules(
                category=category,
                indicator=indicator,
                user_id=user_id,
                symbol=symbol,
                rules=after.get("rules") or [],
                weight=float(after.get("weight") or 1.0),
            )
        else:
            await self.indicators.update_indicator_settings(
                category=category,
                indicator=indicator,
                user_id=user_id,
                symbol=symbol,
                score_mode=str(after.get("score_mode") or "standard"),
                weight=float(after.get("weight") or 1.0),
            )
        data_materialized = await self._materialize_indicator(
            user_id=user_id,
            category=category,
            indicator=indicator,
            symbol=symbol,
        )
        return {
            "ok": True,
            "operation": f"{default_operation}_indicator_configuration",
            "asset": symbol,
            "category": category,
            "indicator": indicator,
            "configuration": {
                "score_mode": str(after.get("score_mode") or "standard"),
                "weight": float(after.get("weight") or 1.0),
                "rules": after.get("rules"),
            },
            "data_status": "available" if data_materialized else "pending_refresh",
        }

    async def _delete_indicator_configuration(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_indicator_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        after = change.get("after") or {}
        symbol = str(change.get("asset") or payload.get("target", {}).get("asset") or "").strip().upper()
        category = str(after.get("category") or change.get("category") or "technical").strip()
        indicator = str(after.get("indicator_id") or change.get("indicator_id") or "").strip()
        if not symbol or not indicator:
            raise ValueError("indicator_scope_required")
        try:
            if category == "macro":
                await self.macro_indicators.delete_macro_indicator(indicator, user_id, symbol=symbol)
            elif category == "market":
                await self.market_indicators.delete_user_market_indicator(indicator, user_id, symbol=symbol)
            elif category == "technical":
                await self.technical_indicators.delete_indicator(indicator, user_id, symbol=symbol)
            else:
                raise ValueError("indicator_category_invalid")
        except HTTPException as exc:
            # Historical configuration-only writes have no visible row. The
            # category service has already removed the canonical preference;
            # treating its missing materialized row as idempotent lets users
            # clean that stale state without recreating it.
            if exc.status_code != 404:
                raise
        return {
            "ok": True,
            "operation": "delete_indicator_configuration",
            "asset": symbol,
            "category": category,
            "indicator": indicator,
        }

    async def _update_setup(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_setup_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        return await self.setups.update_setup(int(change["setup_id"]), dict(change.get("changed_fields") or {}), user_id)

    async def _delete_setup(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_setup_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        return await self.setups.delete_setup(int(payload["change"]["setup_id"]), user_id)

    async def _create_setup(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_setup_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        raw_payload = dict(change.get("setup_fields") or {})
        plan_scope = raw_payload.pop("plan_scope", None)
        if str(raw_payload.get("setup_type") or "").strip().lower() == "dca":
            if plan_scope == "setup_only":
                from backend.domain.finn_dca_plan_contract import validate_dca_setup_only

                validate_dca_setup_only(raw_payload)
                return await self.setups.save_setup(
                    SetupCreateSchema.parse_obj(raw_payload), raw_payload, user_id,
                )
            from backend.domain.finn_dca_plan_contract import split_confirmed_dca_plan

            setup_fields, strategy_fields = split_confirmed_dca_plan(raw_payload)
            # Keep the execution lifecycle row alive if either domain write
            # fails. A full session rollback here expires the proposal and
            # execution objects owned by FinnV2ExecutionService.
            async with self.session.begin_nested():
                setup_result = await self.setups.save_setup(
                    SetupCreateSchema.parse_obj(setup_fields), setup_fields, user_id,
                    commit=False,
                )
                strategy_fields["setup_id"] = setup_result["setup_id"]
                strategy_result = await self.strategies.save_strategy(
                    StrategyCreateSchema.parse_obj(strategy_fields), strategy_fields,
                    user_id, commit=False,
                )
            await self.session.commit()
            await self.setups._mark_setup_step_completed_best_effort(user_id)
            try:
                from backend.infrastructure.repositories.onboarding_repository import OnboardingRepository
                await OnboardingRepository(self.session).mark_step_completed(user_id, "default", "strategy")
            except Exception:
                logger.warning("DCA plan saved, but strategy onboarding step was not updated")
            setup_result["strategy_id"] = strategy_result["strategy_id"]
            setup_result["strategy"] = strategy_result
            return setup_result
        if raw_payload.get("entry_signal") is not None:
            from backend.domain.finn_trade_plan_contract import split_confirmed_trade_plan

            trade_fields = {**raw_payload, "plan_scope": plan_scope}
            setup_fields, strategy_fields = split_confirmed_trade_plan(trade_fields)
            async with self.session.begin_nested():
                setup_result = await self.setups.save_setup(
                    SetupCreateSchema.parse_obj(setup_fields), setup_fields, user_id,
                    commit=False,
                )
                strategy_fields["setup_id"] = setup_result["setup_id"]
                strategy_result = await self.strategies.save_strategy(
                    StrategyCreateSchema.parse_obj(strategy_fields), strategy_fields,
                    user_id, commit=False,
                )
            await self.session.commit()
            await self.setups._mark_setup_step_completed_best_effort(user_id)
            try:
                from backend.infrastructure.repositories.onboarding_repository import OnboardingRepository
                await OnboardingRepository(self.session).mark_step_completed(user_id, "default", "strategy")
            except Exception:
                logger.warning("Trade plan saved, but strategy onboarding step was not updated")
            setup_result["strategy_id"] = strategy_result["strategy_id"]
            setup_result["strategy"] = strategy_result
            return setup_result
        # FINN's typed contract accepts a user's trading style (for example
        # "swing") while SetupService persists its established execution
        # categories. Keep the original style in the persisted setup category
        # and pass only the service's canonical type across that boundary.
        setup_type = str(raw_payload.get("setup_type") or "").strip().lower()
        service_setup_type = {"swing": "trade", "scalp": "trade", "long_term": "position"}.get(setup_type, setup_type)
        if service_setup_type != setup_type:
            raw_payload.setdefault("category", setup_type)
            raw_payload["setup_type"] = service_setup_type
        setup_payload = SetupCreateSchema.parse_obj(raw_payload)
        return await self.setups.save_setup(setup_payload, raw_payload, user_id)

    async def _create_strategy(self, user_id: int, payload: dict) -> dict:
        """Persist the confirmed V2 strategy draft through StrategyService.

        The service owns the existing schema, setup ownership validation and
        owner/setup/canonical-name uniqueness invariant. FINN only submits a confirmed
        contract payload; it never invokes the legacy asynchronous generator.
        """
        if not self.flags.execute_strategy_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        raw_payload = StrategyService.normalize_strategy_payload(
            dict(change.get("strategy_fields") or {})
        )
        strategy_payload = StrategyCreateSchema.parse_obj(raw_payload)
        return await self.strategies.save_strategy(
            strategy_payload,
            raw_payload,
            user_id,
            allow_incomplete_trade_draft=False,
        )

    async def _update_strategy(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_strategy_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        fields = StrategyService.normalize_strategy_payload(dict(change.get("changed_fields") or {}))
        return await self.strategies.update_strategy(int(change["strategy_id"]), fields, user_id)

    async def _delete_strategy(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_strategy_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        return await self.strategies.delete_strategy(int(payload["change"]["strategy_id"]), user_id)

    async def _create_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_bot_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        fields = dict(payload["change"].get("bot_fields") or {})
        # Live trading remains exclusively behind its own high-risk activation contract.
        if bool(fields.get("is_live")):
            raise ValueError("live_bot_creation_not_allowed")
        fields["is_live"] = False
        return await self.bots.create_bot_config(BotConfigCreateSchema.parse_obj(fields), user_id)

    async def _update_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_bot_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        fields = dict(change.get("changed_fields") or {})
        # Natural action contracts expose a neutral ``budget`` slot while the
        # persisted BotConfig schema names the configured total explicitly.
        # Translate it once at the adapter boundary; do not discard the user
        # supplied value through Pydantic's unknown-field handling.
        if "budget" in fields and "budget_total_eur" not in fields:
            fields["budget_total_eur"] = fields.pop("budget")
        if bool(fields.get("is_live")):
            raise ValueError("live_bot_update_not_allowed")
        # This adapter is invoked only by the confirmed V2 execution gate.
        # Reuse that recorded confirmation as the explicit acknowledgement
        # required by the established BotService for a risk-increasing
        # configuration change; do not add a second, invisible action flow.
        fields.setdefault("risk_acknowledged", True)
        return await self.bots.update_bot_config(int(change["bot_id"]), BotConfigUpdateSchema.parse_obj(fields), user_id)

    async def _delete_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_bot_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        return await self.bots.delete_bot_config(int(payload["change"]["bot_id"]), user_id)

    async def _deactivate_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_bot_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        bot_id = int(payload["change"]["bot_id"])
        update = BotConfigUpdateSchema.parse_obj({"is_active": False, "is_live": False})
        return await self.bots.update_bot_config(bot_id, update, user_id)

    async def _watchlist_add(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_watchlist_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        asset = str(change.get("asset") or payload.get("target", {}).get("asset") or "").strip().upper()
        quote_currency = str(change.get("quote_currency") or "").strip().upper()
        if not asset:
            raise ValueError("asset_required")
        market_id = None
        if quote_currency:
            market = await TradingMarketService(self.session).resolve(asset, quote_currency)
            market_id = market.id
            catalog_asset = await AssetCatalogService(self.session).get_asset(asset)
            if str(catalog_asset.get("quote_currency") or "").upper() == quote_currency:
                await self.session.execute(text("""
                    UPDATE watchlists SET market_id = :market_id
                    WHERE user_id = :user_id AND symbol = :symbol AND market_id IS NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM watchlists existing
                        WHERE existing.user_id = :user_id AND existing.market_id = :market_id
                    )
                """), {"user_id": user_id, "symbol": asset, "market_id": market_id})
        if market_id is None:
            statement = """
                INSERT INTO watchlists (user_id, symbol, created_at)
                VALUES (CAST(:user_id AS INTEGER), CAST(:symbol AS VARCHAR), NOW())
                ON CONFLICT (user_id, symbol) WHERE market_id IS NULL DO NOTHING
            """
        else:
            statement = """
                INSERT INTO watchlists (user_id, symbol, market_id, created_at)
                VALUES (CAST(:user_id AS INTEGER), CAST(:symbol AS VARCHAR), :market_id, NOW())
                ON CONFLICT (user_id, market_id) WHERE market_id IS NOT NULL DO NOTHING
            """
        parameters = {"user_id": user_id, "symbol": asset}
        if market_id is not None:
            parameters["market_id"] = market_id
        insert_result = await self.session.execute(text(statement), parameters)
        created = bool((getattr(insert_result, "rowcount", 0) or 0) > 0)
        quote_status = "pending" if market_id is not None else "available"
        try:
            snapshot = await asyncio.wait_for(
                self.market_data_ingestion.ingest_latest_snapshots(
                    [asset], commit=False, continue_on_error=True
                ),
                timeout=5.0,
            ) if market_id is None else None
            if snapshot is not None and int(snapshot.get("success_count") or 0) != 1:
                quote_status = "pending"
        except Exception as exc:
            # The owner-scoped watchlist postcondition remains authoritative;
            # a temporary provider outage must not undo that confirmed write.
            quote_status = "pending"
            logger.warning("Initial market snapshot pending for %s: %s", asset, exc)
        return {
            "ok": True,
            "asset": asset,
            **({"market_id": market_id, "quote_currency": quote_currency} if quote_currency else {}),
            "operation": "watchlist_add",
            "created": created,
            "quote_status": quote_status,
        }

    async def _watchlist_remove(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_watchlist_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        asset = str(change.get("asset") or payload.get("target", {}).get("asset") or "").strip().upper()
        quote_currency = str(change.get("quote_currency") or "").strip().upper()
        legacy_market_only = change.get("legacy_market_only") is True
        if not asset:
            raise ValueError("asset_required")
        result = await self.session.execute(text("""
            SELECT w.id, w.market_id, m.quote_currency
            FROM watchlists w
            LEFT JOIN trading_markets m ON m.id = w.market_id
            WHERE w.user_id = :user_id AND w.symbol = :symbol
        """), {"user_id": user_id, "symbol": asset})
        rows = result.mappings().all()
        if legacy_market_only:
            rows = [row for row in rows if row["market_id"] is None]
        elif quote_currency:
            default_quote = ""
            if any(row["market_id"] is None for row in rows):
                catalog_asset = await AssetCatalogService(self.session).get_asset(asset)
                default_quote = str(catalog_asset.get("quote_currency") or "").upper()
            rows = [row for row in rows if row["quote_currency"] == quote_currency or
                    (row["market_id"] is None and quote_currency == default_quote)]
        if len(rows) != 1:
            raise ValueError("watchlist_pair_choice_required")
        row = rows[0]
        await self.session.execute(
            text("DELETE FROM watchlists WHERE id = :row_id AND user_id = :user_id"),
            {"row_id": row["id"], "user_id": user_id},
        )
        return {"ok": True, "asset": asset, "market_id": row["market_id"],
                "quote_currency": quote_currency or row["quote_currency"], "operation": "watchlist_remove"}

    async def _save_trade_plan(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_trade_plan_changes_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        trade_plan = TradePlanUpsertSchema.parse_obj(change.get("changed_fields") or change)
        return await self.bots.save_trade_plan(int(change.get("plan_id") or payload.get("target", {}).get("target_id") or 0), trade_plan, user_id)

    async def _create_manual_trade_plan(self, user_id: int, payload: dict) -> dict:
        from backend.services.finn_manual_trade_plan_service import save_manual_trade_plan

        if payload.get("operation_type") != "create_manual_trade_plan":
            raise ValueError("manual_trade_plan_operation_mismatch")
        if not payload.get("source_run_id"):
            raise ValueError("manual_trade_plan_source_run_required")
        return await save_manual_trade_plan(
            self.session, user_id=user_id, source_run_id=str(payload["source_run_id"]),
            fields=dict((payload.get("change") or {}).get("plan_fields") or {}),
        )

    async def _activate_paper_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_paper_bot_activation_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        # Paper activation is a FINN policy mode, not a persisted BotConfig
        # mode.  The domain accepts manual/semi-auto/auto only; ``is_live``
        # is the authoritative live-trading boundary.
        update = BotConfigUpdateSchema.parse_obj({"is_live": False, "mode": "manual", "is_active": True})
        return await self.bots.update_bot_config(int(change["bot_id"]), update, user_id)

    async def _activate_live_bot(self, user_id: int, payload: dict) -> dict:
        if not self.flags.execute_live_bot_activation_enabled():
            raise ValueError("execution_adapter_unavailable")
        change = payload["change"]
        update = BotConfigUpdateSchema.parse_obj({"is_live": True, "mode": "live", "is_active": True})
        return await self.bots.update_bot_config(int(change["bot_id"]), update, user_id)
