import logging
import math
from math import isfinite
import asyncio
import json
import os
import uuid
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta, datetime, timezone
from zoneinfo import ZoneInfo
from typing import List, Dict, Any, Optional
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas.bot_schema import (
    BotConfigCreateSchema,
    BotConfigUpdateSchema,
    BotManualOrderSchema,
    TradePlanUpsertSchema
)
from backend.infrastructure.repositories.bot_repository import BotRepository
from backend.infrastructure.repositories.exchange_repository import ExchangeRepository
from backend.engine.guardrails_engine import apply_guardrails
from backend.services.exchange_service import ExchangeService
from backend.services.bot_live_reconciliation import reconcile_live_orders
from backend.services.finn_coach_feed_service import FinnCoachFeedService
from backend.domain.finn_dca_plan_contract import (
    confirmed_dca_amount_bounds, dca_due_on_date, dca_execution_period,
    is_confirmed_dca_amount_rule,
)

logger = logging.getLogger(__name__)
LIVE_EXECUTION_STALE_AFTER_MINUTES = 60
LIVE_PREFLIGHT_TOKEN_TTL_MINUTES = 15
LIVE_MAX_MANUAL_ORDER_EUR = float(os.getenv("LIVE_MAX_MANUAL_ORDER_EUR", "5000"))
LIVE_PORTFOLIO_DAILY_LIMIT_EUR = float(os.getenv("LIVE_PORTFOLIO_DAILY_LIMIT_EUR", "1000"))
LIVE_MAX_PORTFOLIO_EXPOSURE_PCT = float(os.getenv("LIVE_MAX_PORTFOLIO_EXPOSURE_PCT", "95"))
LIVE_MAX_ASSET_EXPOSURE_PCT = float(os.getenv("LIVE_MAX_ASSET_EXPOSURE_PCT", "70"))
LIVE_MARKET_PRICE_STALE_AFTER_SECONDS = int(os.getenv("LIVE_MARKET_PRICE_STALE_AFTER_SECONDS", "300"))
PAPER_PREVIEW_TTL_MINUTES = 5


def _utc_iso(value: datetime | None) -> str | None:
    """Legacy bot timestamps are stored as naive UTC; make the API instant explicit."""
    if value is None:
        return None
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
            else value.astimezone(timezone.utc)).isoformat()


_PAPER_EXIT_EVIDENCE_FIELDS = (
    "trigger", "market_id", "market_quote_currency",
    "source_ref", "execution_source_ref",
    "source_price_currency", "source_price", "source_price_at",
    "saved_stop_loss", "saved_first_target", "fx_eur_per_unit", "fx_observed_at",
    "execution_source_price_currency", "execution_source_price",
    "execution_source_price_at", "execution_eur_price",
    "execution_fx_eur_per_unit", "execution_fx_observed_at",
    "position_qty", "execution_qty", "execution_proceeds_eur",
)


def _paper_exit_evidence(kind: str | None, raw: Any) -> dict | None:
    if kind != "paper_exit":
        return None
    data = raw if isinstance(raw, dict) else {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = {}
    if not isinstance(data, dict):
        return None
    result = {key: data[key] for key in _PAPER_EXIT_EVIDENCE_FIELDS if data.get(key) is not None}
    from backend.services.market_source_ref import market_source_ref
    for key in ("source_ref", "execution_source_ref"):
        source = result.get(key)
        if isinstance(source, dict):
            result[key] = market_source_ref(
                market_id=source.get("market_id"),
                measurement_id=source.get("measurement_id"),
                source_observed_at=source.get("source_observed_at_utc"),
            )
        if not result.get(key):
            result.pop(key, None)
    for key in ("source_price_at", "fx_observed_at", "execution_source_price_at", "execution_fx_observed_at"):
        raw_time = result.get(key)
        if isinstance(raw_time, str):
            try:
                result[key] = _utc_iso(datetime.fromisoformat(raw_time.replace("Z", "+00:00")))
            except ValueError:
                result.pop(key, None)
    return result


def _dca_schedule_status(setup: Optional[dict], report_date: date, strategy_row: Optional[dict]) -> Optional[dict]:
    """Describe the saved DCA cadence without creating a bot decision."""
    if not setup or not strategy_row or str(setup.get("setup_type") or "").lower() != "dca":
        return None
    if not setup.get("dca_frequency"):
        return None
    curve = strategy_row.get("decision_curve")
    if isinstance(curve, str):
        try:
            curve = json.loads(curve)
        except ValueError:
            return None
    mode = str(strategy_row.get("execution_mode") or "fixed").lower().strip()
    semantics = strategy_row.get("dca_amount_semantics")
    try:
        base_amount = float(strategy_row.get("base_amount"))
    except (TypeError, ValueError):
        return None
    # The worker treats pre-marker fixed DCA strategies as confirmed plans.
    # Apply that same inference only when their curve is empty; custom plans
    # still require the explicit, validated marker.
    if mode == "fixed" and not curve:
        semantics = "planned_exact"
    if not is_confirmed_dca_amount_rule({
        "setup_type": "dca", "execution_mode": mode,
        "base_amount": base_amount,
        "decision_curve": curve, "dca_amount_semantics": semantics,
    }):
        return None
    if setup.get("dca_trigger_mode") == "benchmark":
        if mode != "custom":
            return None
        return {
            "as_of_date": report_date.isoformat(),
            "trigger_mode": "benchmark",
            "frequency": setup.get("dca_frequency"),
            "due_today": None,
            "next_due_date": None,
            "condition": "complete_benchmark_required",
        }
    next_due = next(
        (report_date + timedelta(days=offset) for offset in range(62)
         if dca_due_on_date(setup, report_date + timedelta(days=offset))),
        None,
    )
    if next_due is None:
        return None
    return {
        "as_of_date": report_date.isoformat(),
        "due_today": next_due == report_date,
        "next_due_date": next_due.isoformat(),
    }


def _utc_db_timestamp() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

# =========================================================
# SYNCHRONOUS WRAPPERS FOR LEGACY COMPONENTS/AGENTS
# =========================================================
def sync_snapshot_all_for_user(user_id: int):
    from backend.services.portfolio_snapshot_service import snapshot_all_for_user
    snapshot_all_for_user(user_id, bucket="1h")
    snapshot_all_for_user(user_id, bucket="1d")

def sync_run_trading_bot_execution(user_id: int, report_date: date, bot_id: int, paper_only: bool = False):
    from backend.engine.trading_bot_execution import run_trading_bot_execution
    return run_trading_bot_execution(user_id=user_id, report_date=report_date, bot_id=bot_id, paper_only=paper_only)

def sync_execute_manual_decision(user_id: int, bot_id: int, decision_id: int):
    from backend.utils.db import get_db_connection
    from backend.engine.trading_bot_execution import BotSafetyBlock, execute_manual_decision
    
    conn = get_db_connection()
    try:
        execute_manual_decision(
            conn=conn, user_id=user_id, bot_id=bot_id, decision_id=decision_id
        )
        conn.commit()
    except Exception as e:
        # A safety denial occurs before any fill or ledger write. Persist its
        # terminal reason so the owner sees why the pending order was stopped.
        if isinstance(e, BotSafetyBlock):
            try:
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        else:
            conn.rollback()
        raise e
    finally:
        conn.close()

class BotService:
    def __init__(self, db_session: AsyncSession):
        self.session = db_session
        self.repository = BotRepository(db_session)
        self.exchange_repo = ExchangeRepository(db_session)

    def _safe_json(self, v, fallback):
        if v is None:
            return fallback
        if isinstance(v, (dict, list)):
            return v
        try:
            return json.loads(v)
        except Exception:
            return fallback

    @staticmethod
    def _display_reasons(value) -> list[str]:
        """Keep the today and history decision contracts as readable string lists."""
        if isinstance(value, list):
            candidates = value
        elif isinstance(value, dict):
            candidates = [value.get(key) for key in ("reason", "message", "detail")]
        else:
            candidates = []
        return [item.strip() for item in candidates
                if isinstance(item, str) and item.strip()
                and item.strip() not in ("{}", "[]", "null")]

    @staticmethod
    def _market_quote_source_ref(scores: dict) -> dict | None:
        source = scores.get("market_quote_source_ref")
        if not isinstance(source, dict):
            return None
        from backend.services.market_source_ref import market_source_ref
        return market_source_ref(
            market_id=source.get("market_id"),
            measurement_id=source.get("measurement_id"),
            source_observed_at=source.get("source_observed_at_utc"),
        )

    @staticmethod
    def _paper_preview_token(*, user_id: int, payload: BotManualOrderSchema,
                             quantity: float, price: float, gross_eur: float,
                             source_quote_currency: str | None = None,
                             missing_indicators: dict | None = None) -> str:
        from backend.utils.auth_utils import create_token
        if not payload.idempotency_key:
            raise HTTPException(400, "Een unieke orderreferentie is vereist voor Paper.")
        return create_token({
            "user_id": user_id, "bot_id": payload.bot_id, "symbol": payload.symbol,
            "side": payload.side, "quantity": round(quantity, 8),
            "price_eur": round(price, 8), "gross_eur": round(gross_eur, 2),
            "source_quote_currency": source_quote_currency,
            "idempotency_key": payload.idempotency_key,
            "missing_indicator_acknowledged": payload.missing_indicator_acknowledged,
            "missing_indicators": missing_indicators or {},
        }, timedelta(minutes=PAPER_PREVIEW_TTL_MINUTES), "paper_manual_preview")

    @staticmethod
    def _verify_paper_preview(payload: BotManualOrderSchema, user_id: int,
                              source_quote_currency: str | None = None,
                              missing_indicators: dict | None = None) -> float:
        from backend.utils.auth_utils import decode_token
        if not payload.idempotency_key:
            raise HTTPException(409, "Paper-orderpreview vereist een unieke orderreferentie.")
        try:
            claims = decode_token(payload.paper_preview_token or "")
            valid = (
                claims.get("type") == "paper_manual_preview"
                and claims.get("user_id") == user_id
                and claims.get("bot_id") == payload.bot_id
                and claims.get("symbol") == payload.symbol
                and claims.get("side") == payload.side
                and claims.get("idempotency_key") == payload.idempotency_key
                and claims.get("missing_indicator_acknowledged", False) == payload.missing_indicator_acknowledged
                and claims.get("missing_indicators", {}) == (missing_indicators or {})
                and payload.price_currency == "EUR"
                and round(float(claims.get("quantity")), 8) == round(payload.quantity, 8)
                and round(float(claims.get("price_eur")), 8) == round(payload.price, 8)
                and round(float(claims.get("gross_eur")), 2) == round(float(payload.value_eur), 2)
                and (source_quote_currency is None
                     or claims.get("source_quote_currency") == source_quote_currency)
            )
        except (ValueError, TypeError, KeyError):
            valid = False
        if not valid:
            raise HTTPException(409, "Paper-orderpreview is ongeldig of verlopen. Controleer de EUR-prijs opnieuw.")
        return round(float(claims["gross_eur"]), 2)

    async def get_paper_price_eur(self, user_id: int, bot_id: int) -> dict:
        bot = await self.repository.get_bot_config(user_id, bot_id)
        if not bot:
            raise HTTPException(404, "Bot niet gevonden.")
        if bot.get("is_live"):
            raise HTTPException(400, "EUR Paper-prijs is alleen beschikbaar voor Paper-bots.")
        symbol = str(bot.get("symbol") or "").upper()
        if not symbol:
            raise HTTPException(409, "Botasset ontbreekt.")
        checked = await self._verified_paper_trade_quote(bot, symbol)
        return {
            "bot_id": bot_id, "symbol": symbol,
            "price_eur": checked["market_price_eur"],
            "quote_currency": checked["quote_currency"],
            "source_observed_at": checked["market_price_at"],
            "fx_eur_per_unit": checked["market_fx_eur_per_unit"],
            "fx_observed_at": checked["market_fx_as_of"],
        }

    async def _verified_paper_trade_quote(self, bot: Dict[str, Any], symbol: str) -> dict:
        from backend.services.portfolio_fx_service import trade_quote_context
        market_id = bot.get("market_id")
        if market_id is not None:
            catalog_quote = str(bot.get("quote_currency") or "").upper()
            market = (await self.repository.get_valuatable_exact_market_prices([int(market_id)])).get(int(market_id))
            if not market or str(market.get("symbol") or "").upper() != symbol:
                raise HTTPException(409, "Geen gecontroleerde koers voor het gekozen handelspaar.")
        else:
            catalog_quote = (await self.repository.get_asset_quote_currencies([symbol])).get(symbol)
            market = (await self.repository.get_valuatable_market_prices([symbol])).get(symbol)
        quote = str((market or {}).get("quote_currency") or "").upper()
        if quote != str(catalog_quote or "").upper():
            raise HTTPException(409, "De koersvaluta komt niet overeen met de asset. Controleer de bron opnieuw.")
        fx = (await self.repository.get_portfolio_fx_rates()).get(quote)
        price_at = (market or {}).get("source_observed_at" if market_id is not None else "observed_at")
        checked = trade_quote_context(
            price=(market or {}).get("price"),
            price_at=price_at,
            row_quote=quote, catalog_quote=catalog_quote,
            usd_fx=None, quote_fx=fx, require_usd=False,
        )
        if checked.get("reason"):
            reason = checked["reason"]
            messages = {
                "market_price_stale": "Geen recente, gecontroleerde koers voor deze Paper-order. Controleer de bron en probeer opnieuw.",
                "market_quote_eur_fx_unavailable": "Geen recente EUR-omrekening voor deze Paper-order. Probeer opnieuw zodra de bron is bijgewerkt.",
                "trade_quote_sources_out_of_sync": "Koers en EUR-omrekening zijn niet van hetzelfde bronmoment. Probeer later opnieuw.",
            }
            raise HTTPException(409, {
                "code": "PAPER_TRADE_QUOTE_UNAVAILABLE",
                "reason": reason,
                "message": messages.get(reason, "Geen gecontroleerde koers en omrekening voor deze Paper-order. Probeer later opnieuw."),
                "price_source_observed_at": _utc_iso(price_at),
                "fx_source_observed_at": _utc_iso((fx or {}).get("observed_at")),
            })
        return checked

    @staticmethod
    def _safety_contract(decision: Dict[str, Any], is_live: bool, *, historical: bool = False) -> dict:
        """Expose the saved guardrail result without rerunning market checks on a read."""
        result = decision.get("guardrails_result")
        checked_at = BotService._parse_execution_timestamp(
            decision.get("guardrails_checked_at") or (decision.get("created_at") if result else None)
        )
        proposed = float((result or {}).get("original_amount_eur") or decision.get("requested_amount_eur") or 0)
        allowed = float((result or {}).get("adjusted_amount_eur") or 0)
        blocked_by = (result or {}).get("blocked_by")
        state = "missing"
        if isinstance(result, dict):
            if blocked_by in {"guardrails_error", "cash_unavailable", "market_price_stale", "unsupported_live_currency"}:
                state = "error"
            elif blocked_by or (proposed > 0 and result.get("allowed") is False):
                state = "blocked"
            elif proposed > 0 and result.get("allowed") is True:
                state = "reduced" if allowed < proposed - 0.01 else "allowed"
            else:
                state = "no_proposal"
        limit_state = state
        stale_after_minutes = 60 if is_live else 1440
        if not historical and checked_at and state not in {"missing", "error"}:
            if (datetime.now(timezone.utc) - checked_at).total_seconds() / 60 > stale_after_minutes:
                state = "stale"
        if not historical and decision.get("status") in {"executed", "skipped"}:
            state = decision["status"]
        if not historical and decision.get("status") == "failed_execution":
            state = "error"
        next_steps = {
            "missing": "Laat de bot een nieuwe beslissing en veiligheidscheck maken.",
            "stale": "Ververs de beslissing en veiligheidscheck voordat je handelt.",
            "blocked": "Controleer de risicolimieten en het beschikbare kassaldo.",
            "error": "Probeer de veiligheidscheck opnieuw; plaats nog geen order.",
            "reduced": "Controleer het toegestane bedrag voordat je bevestigt.",
            "no_proposal": "Er is nu geen koopvoorstel. Bekijk de laatste beslissing.",
            "executed": "Bekijk de bevestigde trade.",
            "skipped": "Wacht op de volgende botcyclus.",
        }
        explanations = (result or {}).get("explanations") or []
        if not isinstance(explanations, list):
            explanations = []
        limiting_rule = explanations[0].get("code") if state == "reduced" and explanations and isinstance(explanations[0], dict) else None
        return {
            "state": state,
            "checked_at": checked_at.isoformat() if checked_at else None,
            "stale_after_minutes": stale_after_minutes,
            "proposed_amount_eur": round(proposed, 2),
            "allowed_amount_eur": round(allowed, 2) if state in {"allowed", "reduced"} else 0,
            "checked_amount_eur": round(allowed, 2),
            "limit_state": limit_state,
            "explanations": explanations,
            "execution_failure": decision.get("execution_failure"),
            "reason_code": "failed_execution" if not historical and decision.get("status") == "failed_execution" else blocked_by or limiting_rule or state,
            "reason": decision.get("execution_failure") or (result or {}).get("reason") or decision.get("strategy_reason"),
            "next_step": next_steps.get(state, "Controleer de botinstellingen."),
            "decision_id": decision.get("id"),
            "bot_id": decision.get("bot_id"),
        }

    async def _paper_manual_buy_match(self, user_id: int, bot: Dict[str, Any], payload: BotManualOrderSchema) -> Dict[str, Any]:
        """Use the same owner-scoped setup match as Analyse before a Paper buy.

        A manual Paper buy must not silently bypass saved score conditions. An
        unbounded setup has no score condition to enforce; this preserves fixed
        calendar DCA when score data is absent.
        """
        if bot.get("is_live") or payload.side != "buy":
            return {"allowed": True, "status": "not_applicable"}

        from backend.infrastructure.repositories.setup_repository import SetupRepository
        from backend.services.setup_market_match_service import SetupMarketMatchService

        setup_id = bot.get("setup_id")
        setup = await SetupRepository(self.session).get_setup_by_id(setup_id, user_id) if setup_id else None
        if (not setup or str(setup.get("symbol") or "").upper() != payload.symbol
                or setup.get("market_id") != bot.get("market_id")):
            return {
                "allowed": False, "status": "unverified_setup",
                "message": "De gekoppelde setup voor deze Paper-bot is niet eenduidig te controleren.",
                "safe_next_step": "Controleer de gekoppelde strategie en setup voordat je een kooporder plaatst.",
            }

        # A manual Paper buy still belongs to its saved calendar plan. The
        # worker checks this cadence before proposing a DCA buy; the preview
        # and locked confirmation must apply the same rule.
        if str(setup.get("setup_type") or "").lower() == "dca":
            today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
            if not dca_due_on_date(setup, today):
                return {
                    "allowed": False, "status": "dca_not_due", "setup_id": setup_id,
                    "message": "Vandaag is geen geplande koopdag voor deze DCA-setup.",
                    "safe_next_step": "Wacht op de opgeslagen koopdag of pas eerst bewust je plan aan.",
                }
            period_start, period_end = dca_execution_period(setup, today)
            existing_order = await self.repository.get_dca_period_buy(
                user_id, payload.bot_id, period_start, period_end,
            )
            if existing_order:
                order_status = str(existing_order.get("status") or "")
                if order_status in {"filled", "partial"}:
                    message = "In deze DCA-periode is al een Paper-koop uitgevoerd."
                    next_step = "Bekijk de uitgevoerde trade; de volgende koop hoort bij de volgende periode."
                elif order_status in {"ready", "pending"}:
                    if existing_order.get("decision_id") is not None:
                        message = (
                            "Voor deze DCA-periode staat al een koopvoorstel klaar. "
                            "Een aankoop is nog niet bevestigd."
                        )
                        next_step = "Beoordeel het bestaande voorstel bij deze bot; maak geen tweede kooporder."
                    else:
                        message = (
                            "Voor deze DCA-periode staat al een handmatige Paper-kooporder klaar. "
                            "Een aankoop is nog niet bevestigd."
                        )
                        next_step = "Controleer de bestaande orderstatus voordat je opnieuw probeert."
                else:
                    message = (
                        "Een Paper-kooporder voor deze DCA-periode wordt verwerkt of heeft "
                        "een onzekere status. Een aankoop is nog niet bevestigd."
                    )
                    next_step = "Controleer de bestaande orderstatus; plaats geen tweede kooporder."
                return {
                    "allowed": False, "status": "dca_period_already_used", "setup_id": setup_id,
                    "message": message, "safe_next_step": next_step,
                    "existing_order_id": existing_order.get("order_id"),
                    "existing_order_status": order_status,
                    "existing_decision_id": existing_order.get("decision_id"),
                }

        has_score_conditions = any(
            setup.get(f"{limit}_{component}_score") is not None
            for component in ("benchmark", "market", "macro", "technical")
            for limit in ("min", "max")
        )
        if not has_score_conditions:
            return {"allowed": True, "status": "unconfigured", "setup_id": setup_id}

        assessment = await SetupMarketMatchService(self.session).for_asset(
            user_id, payload.symbol, setups=[setup], market_id=bot.get("market_id")
        )
        match = next((item for item in assessment["matches"] if item.get("setup_id") == setup_id), None)
        status = match.get("status") if match else "unverified_setup"
        if status == "matches":
            return {"allowed": True, "status": status, "setup_id": setup_id}
        missing = assessment.get("missing_indicators") or {}
        missing_names = {category: list(names) for category, names in missing.items() if names}
        indicative = assessment.get("indicative_component_scores") or {}
        if status == "insufficient_data" and missing_names and set(indicative) == {"market", "macro", "technical"}:
            from backend.domain.setup_market_match import match_setup
            provisional = match_setup(setup, indicative, assessment.get("benchmark_weights"))
            if provisional.get("status") == "matches":
                names = ", ".join(f"{category}: {name}" for category, entries in missing_names.items() for name in entries)
                if payload.missing_indicator_acknowledged:
                    return {"allowed": True, "status": "partial_confirmed", "setup_id": setup_id,
                            "missing_indicators": missing_names}
                return {
                    "allowed": False, "status": "indicator_confirmation_required", "setup_id": setup_id,
                    "missing_indicators": missing_names,
                    "message": f"De overige geverifieerde indicators passen voorlopig bij de setup, maar {names} heeft geen actuele score. Wil je deze Paper-koop na controle toch doen?",
                    "safe_next_step": "Bekijk de ontbrekende bron en bevestig alleen als je bewust zonder die indicator wilt kopen.",
                }
        if status == "outside_conditions":
            labels = {"benchmark": "Benchmark", "market": "Markt", "macro": "Macro", "technical": "Technisch"}
            outside_details = []
            for component, values in (match.get("components") or {}).items():
                if not isinstance(values, dict) or values.get("within_range") is not False:
                    continue
                score = values.get("score")
                minimum = values.get("minimum")
                maximum = values.get("maximum")
                if score is not None and minimum is not None and score < minimum:
                    outside_details.append(f"{labels.get(component, component)} {score:g} ligt onder minimum {minimum:g}")
                elif score is not None and maximum is not None and score > maximum:
                    outside_details.append(f"{labels.get(component, component)} {score:g} ligt boven maximum {maximum:g}")
            reason = "; ".join(outside_details) or "De gemeten scores vallen buiten de opgeslagen setupvoorwaarden"
            message = f"{reason}. Deze Paper-koop wacht."
            next_step = "Controleer de setupvoorwaarden en laat de bot opnieuw beoordelen."
        else:
            message = "De actuele markt-, macro- en technische scores zijn niet compleet geverifieerd. Deze Paper-koop wacht."
            next_step = "Wacht op complete, actuele scores en laat de bot opnieuw beoordelen."
        return {
            "allowed": False, "status": status, "setup_id": setup_id,
            "message": message, "safe_next_step": next_step,
        }

    async def _live_missing_indicator_buy_ack(self, user_id: int, bot: Dict[str, Any],
                                               payload: BotManualOrderSchema) -> Dict[str, Any]:
        """Require a conscious choice when a live buy relies on an incomplete score.

        This adds a guard to the existing manual preflight. It never weakens
        exchange, price, budget, idempotency, or live-decision checks.
        """
        if not bot.get("is_live") or payload.side != "buy" or not bot.get("setup_id"):
            return {"allowed": True}
        from backend.infrastructure.repositories.setup_repository import SetupRepository
        from backend.services.setup_market_match_service import SetupMarketMatchService
        from backend.domain.setup_market_match import match_setup

        setup = await SetupRepository(self.session).get_setup_by_id(bot["setup_id"], user_id)
        if (not setup or str(setup.get("symbol") or "").upper() != payload.symbol
                or setup.get("market_id") != bot.get("market_id")):
            return {"allowed": True}
        assessment = await SetupMarketMatchService(self.session).for_asset(
            user_id, payload.symbol, setups=[setup], market_id=bot.get("market_id"))
        missing = {category: list(names) for category, names in
                   (assessment.get("missing_indicators") or {}).items() if names}
        indicative = assessment.get("indicative_component_scores") or {}
        if not missing or set(indicative) != {"market", "macro", "technical"}:
            return {"allowed": True}
        provisional = match_setup(setup, indicative, assessment.get("benchmark_weights"))
        if provisional.get("status") != "matches":
            return {"allowed": True}
        if payload.missing_indicator_acknowledged:
            return {"allowed": True, "missing_indicators": missing}
        names = ", ".join(f"{category}: {name}" for category, entries in missing.items() for name in entries)
        return {"allowed": False, "missing_indicators": missing,
                "message": f"De overige geverifieerde indicators passen voorlopig bij de setup, maar {names} heeft geen actuele score. Wil je deze Live-koop na controle toch doen?",
                "safe_next_step": "Bekijk de ontbrekende bron, bevestig bewust en doorloop daarna de volledige Live-preflight."}

    def _bot_contract(self, bot: Optional[dict]) -> dict:
        if not bot:
            return {
                "bot": None,
                "bot_id": None,
                "strategy_id": None,
                "verified": {"bot": False},
            }

        budget = {
            "total_eur": float(bot.get("budget_total_eur") or 0),
            "daily_limit_eur": float(bot.get("budget_daily_limit_eur") or 0),
            "min_order_eur": float(bot.get("budget_min_order_eur") or 0),
            "max_order_eur": float(bot.get("budget_max_order_eur") or 0),
            "max_asset_exposure_pct": float(100 if bot.get("max_asset_exposure_pct") is None else bot["max_asset_exposure_pct"]),
        }
        strategy = None
        if bot.get("strategy_id"):
            strategy = {
                "id": bot.get("strategy_id"),
                "name": bot.get("strategy_name"),
                "setup_type": bot.get("setup_type"),
                "symbol": bot.get("symbol"),
                "timeframe": bot.get("timeframe"),
                "setup": {
                    "id": bot.get("setup_id"),
                    "name": bot.get("setup_name"),
                    "setup_type": bot.get("setup_type"),
                    "symbol": bot.get("setup_symbol") or bot.get("symbol"),
                    "timeframe": bot.get("setup_timeframe"),
                    "dca_frequency": bot.get("dca_frequency"),
                    "dca_trigger_mode": bot.get("dca_trigger_mode"),
                    "dca_day": bot.get("dca_day"),
                    "dca_month_day": bot.get("dca_month_day"),
                },
            }
        normalized_bot = {
            "id": bot.get("id"),
            "bot_id": bot.get("id"),
            "market_id": bot.get("market_id"),
            "quote_currency": bot.get("quote_currency"),
            "trading_pair": (
                f"{bot.get('symbol')}/{bot.get('quote_currency')}"
                if bot.get("market_id") and bot.get("symbol") and bot.get("quote_currency")
                else None
            ),
            "name": bot.get("name"),
            "strategy_id": bot.get("strategy_id"),
            "is_active": bool(bot.get("is_active", True)),
            "is_live": bool(bot.get("is_live")),
            "mode": bot.get("mode"),
            "cadence": bot.get("cadence"),
            "risk_profile": bot.get("risk_profile") or "balanced",
            "base_currency": bot.get("base_currency") or "EUR",
            "symbol": bot.get("symbol"),
            "budget": budget,
            "paper_initial_cash_eur": float(bot.get("paper_initial_cash_eur") or 0),
            "strategy": strategy,
            "dca_schedule_status": _dca_schedule_status(
                strategy.get("setup") if strategy else None, date.today(), bot
            ),
            "created_at": bot["created_at"].isoformat() if bot.get("created_at") else None,
            "updated_at": bot["updated_at"].isoformat() if bot.get("updated_at") else None,
        }
        return {
            "bot": normalized_bot,
            "bot_id": bot.get("id"),
            "strategy_id": bot.get("strategy_id"),
            "mode": bot.get("mode"),
            "is_live": bool(bot.get("is_live")),
            "budget": budget,
            "strategy": strategy,
            "verified": {"bot": True},
        }

    # ==========================
    # BOT CONFIGS
    # ==========================
    async def get_bot_configs(self, user_id: int) -> List[dict]:
        rows = await self.repository.get_bot_configs(user_id)
        paper_assessments = await self.repository.latest_paper_assessments(user_id)
        out = []
        for r in rows:
            strategy = None
            if r.get("strategy_id"):
                strategy = {
                    "id": r["strategy_id"],
                    "setup_type": r["setup_type"],
                    "name": r["strategy_name"],
                    "timeframe": r["timeframe"],
                    "setup": {
                        "id": r["setup_id"],
                        "name": r["setup_name"],
                        "setup_type": r["setup_type"],
                        "symbol": r["symbol"],
                        "timeframe": r.get("setup_timeframe"),
                        "dca_frequency": r.get("dca_frequency"),
                        "dca_trigger_mode": r.get("dca_trigger_mode"),
                        "dca_day": r.get("dca_day"),
                        "dca_month_day": r.get("dca_month_day"),
                    },
                }
            out.append({
                "id": r["id"],
                "bot_id": r["id"],
                "name": r["name"],
                "is_active": bool(r["is_active"]),
                "is_live": bool(r["is_live"]),
                "mode": r["mode"],
                "cadence": r["cadence"],
                "risk_profile": r["risk_profile"] or "balanced",
                "strategy_id": r.get("strategy_id"),
                "symbol": r.get("symbol"),
                "market_id": r.get("market_id"),
                "quote_currency": r.get("quote_currency"),
                "provider_symbol": r.get("provider_symbol"),
                "tradingview_symbol": r.get("tradingview_symbol"),
                "paper_last_assessment": paper_assessments.get(int(r["id"])),
                "base_currency": r.get("base_currency") or "EUR",
                "paper_initial_cash_eur": float(r.get("paper_initial_cash_eur") or 0),
                "last_run": r["last_run"].isoformat() if r.get("last_run") else None,
                "budget": {
                    "total_eur": float(r["budget_total_eur"] or 0),
                    "daily_limit_eur": float(r["budget_daily_limit_eur"] or 0),
                    "min_order_eur": float(r["budget_min_order_eur"] or 0),
                    "max_order_eur": float(r["budget_max_order_eur"] or 0),
                    "max_asset_exposure_pct": float(100 if r["max_asset_exposure_pct"] is None else r["max_asset_exposure_pct"]),
                },
                "strategy": strategy,
                "dca_schedule_status": _dca_schedule_status(
                    strategy.get("setup") if strategy else None, date.today(), r
                ),
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            })
        return out

    async def validate_bot_payload(self, raw_payload: dict, user_id: int, is_update: bool = False,
                                   bot_id: Optional[int] = None, changed_fields: Optional[set[str]] = None):
        """
        Meticulously validates bot configuration inputs. Prevent bad data
        from entering the database and prevent name conflicts (idempotency/flaky protection).
        """
        # 1. Name unique check
        name = raw_payload.get("name")
        if name:
            if not isinstance(name, str) or not name.strip():
                raise HTTPException(400, "Botnaam is verplicht en mag niet leeg zijn.")
            raw_payload["name"] = name.strip()
            if len(raw_payload["name"]) > 80:
                raise HTTPException(400, "Botnaam mag maximaal 80 karakters bevatten.")

            # Check duplicate name for the user
            duplicate_query = text("""
                SELECT id FROM bot_configs
                WHERE user_id = :user_id AND LOWER(name) = LOWER(:name)
            """)
            res = await self.session.execute(duplicate_query, {"user_id": user_id, "name": name.strip()})
            duplicate = res.fetchone()
            if duplicate:
                # If we're updating, allow same name if it's the current bot itself
                if not is_update or duplicate[0] != bot_id:
                    raise HTTPException(409, f"Een botconfiguratie met de naam '{name}' bestaat al.")

        # 2. Strategy ownership check
        strategy_id = raw_payload.get("strategy_id")
        if strategy_id is not None:
            strategy_query = text("""
                SELECT s.id, COALESCE(s.symbol, raw.data->>'symbol', st.symbol) AS symbol,
                       s.market_id, st.market_id AS setup_market_id,
                       st.setup_type, s.base_amount, s.execution_mode,
                       s.decision_curve, s.data, st.dca_frequency
                FROM strategies s
                LEFT JOIN setups st ON st.id = s.setup_id
                LEFT JOIN LATERAL (SELECT s.data::jsonb AS data) raw ON TRUE
                WHERE s.id = :strategy_id AND s.user_id = :user_id
            """)
            res_strat = await self.session.execute(strategy_query, {"strategy_id": strategy_id, "user_id": user_id})
            strategy_row = res_strat.fetchone()
            if not strategy_row:
                raise HTTPException(400, f"De opgegeven strategy_id ({strategy_id}) bestaat niet of is niet van jou.")
            if strategy_row[1]:
                # The owner-scoped strategy is authoritative for a bot's
                # asset. Workspace context is only presentation context and
                # must never leak a previously selected asset into a new bot.
                raw_payload["symbol"] = str(strategy_row[1]).upper()
            strategy_market_id = strategy_row[2]
            setup_market_id = strategy_row[3]
            if strategy_market_id != setup_market_id:
                raise HTTPException(409, "Strategie en setup gebruiken niet hetzelfde handelspaar.")
            if is_update and "market_id" in raw_payload and raw_payload["market_id"] != strategy_market_id:
                raise HTTPException(409, "Het handelspaar van deze bot kan niet worden gewijzigd.")
            raw_payload["market_id"] = strategy_market_id

            duplicate_strategy_query = text("""
                SELECT id FROM bot_configs
                WHERE user_id = :user_id AND strategy_id = :strategy_id
                ORDER BY id ASC
                LIMIT 1
            """)
            res_duplicate_strategy = await self.session.execute(
                duplicate_strategy_query,
                {"strategy_id": strategy_id, "user_id": user_id},
            )
            duplicate_strategy = res_duplicate_strategy.fetchone()
            if duplicate_strategy and (not is_update or duplicate_strategy[0] != bot_id):
                raise HTTPException(
                    409,
                    f"Voor strategy_id {strategy_id} bestaat al bot #{duplicate_strategy[0]}. Werk die bot bij in plaats van een tweede bot te maken."
                )

        # 3. Budget checks
        budget_total = raw_payload.get("budget_total_eur", 0.0)
        paper_initial_cash = raw_payload.get("paper_initial_cash_eur", 0.0)
        budget_daily = raw_payload.get("budget_daily_limit_eur", 0.0)
        budget_min = raw_payload.get("budget_min_order_eur", 0.0)
        budget_max = raw_payload.get("budget_max_order_eur", 0.0)

        # Basic non-negative validation
        for label, val in [
            ("budget_total_eur", budget_total),
            ("paper_initial_cash_eur", paper_initial_cash),
            ("budget_daily_limit_eur", budget_daily),
            ("budget_min_order_eur", budget_min),
            ("budget_max_order_eur", budget_max)
        ]:
            if val is not None:
                try:
                    num_val = float(val)
                    if not math.isfinite(num_val) or num_val < 0:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise HTTPException(400, f"{label} moet een positief getal (of 0) zijn.")

        try:
            paper_cash_cents = Decimal(str(paper_initial_cash or 0)) * 100
        except InvalidOperation:
            raise HTTPException(400, "Virtueel Paper-startkapitaal moet in hele eurocenten zijn.")
        if paper_cash_cents != paper_cash_cents.to_integral_value():
            raise HTTPException(400, "Virtueel Paper-startkapitaal moet in hele eurocenten zijn.")
        raw_payload["paper_initial_cash_eur"] = float(paper_cash_cents / 100)

        # Logical budget consistency validations
        budget_total_num = float(budget_total or 0)
        budget_daily_num = float(budget_daily or 0)
        budget_min_num = float(budget_min or 0)
        budget_max_num = float(budget_max or 0)

        if budget_total and budget_daily:
            if budget_daily_num > budget_total_num:
                raise HTTPException(400, "Daglimiet (budget_daily_limit_eur) mag niet groter zijn dan het totaal budget.")

        if budget_min and budget_max:
            if budget_min_num > budget_max_num:
                raise HTTPException(400, "budget_min_order_eur mag niet groter zijn dan budget_max_order_eur.")

        if budget_max and budget_total:
            if budget_max_num > budget_total_num:
                raise HTTPException(400, "budget_max_order_eur mag niet groter zijn dan het totaal budget.")

        is_live = bool(raw_payload.get("is_live"))
        if is_live and float(paper_initial_cash or 0) > 0:
            raise HTTPException(400, "Virtueel Paper-startkapitaal kan niet op een live bot worden gezet.")
        if float(paper_initial_cash or 0) > 0 and str(raw_payload.get("base_currency") or "EUR").upper() != "EUR":
            raise HTTPException(400, "Virtueel Paper-startkapitaal vereist EUR als basisvaluta.")
        mode_value = str(raw_payload.get("mode") or "manual").lower()
        is_active = bool(raw_payload.get("is_active", True))
        requires_budget = is_active and (is_live or mode_value in {"semi-auto", "auto"})
        if requires_budget:
            missing = [
                label for label, value in [
                    ("budget_total_eur", budget_total_num),
                    ("budget_daily_limit_eur", budget_daily_num),
                    ("budget_min_order_eur", budget_min_num),
                    ("budget_max_order_eur", budget_max_num),
                ]
                if value <= 0
            ]
            if missing:
                raise HTTPException(
                    400,
                    f"Live of automatische bots vereisen expliciete budgetlimieten: {', '.join(missing)}."
                )

        # A confirmed DCA strategy is the single source of the purchase
        # amount. Bot limits may be chosen freely, but an active bot must be
        # able to fund the complete saved amount range. Existing manual bots
        # retain their old configuration until their limits are edited.
        if strategy_id is not None and len(strategy_row) >= 9 and str(strategy_row[4] or "").lower() == "dca":
            if len(strategy_row) >= 10 and strategy_row[9] in {"daily", "weekly", "monthly"}:
                raw_payload["cadence"] = strategy_row[9]
            strategy_data = strategy_row[8]
            if isinstance(strategy_data, str):
                try:
                    strategy_data = json.loads(strategy_data)
                except ValueError:
                    strategy_data = {}
            strategy_data = strategy_data if isinstance(strategy_data, dict) else {}
            curve = strategy_row[7]
            if isinstance(curve, str):
                try:
                    curve = json.loads(curve)
                except ValueError:
                    curve = None
            semantics = strategy_data.get("dca_amount_semantics")
            if strategy_row[6] == "fixed" and not curve:
                semantics = "planned_exact"
            bounds = confirmed_dca_amount_bounds({
                "setup_type": "dca", "execution_mode": strategy_row[6],
                "base_amount": float(strategy_row[5]) if strategy_row[5] is not None else None,
                "decision_curve": curve,
                "dca_amount_semantics": semantics,
            })
            dca_execution_changed = bool(changed_fields and changed_fields.intersection({
                "mode", "is_active", "strategy_id", "budget_total_eur", "budget_daily_limit_eur",
                "budget_min_order_eur", "budget_max_order_eur", "paper_initial_cash_eur",
            }))
            if not bounds and (not is_update or dca_execution_changed):
                raise HTTPException(400, "Koppel eerst een DCA-strategie met een bevestigd aankoopbedrag.")
            if bounds and (not is_update or dca_execution_changed):
                minimum_plan, maximum_plan = bounds
                if budget_total_num + 0.005 < maximum_plan:
                    raise HTTPException(400, f"De totale botlimiet moet minstens €{maximum_plan:.2f} zijn voor dit DCA-plan.")
                if mode_value != "manual":
                    if budget_daily_num + 0.005 < maximum_plan or budget_max_num + 0.005 < maximum_plan:
                        raise HTTPException(400, f"Daglimiet en maximale order moeten minstens €{maximum_plan:.2f} zijn voor dit DCA-plan.")
                    if budget_min_num - 0.005 > minimum_plan:
                        raise HTTPException(400, f"Minimale order mag hoogstens €{minimum_plan:.2f} zijn voor dit DCA-plan.")
                    if mode_value == "auto" and not is_update and not is_live and is_active and float(paper_initial_cash or 0) + 0.005 < maximum_plan:
                        raise HTTPException(400, f"Een automatische Paper-bot heeft minstens €{maximum_plan:.2f} startkapitaal nodig voor de eerste DCA-koop.")

        if is_live and is_active:
            keys = await self.exchange_repo.get_active_keys(user_id)
            if not keys:
                raise HTTPException(400, "Koppel eerst een exchange voordat deze live bot wordt geactiveerd.")

        # 4. Exposure check
        exposure = raw_payload.get("max_asset_exposure_pct")
        if exposure is not None:
            try:
                num_exp = float(exposure)
                if num_exp < 0.0 or num_exp > 100.0:
                    raise ValueError()
            except (ValueError, TypeError):
                raise HTTPException(400, "max_asset_exposure_pct moet een getal tussen 0.0 en 100.0 zijn.")

        # 5. List options validation
        cadence = raw_payload.get("cadence")
        if cadence is not None:
            cadence_value = str(cadence).lower()
            if cadence_value not in ["hourly", "daily", "weekly", "monthly"]:
                raise HTTPException(400, "cadence moet één van 'hourly', 'daily', 'weekly', of 'monthly' zijn.")
            raw_payload["cadence"] = cadence_value

        mode = raw_payload.get("mode")
        if mode is not None:
            mode_value = str(mode).lower()
            if mode_value == "semi":
                raw_payload["mode"] = "semi-auto"
                mode_value = "semi-auto"
            if mode_value not in ["manual", "semi-auto", "auto"]:
                raise HTTPException(400, "mode moet één van 'manual', 'semi-auto', of 'auto' zijn.")
            raw_payload["mode"] = mode_value

        risk = raw_payload.get("risk_profile")
        if risk is not None:
            risk_value = str(risk).lower()
            if risk_value not in ["conservative", "balanced", "aggressive"]:
                raise HTTPException(400, "risk_profile moet één van 'conservative', 'balanced', of 'aggressive' zijn.")
            raw_payload["risk_profile"] = risk_value

        base_currency = raw_payload.get("base_currency")
        if base_currency is not None:
            currency_value = str(base_currency).upper()
            if currency_value not in {"EUR", "USD"}:
                raise HTTPException(400, "base_currency moet EUR of USD zijn.")
            raw_payload["base_currency"] = currency_value

    async def create_bot_config(self, payload: BotConfigCreateSchema, user_id: int) -> dict:
        data = payload.dict()
        data["user_id"] = user_id
        data.setdefault("is_live", False)
        data.setdefault("symbol", None)

        # Meticulously validate payload
        await self.validate_bot_payload(data, user_id, is_update=False)

        initial_cash = float(data.get("paper_initial_cash_eur") or 0)
        if not data["is_live"] and initial_cash > 0:
            symbol = str(data.get("symbol") or "").strip().upper()
            if not symbol:
                raise HTTPException(400, "Geen gekoppelde asset voor Paper-startkapitaal gevonden.")
        bot_id = await self.repository.create_bot_config(data)
        if data["is_live"] and not data["is_active"]:
            await FinnCoachFeedService(self.session).publish(
                user_id=user_id, event_key=f"live-bot-paused:{bot_id}",
                event_type="live_bot_paused", subject_type="bot", subject_id=str(bot_id),
                subject=data["name"], symbol=data.get("symbol"), priority=4,
                evidence={"status": "paused", "bot_id": bot_id, "is_live": True,
                          "is_active": False},
            )
        if not data["is_live"] and initial_cash > 0:
            credited = await self.repository.seed_initial_paper_cash(
                user_id=user_id, bot_id=bot_id, symbol=symbol, amount_eur=initial_cash,
            )
            if not credited:
                raise HTTPException(409, "Paper-startkapitaal is al geboekt.")
        await self.session.commit()
        bot = await self.repository.get_bot_config(user_id, bot_id)
        if bot and bot.get("setup_id"):
            from backend.services.setup_service import SetupService
            SetupService._notify_coach_feed(
                user_id, str(bot.get("setup_symbol") or bot.get("symbol") or ""),
                bot.get("market_id"),
            )
        return {"ok": True, "id": bot_id, **self._bot_contract(bot)}

    async def transfer_paper_cash(
        self, *, user_id: int, source_bot_id: int, target_bot_id: int,
        amount_eur: Decimal, idempotency_key: str,
    ) -> dict:
        if source_bot_id == target_bot_id:
            raise HTTPException(422, "Kies twee verschillende Paper-bots.")
        amount = Decimal(str(amount_eur))
        if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
            raise HTTPException(422, "Het bedrag moet positief zijn en hele eurocenten bevatten.")
        try:
            result = await self.repository.transfer_paper_cash(
                user_id=user_id, source_bot_id=source_bot_id,
                target_bot_id=target_bot_id, amount_eur=str(amount.quantize(Decimal("0.01"))),
                idempotency_key=idempotency_key,
            )
            await self.session.commit()
        except ValueError as exc:
            await self.session.rollback()
            messages = {
                "paper_transfer_key_reused": "Deze overboekingscode hoort bij een andere overboeking.",
                "paper_transfer_bot_invalid": "Een van deze Paper-bots is niet beschikbaar voor dit account.",
                "paper_transfer_unverified_ledger": "Een bot heeft nog niet geverifieerde Paper-transacties.",
                "paper_transfer_insufficient_cash": "De bronbot heeft onvoldoende beschikbare Paper-kas.",
            }
            raise HTTPException(409, messages.get(str(exc), "Paper-overboeking geweigerd.")) from exc
        if not result["replayed"]:
            try:
                await asyncio.to_thread(sync_snapshot_all_for_user, user_id)
            except Exception:
                logger.exception("Paper portfolio snapshot after transfer failed for user=%s", user_id)
        return {"ok": True, **result, "amount_eur": float(amount),
                "source_bot_id": source_bot_id, "target_bot_id": target_bot_id}

    async def update_bot_config(self, bot_id: int, payload: BotConfigUpdateSchema, user_id: int) -> dict:
        # Match the order-submission lock order. History and validation must
        # observe any sending intent committed before this update can proceed.
        await self.repository.lock_live_account(user_id)
        await self.repository.lock_bot_config(user_id, bot_id)
        existing = await self.repository.get_bot_config(user_id, bot_id)
        if not existing:
            raise HTTPException(404, "Bot niet gevonden")

        # The repository ignores NULL values via COALESCE. Validate against the
        # same effective configuration that the UPDATE will persist.
        updates = payload.dict(exclude_unset=True, exclude_none=True)
        risk_acknowledged = bool(updates.pop("risk_acknowledged", False))
        # Handle aliases
        if "total_eur" in updates: updates["budget_total_eur"] = updates.pop("total_eur")
        if "daily_limit_eur" in updates: updates["budget_daily_limit_eur"] = updates.pop("daily_limit_eur")
        if "min_order_eur" in updates: updates["budget_min_order_eur"] = updates.pop("min_order_eur")
        if "max_order_eur" in updates: updates["budget_max_order_eur"] = updates.pop("max_order_eur")

        funding_amount = None
        if "paper_initial_cash_eur" in updates:
            requested_cash = float(updates["paper_initial_cash_eur"] or 0)
            existing_cash = float(existing.get("paper_initial_cash_eur") or 0)
            if requested_cash == existing_cash:
                updates.pop("paper_initial_cash_eur")
            elif existing_cash > 0 or requested_cash <= 0:
                raise HTTPException(409, "Paper-startkapitaal kan slechts eenmaal worden ingesteld.")
            else:
                funding_amount = requested_cash

        # Merge updates on top of existing config for cross-field consistency validations
        merged = dict(existing)
        for k, v in updates.items():
            merged[k] = v

        if ("is_live" in updates and bool(updates["is_live"]) != bool(existing.get("is_live"))
                and await self.repository.has_execution_history(user_id, bot_id)):
            raise HTTPException(409, {
                "code": "BOT_ENVIRONMENT_HISTORY_LOCKED",
                "message": "Deze bot heeft al order- of portefeuillehistorie. Maak een nieuwe bot voor een andere handelsomgeving.",
            })

        await self.validate_bot_payload(merged, user_id, is_update=True, bot_id=bot_id,
                                        changed_fields=set(updates))
        # Persist the validated setup cadence as well. Validation mutates the
        # merged view; the repository writes only the explicit update fields.
        if "cadence" in updates or merged.get("cadence") != existing.get("cadence"):
            updates["cadence"] = merged.get("cadence")
        pressure_event = self._bot_update_pressure_event(existing, merged, updates)
        if pressure_event and not risk_acknowledged:
            raise HTTPException(
                409,
                {
                    "code": "BOT_RISK_ACK_REQUIRED",
                    "message": "Deze bot-wijziging verhoogt risico of automatisering. Bevestig deze wijziging bewust om op te slaan.",
                    "behavioral_event": pressure_event,
                },
            )

        if funding_amount is not None:
            if not await self.repository.can_seed_existing_paper_bot(user_id=user_id, bot_id=bot_id):
                raise HTTPException(409, "Deze Paper-bot heeft al portefeuille- of orderactiviteit. Startkapitaal vereist handmatige controle.")

        updated_id = await self.repository.update_bot_config(user_id, bot_id, updates)
        if not updated_id:
            raise HTTPException(404, "Bot niet gevonden")
        if bool(merged.get("is_live")) and bool(merged.get("is_active")):
            await FinnCoachFeedService(self.session).resolve(
                user_id=user_id, event_key=f"live-bot-paused:{bot_id}",
            )

        if funding_amount is not None:
            symbol = str(merged.get("symbol") or "").strip().upper()
            if not symbol:
                raise HTTPException(400, "Geen gekoppelde asset voor Paper-startkapitaal gevonden.")
            credited = await self.repository.seed_initial_paper_cash(
                user_id=user_id, bot_id=bot_id, symbol=symbol,
                amount_eur=funding_amount,
            )
            if not credited:
                raise HTTPException(409, "Paper-startkapitaal is al geboekt.")
            
        await self.session.commit()
        bot = await self.repository.get_bot_config(user_id, bot_id)
        result = {"ok": True, **self._bot_contract(bot)}
        if pressure_event:
            result["risk_acknowledged"] = True
            result["behavioral_event"] = pressure_event
            await self._record_behavioral_risk_event(user_id, "bot_config_update", pressure_event)
        return result

    async def delete_bot_config(self, bot_id: int, user_id: int) -> dict:
        await self.repository.lock_bot_config(user_id, bot_id)
        bot = await self.repository.get_bot_config(user_id, bot_id)
        if not bot:
            raise HTTPException(404, "Bot niet gevonden")
        if await self.repository.has_execution_history(user_id, bot_id):
            raise HTTPException(409, {
                "code": "BOT_HISTORY_PRESERVED",
                "message": "Deze bot heeft orders of paper-saldohistorie. Pauzeer de bot; verwijderen zou de handelsgeschiedenis wissen.",
            })
        deleted = await self.repository.delete_bot_config(user_id, bot_id)
        if not deleted:
            raise HTTPException(404, "Bot niet gevonden")
        await self.session.commit()
        if bot.get("setup_id"):
            from backend.services.setup_service import SetupService
            SetupService._notify_coach_feed(
                user_id, str(bot.get("setup_symbol") or bot.get("symbol") or ""),
                bot.get("market_id"),
            )
        return {"ok": True, "bot_id": bot_id, "deleted": True}

    def _bot_update_pressure_event(self, existing: Dict[str, Any], merged: Dict[str, Any], updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        reasons: List[str] = []
        for field in ["budget_total_eur", "budget_daily_limit_eur", "budget_max_order_eur", "max_asset_exposure_pct", "paper_initial_cash_eur"]:
            if field not in updates:
                continue
            before = self._as_float(existing.get(field))
            after = self._as_float(merged.get(field))
            # Zero disables these optional Paper limits; positive -> zero is
            # therefore a relaxation, unlike zero asset exposure (a block).
            disabled_limit = field in {"budget_total_eur", "budget_daily_limit_eur", "budget_max_order_eur"} and before is not None and before > 0 and after == 0
            if disabled_limit:
                reasons.append(f"{field} uitgeschakeld (van {before:g} naar 0)")
            elif field in {"budget_total_eur", "budget_daily_limit_eur", "budget_max_order_eur"} and before == 0 and after is not None and after > 0:
                # Zero is an unlimited optional cap. Setting a positive cap
                # narrows the bot's permissions and is not a risk increase.
                continue
            elif before is not None and after is not None and after > before:
                reasons.append(f"{field} verhoogd van {before:g} naar {after:g}")

        if "is_live" in updates and not bool(existing.get("is_live")) and bool(merged.get("is_live")):
            reasons.append("bot naar live trading gezet")

        mode_order = {"manual": 0, "semi-auto": 1, "auto": 2}
        if "mode" in updates:
            before_mode = str(existing.get("mode") or "manual").lower()
            after_mode = str(merged.get("mode") or "manual").lower()
            if mode_order.get(after_mode, 0) > mode_order.get(before_mode, 0):
                reasons.append(f"bot mode verhoogd van {before_mode} naar {after_mode}")

        risk_order = {"conservative": 0, "balanced": 1, "aggressive": 2}
        if "risk_profile" in updates:
            before_risk = str(existing.get("risk_profile") or "balanced").lower()
            after_risk = str(merged.get("risk_profile") or "balanced").lower()
            if risk_order.get(after_risk, 1) > risk_order.get(before_risk, 1):
                reasons.append(f"risk_profile verhoogd van {before_risk} naar {after_risk}")

        if not reasons:
            return None
        return {
            "type": "plan_deviation_attempt",
            "severity": "high" if bool(merged.get("is_live")) else "medium",
            "asset": merged.get("symbol") or existing.get("symbol"),
            "bot_id": existing.get("id"),
            "strategy_id": merged.get("strategy_id") or existing.get("strategy_id"),
            "reasons": reasons,
            "source": "bot_config_update",
        }

    def _manual_order_pressure_event(self, bot: Dict[str, Any], payload: BotManualOrderSchema, notional: float) -> Dict[str, Any]:
        return {
            "type": "execution_pressure",
            "severity": "high" if bot.get("is_live") else "medium",
            "asset": payload.symbol,
            "bot_id": payload.bot_id,
            "decision_action": payload.side,
            "reasons": [
                "live manual order" if bot.get("is_live") else "manual order",
                f"orderwaarde {notional:g} EUR",
                f"side {payload.side}",
            ],
            "source": "manual_order",
        }

    def _manual_order_guardrail_event(self, bot: Dict[str, Any], payload: BotManualOrderSchema, notional: float, reason: str) -> Dict[str, Any]:
        event = self._manual_order_pressure_event(bot, payload, notional)
        event["reasons"].append(reason)
        event["source"] = "manual_order_guardrail"
        return event

    @staticmethod
    def _parse_execution_timestamp(value: Any) -> Optional[datetime]:
        if not value:
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        return None

    def _decision_freshness(self, decision: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not decision:
            return {
                "fresh": False,
                "status": "missing",
                "age_minutes": None,
                "stale_after_minutes": LIVE_EXECUTION_STALE_AFTER_MINUTES,
                "reason": "Geen bot-decision van vandaag gevonden voor deze bot.",
            }
        timestamp = (
            self._parse_execution_timestamp(decision.get("decision_ts"))
            or self._parse_execution_timestamp(decision.get("updated_at"))
            or self._parse_execution_timestamp(decision.get("created_at"))
        )
        if not timestamp:
            return {
                "fresh": False,
                "status": "unknown",
                "age_minutes": None,
                "stale_after_minutes": LIVE_EXECUTION_STALE_AFTER_MINUTES,
                "reason": "Bot-decision timestamp ontbreekt; live execution wordt geblokkeerd tot de data ververst is.",
                "decision_id": decision.get("id"),
            }
        age_minutes = max(0, int((datetime.now(timezone.utc) - timestamp).total_seconds() // 60))
        fresh = age_minutes <= LIVE_EXECUTION_STALE_AFTER_MINUTES
        return {
            "fresh": fresh,
            "status": "fresh" if fresh else "stale",
            "age_minutes": age_minutes,
            "stale_after_minutes": LIVE_EXECUTION_STALE_AFTER_MINUTES,
            "reason": None if fresh else f"Bot-decision is {age_minutes} minuten oud; ververs eerst de bot-decision of daily scores.",
            "decision_id": decision.get("id"),
            "source_timestamp": timestamp.isoformat(),
        }

    async def _latest_decision_freshness_for_bot(self, user_id: int, bot_id: int) -> Dict[str, Any]:
        decisions = await self.repository.get_bot_decisions_by_date(user_id, date.today())
        bot_decisions = [
            item for item in decisions
            if int(item.get("bot_id") or 0) == int(bot_id)
        ]
        latest = max(
            bot_decisions,
            key=lambda item: (
                self._parse_execution_timestamp(item.get("decision_ts"))
                or self._parse_execution_timestamp(item.get("updated_at"))
                or self._parse_execution_timestamp(item.get("created_at"))
                or datetime.min.replace(tzinfo=timezone.utc)
            ),
            default=None,
        )
        return self._decision_freshness(latest)

    async def require_fresh_live_decision_context(self, user_id: int, bot_id: int) -> Dict[str, Any]:
        freshness = await self._latest_decision_freshness_for_bot(user_id, bot_id)
        if not freshness.get("fresh"):
            raise HTTPException(409, {
                "code": "LIVE_EXECUTION_STALE_DATA",
                "message": "Live execution vereist een recente bot-decision context.",
                "freshness": freshness,
                "safe_next_step": "Ververs daily scores of maak eerst opnieuw een bot-decision.",
            })
        return freshness

    async def require_recent_live_preflight(self, user_id: int, bot_id: int, token: Optional[str]) -> Dict[str, Any]:
        token = str(token or "").strip()
        if not token:
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_REQUIRED",
                "message": "Live manual orders vereisen eerst een recente Finn live preflight.",
                "safe_next_step": "Vraag Finn: Doe live preflight voor deze bot-decision.",
            })
        row = await self.session.execute(text("""
            SELECT payload
            FROM ai_pending_actions
            WHERE id = :token
              AND user_id = :user_id
              AND status = 'executed'
            LIMIT 1
        """), {"token": token, "user_id": user_id})
        existing = row.mappings().first()
        if not existing:
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_INVALID",
                "message": "Live preflight token is niet gevonden of nog niet succesvol uitgevoerd.",
                "safe_next_step": "Voer de live preflight opnieuw uit via Finn.",
            })
        payload = existing["payload"] or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
        verified = result.get("verified") if isinstance(result.get("verified"), dict) else {}
        if action.get("type") != "live_preflight_bot_decision":
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_INVALID",
                "message": "Het meegegeven token is geen live preflight token.",
            })
        if int((result.get("bot_id") or (action.get("payload") or {}).get("bot_id") or 0)) != int(bot_id):
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_BOT_MISMATCH",
                "message": "Live preflight token hoort bij een andere bot.",
            })
        timestamp = self._parse_execution_timestamp(payload.get("updated_at"))
        if not timestamp:
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_TIMESTAMP_UNKNOWN",
                "message": "Live preflight timestamp ontbreekt; voer de preflight opnieuw uit.",
            })
        age_minutes = max(0, int((datetime.now(timezone.utc) - timestamp).total_seconds() // 60))
        if age_minutes > LIVE_PREFLIGHT_TOKEN_TTL_MINUTES:
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_STALE",
                "message": f"Live preflight is {age_minutes} minuten oud; voer eerst opnieuw preflight uit.",
                "age_minutes": age_minutes,
                "stale_after_minutes": LIVE_PREFLIGHT_TOKEN_TTL_MINUTES,
            })
        if not (verified.get("live_preflight") and verified.get("fresh_decision_context")):
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_NOT_APPROVED",
                "message": "Laatste live preflight was niet volledig groen.",
                "verified": verified,
                "freshness": result.get("freshness"),
                "safe_next_step": "Los de preflight-blocker op en voer daarna opnieuw preflight uit.",
            })
        return {
            "token": token,
            "age_minutes": age_minutes,
            "stale_after_minutes": LIVE_PREFLIGHT_TOKEN_TTL_MINUTES,
            "decision_id": result.get("decision_id") or (action.get("payload") or {}).get("decision_id"),
            "freshness": result.get("freshness"),
            "verified": verified,
        }

    async def _live_exchange_portfolio_context(self, user_id: int) -> Dict[str, Any]:
        key = await self._single_live_exchange_key(user_id)
        try:
            client = await ExchangeService.get_client(
                key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
            )
            balance = await ExchangeService.fetch_balance(client)
        except Exception as exc:
            logger.warning("Live exposure balance unavailable for user %s", user_id)
            raise HTTPException(503, {
                "code": "LIVE_EXPOSURE_BALANCE_UNAVAILABLE",
                "message": "De exchange-balans kon niet worden gecontroleerd; live order geblokkeerd.",
            }) from exc

        holdings = balance.get("total") if isinstance(balance, dict) else None
        if not isinstance(holdings, dict):
            raise HTTPException(503, {
                "code": "LIVE_EXPOSURE_BALANCE_UNAVAILABLE",
                "message": "De exchange gaf geen volledige balans terug; live order geblokkeerd.",
            })
        try:
            normalized = {str(currency).upper(): float(quantity or 0) for currency, quantity in holdings.items()}
            if any(not isfinite(quantity) or quantity < 0 for quantity in normalized.values()):
                raise ValueError("non-finite or negative balance")
            eur_cash = normalized.get("EUR", 0.0)
            positive_assets = {
                currency: quantity for currency, quantity in normalized.items()
                if currency != "EUR" and quantity > 1e-12
            }
        except (TypeError, ValueError) as exc:
            raise HTTPException(503, {
                "code": "LIVE_EXPOSURE_BALANCE_UNAVAILABLE",
                "message": "De exchange-balans bevat ongeldige bedragen; live order geblokkeerd.",
            }) from exc
        asset_values = {}
        for currency, quantity in positive_assets.items():
            try:
                market = await self.require_fresh_live_market_price(currency)
                price = float(market["market_price"])
            except HTTPException:
                try:
                    ticker_client = await ExchangeService.get_client(
                        key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
                    )
                    ticker = await ExchangeService.fetch_ticker(ticker_client, currency)
                    price = ExchangeService.verified_eur_ticker_price(ticker, currency)
                except Exception as ticker_exc:
                    raise HTTPException(409, {
                        "code": "LIVE_EXPOSURE_PRICE_UNAVAILABLE",
                        "message": f"Geen recente EUR-prijs voor {currency}; live order geblokkeerd.",
                        "symbol": currency,
                    }) from ticker_exc
            asset_values[currency] = quantity * price
        position_value = sum(asset_values.values())
        total_equity = eur_cash + position_value
        if total_equity <= 0:
            raise HTTPException(409, {
                "code": "LIVE_EXPOSURE_EQUITY_UNAVAILABLE",
                "message": "De exchange heeft geen berekenbare EUR-portefeuillewaarde; live order geblokkeerd.",
            })
        return {
            "total_equity": total_equity,
            "current_position_value": position_value,
            "asset_values": asset_values,
            "exchange": key.exchange_name,
        }

    async def _single_live_exchange_key(self, user_id: int):
        keys = await self.exchange_repo.get_active_keys(user_id)
        if not keys:
            raise HTTPException(409, {
                "code": "LIVE_EXCHANGE_NOT_CONNECTED",
                "message": "Koppel een exchange voordat je een live order bevestigt.",
            })
        if len(keys) != 1:
            raise HTTPException(409, {
                "code": "LIVE_EXCHANGE_AMBIGUOUS",
                "message": "Er zijn meerdere actieve exchanges. Houd er één actief voordat je live handelt.",
            })
        return keys[0]

    async def require_live_order_risk_context(
        self,
        user_id: int,
        bot: Dict[str, Any],
        payload: BotManualOrderSchema,
        notional: float,
    ) -> Dict[str, Any]:
        if not bot.get("is_live"):
            return {"ok": True, "checks": []}

        checks = []
        symbol = str(payload.symbol or bot.get("symbol") or "").upper()
        if notional > LIVE_MAX_MANUAL_ORDER_EUR:
            raise HTTPException(409, {
                "code": "LIVE_ORDER_NOTIONAL_LIMIT",
                "message": f"Live orderwaarde {notional:g} EUR overschrijdt de maximale live orderlimiet van {LIVE_MAX_MANUAL_ORDER_EUR:g} EUR.",
                "behavioral_event": self._manual_order_guardrail_event(bot, payload, notional, "live orderwaarde boven maximale orderlimiet"),
            })
        checks.append({"code": "live_order_notional", "ok": True, "limit_eur": LIVE_MAX_MANUAL_ORDER_EUR, "notional_eur": notional})

        live_daily_spend = await self.repository.get_live_daily_spend(user_id, date.today())
        pending_orders = await self.repository.get_live_pending_order_exposure(user_id)
        pending_buys = [order for order in pending_orders if order.get("side") == "buy"]
        pending_notional = sum(float(order.get("notional_eur") or 0) for order in pending_buys)
        if not isfinite(pending_notional) or pending_notional < 0:
            raise HTTPException(503, "Openstaande live orders konden niet veilig worden berekend.")
        if payload.side == "buy" and LIVE_PORTFOLIO_DAILY_LIMIT_EUR > 0 and (live_daily_spend + pending_notional + notional) > (LIVE_PORTFOLIO_DAILY_LIMIT_EUR + 0.01):
            raise HTTPException(409, {
                "code": "LIVE_PORTFOLIO_DAILY_LIMIT",
                "message": f"Live daglimiet portfolio overschreden: {live_daily_spend + pending_notional + notional:g} EUR > {LIVE_PORTFOLIO_DAILY_LIMIT_EUR:g} EUR.",
                "today_spent_eur": live_daily_spend,
                "pending_eur": pending_notional,
                "notional_eur": notional,
                "limit_eur": LIVE_PORTFOLIO_DAILY_LIMIT_EUR,
                "behavioral_event": self._manual_order_guardrail_event(bot, payload, notional, "portfolio live daglimiet overschreden"),
            })
        checks.append({"code": "portfolio_daily_spend", "ok": True, "today_spent_eur": live_daily_spend,
                       "pending_eur": pending_notional, "limit_eur": LIVE_PORTFOLIO_DAILY_LIMIT_EUR})

        if payload.side == "buy":
            portfolio = await self._live_exchange_portfolio_context(user_id)
            total_equity = portfolio["total_equity"]
            current_position_value = portfolio["current_position_value"]
            asset_position_value = portfolio["asset_values"].get(symbol, 0.0)
            pending_asset_value = sum(float(order.get("notional_eur") or 0)
                                      for order in pending_buys if str(order.get("symbol") or "").upper() == symbol)
            if total_equity > 0:
                projected_portfolio_exposure_pct = round(((current_position_value + pending_notional + notional) / total_equity) * 100, 2)
                bot_limit = float(100 if bot.get("max_asset_exposure_pct") is None else bot["max_asset_exposure_pct"])
                asset_limit = min(bot_limit, LIVE_MAX_ASSET_EXPOSURE_PCT)
                projected_asset_exposure_pct = round(((asset_position_value + pending_asset_value + notional) / total_equity) * 100, 2)
                asset_exposure_block = None
                if projected_asset_exposure_pct > asset_limit:
                    asset_exposure_block = {
                        "code": "LIVE_ASSET_EXPOSURE_LIMIT",
                        "symbol": symbol,
                        "projected_exposure_pct": projected_asset_exposure_pct,
                        "limit_pct": asset_limit,
                    }
                if projected_portfolio_exposure_pct > LIVE_MAX_PORTFOLIO_EXPOSURE_PCT:
                    detail = {
                        "code": "LIVE_PORTFOLIO_EXPOSURE_LIMIT",
                        "message": f"Live order zou portfolio-exposure naar {projected_portfolio_exposure_pct}% brengen.",
                        "projected_exposure_pct": projected_portfolio_exposure_pct,
                        "limit_pct": LIVE_MAX_PORTFOLIO_EXPOSURE_PCT,
                        "asset_exposure_projection": {
                            "code": "LIVE_ASSET_EXPOSURE_LIMIT",
                            "symbol": symbol,
                            "projected_exposure_pct": projected_asset_exposure_pct,
                            "limit_pct": asset_limit,
                            "would_block": bool(asset_exposure_block),
                        },
                        "behavioral_event": self._manual_order_guardrail_event(bot, payload, notional, "portfolio exposure limiet overschreden"),
                    }
                    if asset_exposure_block:
                        detail["also_blocked_by"] = [asset_exposure_block]
                    raise HTTPException(409, detail)
                checks.append({"code": "portfolio_exposure", "ok": True, "projected_pct": projected_portfolio_exposure_pct, "limit_pct": LIVE_MAX_PORTFOLIO_EXPOSURE_PCT})

                if asset_exposure_block:
                    raise HTTPException(409, {
                        "code": "LIVE_ASSET_EXPOSURE_LIMIT",
                        "message": f"Live order zou {symbol} exposure naar {projected_asset_exposure_pct}% brengen.",
                        "symbol": symbol,
                        "projected_exposure_pct": projected_asset_exposure_pct,
                        "limit_pct": asset_limit,
                        "behavioral_event": self._manual_order_guardrail_event(bot, payload, notional, "asset exposure limiet overschreden"),
                    })
                checks.append({"code": "asset_exposure", "ok": True, "symbol": symbol, "projected_pct": projected_asset_exposure_pct, "limit_pct": asset_limit})

        setup_id = bot.get("setup_id")
        if setup_id:
            from backend.services.setup_market_match_service import SetupMarketMatchService
            matches = await SetupMarketMatchService(self.session).for_asset(user_id, symbol)
            setup_match = next(
                (item for item in matches["matches"] if int(item.get("setup_id") or 0) == int(setup_id)),
                None,
            )
            checks.append({
                "code": "setup_match_information", "ok": True, "setup_id": setup_id,
                "status": setup_match["status"] if setup_match else "not_found",
                "setup_match_score": setup_match["score"] if setup_match else None,
                "source_status": matches["source_status"],
                "execution_blocked": False,
            })

        return {"ok": True, "checks": checks}

    async def require_fresh_live_market_price(self, symbol: str) -> Dict[str, Any]:
        symbol = str(symbol or "").upper()
        snapshot = await self.repository.get_market_price_snapshot(symbol)
        if not snapshot or snapshot.get("price") is None:
            raise HTTPException(409, {
                "code": "LIVE_MARKET_PRICE_MISSING",
                "message": f"Geen recente marktprijs gevonden voor {symbol}; live order wordt geblokkeerd.",
                "symbol": symbol,
                "safe_next_step": "Ververs market data en doe de live preflight opnieuw.",
            })
        if str(snapshot.get("quote_currency") or "").upper() != "EUR":
            raise HTTPException(409, {
                "code": "LIVE_MARKET_PRICE_QUOTE_UNVERIFIED",
                "message": f"Geen gecontroleerde EUR-marktprijs voor {symbol}; live order wordt geblokkeerd.",
                "symbol": symbol,
                "safe_next_step": "Gebruik een geverifieerde EUR-koers en doe de live preflight opnieuw.",
            })
        price = float(snapshot["price"])
        if not isfinite(price) or price <= 0:
            raise HTTPException(409, {
                "code": "LIVE_MARKET_PRICE_INVALID",
                "message": f"Ongeldige EUR-marktprijs voor {symbol}; live order wordt geblokkeerd.",
                "symbol": symbol,
            })
        timestamp = self._parse_execution_timestamp(snapshot.get("timestamp"))
        if not timestamp:
            raise HTTPException(409, {
                "code": "LIVE_MARKET_PRICE_TIMESTAMP_UNKNOWN",
                "message": f"Marktprijs timestamp voor {symbol} ontbreekt; live order wordt geblokkeerd.",
                "symbol": symbol,
                "market_price": snapshot.get("price"),
                "safe_next_step": "Ververs market data en doe de live preflight opnieuw.",
            })
        age_seconds = max(0, int((datetime.now(timezone.utc) - timestamp).total_seconds()))
        if age_seconds > LIVE_MARKET_PRICE_STALE_AFTER_SECONDS:
            raise HTTPException(409, {
                "code": "LIVE_MARKET_PRICE_STALE",
                "message": f"Marktprijs voor {symbol} is {age_seconds} seconden oud; live order wordt geblokkeerd.",
                "symbol": symbol,
                "market_price": snapshot.get("price"),
                "market_timestamp": timestamp.isoformat(),
                "age_seconds": age_seconds,
                "stale_after_seconds": LIVE_MARKET_PRICE_STALE_AFTER_SECONDS,
                "safe_next_step": "Ververs market data en doe de live preflight opnieuw.",
            })
        return {
            "symbol": symbol,
            "market_price": price,
            "market_timestamp": timestamp.isoformat(),
            "age_seconds": age_seconds,
            "stale_after_seconds": LIVE_MARKET_PRICE_STALE_AFTER_SECONDS,
        }

    async def require_live_manual_order_preflight_context(
        self,
        user_id: int,
        bot: Dict[str, Any],
        payload: BotManualOrderSchema,
        notional: float,
    ) -> Dict[str, Any]:
        if not bot.get("is_live"):
            return {
                "is_live": False,
                "not_persisted": True,
            }
        if not payload.idempotency_key:
            raise HTTPException(409, {
                "code": "LIVE_ORDER_IDEMPOTENCY_REQUIRED",
                "message": "Live manual orders vereisen een idempotency_key zodat retries geen dubbele order kunnen plaatsen.",
            })
        if not payload.risk_acknowledged:
            raise HTTPException(409, {
                "code": "LIVE_ORDER_RISK_ACK_REQUIRED",
                "message": "Live manual orders vereisen bewuste risk acknowledgement.",
                "behavioral_event": self._manual_order_pressure_event(bot, payload, notional),
            })

        decision_freshness = await self.require_fresh_live_decision_context(user_id, payload.bot_id)
        preflight_token = payload.live_preflight_token or payload.live_preflight_action_id
        preflight = await self.require_recent_live_preflight(user_id, payload.bot_id, preflight_token)
        try:
            same_decision = int(preflight.get("decision_id")) == int(decision_freshness.get("decision_id"))
        except (TypeError, ValueError):
            same_decision = False
        if not same_decision:
            raise HTTPException(409, {
                "code": "LIVE_PREFLIGHT_DECISION_MISMATCH",
                "message": "Live preflight hoort niet bij de huidige bot-beslissing. Voer preflight opnieuw uit.",
                "safe_next_step": "Doe live preflight voor de nieuwste bot-beslissing.",
            })
        try:
            market_price = await self.require_fresh_live_market_price(payload.symbol)
        except HTTPException as market_error:
            try:
                key = await self._single_live_exchange_key(user_id)
                client = await ExchangeService.get_client(
                    key.exchange_name, key.api_key, key.api_secret, key.api_passphrase,
                )
                ticker = await ExchangeService.fetch_ticker(client, payload.symbol)
                reference = ExchangeService.verified_eur_ticker_price(ticker, payload.symbol)
                market_price = {
                    "symbol": payload.symbol, "market_price": reference,
                    "source": "verified_exchange_eur_ticker",
                }
            except Exception:
                raise market_error
        reference_price = float(market_price["market_price"])
        if not isfinite(reference_price) or reference_price <= 0 or abs(payload.price - reference_price) / reference_price > 0.03:
            raise HTTPException(409, {
                "code": "LIVE_ORDER_PRICE_DEVIATION",
                "message": "De limietprijs wijkt meer dan 3% af van de recente EUR-marktprijs.",
                "market_price": reference_price,
            })
        live_order_guardrails = await self.require_live_order_risk_context(user_id, bot, payload, notional)

        return {
            "is_live": True,
            "not_persisted": True,
            "idempotency_key": payload.idempotency_key,
            "risk_acknowledged": True,
            "decision_freshness": decision_freshness,
            "live_preflight": preflight,
            "live_market_price": market_price,
            "live_order_guardrails": live_order_guardrails,
        }

    @staticmethod
    def _paper_full_position_close(
        bot: Dict[str, Any], stats: Dict[str, Any], payload: BotManualOrderSchema,
    ) -> bool:
        if bot.get("is_live") or payload.side != "sell":
            return False
        current_qty = max(float(stats.get("net_qty", 0) or 0), 0.0)
        return (current_qty > 0 and 0 < payload.quantity <= current_qty
                and current_qty - payload.quantity <= 1e-8)

    def _validate_manual_order_budget_context(
        self,
        bot: Dict[str, Any],
        stats: Dict[str, Any],
        payload: BotManualOrderSchema,
        notional: float,
        paper_cash_eur: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        min_order = float(bot.get("budget_min_order_eur", 0) or 0)
        if (min_order > 0 and notional < (min_order - 0.01)
                and not self._paper_full_position_close(bot, stats, payload)):
            raise HTTPException(400, f"Minimale ordergrootte niet gehaald (Min {min_order} EUR)")

        if payload.side == "buy":
            invested = abs(float(stats.get("executed_cash", 0)))
            total_budget = float(bot.get("budget_total_eur", 0))
            if total_budget > 0 and (invested + notional) > (total_budget + 0.01):
                raise HTTPException(400, f"Totaal budget overschreden (Max {total_budget} EUR)")

            daily_limit = float(bot.get("budget_daily_limit_eur", 0))
            today_spent = float(stats.get("today_spent", 0))
            if daily_limit > 0 and (today_spent + notional) > (daily_limit + 0.01):
                raise HTTPException(400, f"Daglimiet overschreden (Max {daily_limit} EUR, vandaag al {today_spent} EUR besteed)")

            max_order = float(bot.get("budget_max_order_eur", 0))
            if max_order > 0 and notional > (max_order + 0.01):
                raise HTTPException(400, f"Maximale ordergrootte overschreden (Max {max_order} EUR)")

            guardrails = apply_guardrails(
                proposed_amount_eur=notional,
                portfolio_value_eur=max(total_budget, invested, notional),
                current_asset_value_eur=max(float(stats.get("net_qty", 0) or 0), 0.0) * payload.price,
                invested_eur=invested,
                today_allocated_eur=today_spent,
                cash_balance_eur=max(float(paper_cash_eur or 0), 0.0),
                kill_switch=bool(bot.get("is_active", True)),
                max_trade_risk_eur=bot.get("budget_max_order_eur"),
                daily_allocation_eur=bot.get("budget_daily_limit_eur"),
                max_asset_exposure_pct=bot.get("max_asset_exposure_pct"),
                total_budget_eur=bot.get("budget_total_eur"),
                min_order_eur=bot.get("budget_min_order_eur"),
            )
            if not guardrails.get("allowed", False):
                raise HTTPException(400, guardrails.get("reason") or "Order geblokkeerd door bot guardrails.")
            if float(guardrails.get("adjusted_amount_eur") or 0) + 0.001 < notional:
                detail = ("Onvoldoende exchange-kassaldo of risicolimiet voor dit bedrag."
                          if bot.get("is_live") else
                          "Onvoldoende virtueel Paper-kassaldo voor het gevraagde bedrag.")
                raise HTTPException(400, detail)
            return guardrails

        current_qty = max(float(stats.get("net_qty", 0) or 0), 0.0)
        if payload.quantity > (current_qty + 1e-12):
            raise HTTPException(
                400,
                f"Niet genoeg positie om te verkopen. Beschikbaar: {round(current_qty, 8)} {payload.symbol}."
            )
        return None

    async def _actual_cash_for_order(self, bot: Dict[str, Any], user_id: int, symbol: str) -> float:
        if not bot.get("is_live"):
            return float(await self.repository.get_paper_cash(user_id=user_id, bot_id=bot["id"], symbol=symbol) or 0)
        key = await self._single_live_exchange_key(user_id)
        currency = "EUR"
        try:
            client = await ExchangeService.get_client(
                key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
            )
            balance = await ExchangeService.fetch_balance(client)
            available = float((balance.get("free") or {}).get(currency) or 0)
            if not isfinite(available) or available < 0:
                raise ValueError("invalid available exchange cash")
            return available
        except Exception as exc:
            logger.warning("Live available cash unavailable for user %s", user_id)
            raise HTTPException(503, "Beschikbaar exchange-kassaldo kan niet worden gecontroleerd.") from exc

    async def _require_live_sell_balance(self, user_id: int, symbol: str, quantity: float) -> None:
        key = await self._single_live_exchange_key(user_id)
        try:
            client = await ExchangeService.get_client(
                key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
            )
            balance = await ExchangeService.fetch_balance(client)
            free = balance.get("free") if isinstance(balance, dict) else None
            if not isinstance(free, dict):
                raise ValueError("missing free balances")
            available = float(free.get(symbol.upper()) or 0)
            if not isfinite(available) or available < 0:
                raise ValueError("invalid free asset balance")
        except Exception as exc:
            logger.warning("Live sell balance unavailable for user %s", user_id)
            raise HTTPException(503, {
                "code": "LIVE_SELL_BALANCE_UNAVAILABLE",
                "message": "Beschikbaar assetsaldo op de exchange kan niet worden gecontroleerd.",
            }) from exc
        if quantity > available + 1e-12:
            raise HTTPException(409, {
                "code": "LIVE_SELL_BALANCE_INSUFFICIENT",
                "message": f"Onvoldoende vrij beschikbaar {symbol.upper()}-saldo op de exchange.",
                "available_quantity": available,
            })

    def _as_float(self, value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def _record_behavioral_risk_event(self, user_id: int, action_type: str, event: Dict[str, Any]) -> None:
        try:
            now = _utc_db_timestamp()
            payload = {
                "action": {"type": action_type},
                "result": {
                    "ok": True,
                    "behavioral_event": event,
                },
                "updated_at": now.isoformat(),
            }
            await self.session.execute(text("""
                INSERT INTO ai_pending_actions (id, user_id, type, payload, status, expires_at)
                VALUES (:id, :user_id, :type, CAST(:payload AS JSONB), 'executed', :expires_at)
            """), {
                "id": f"finn-risk-{uuid.uuid4().hex[:16]}",
                "user_id": user_id,
                "type": action_type,
                "payload": json.dumps(payload),
                "expires_at": now + timedelta(days=30),
            })
            await self.session.commit()
        except Exception as exc:
            logger.warning("Kon behavioral risk event niet loggen: %s", exc)

    def _manual_order_audit_payload(
        self,
        event_type: str,
        *,
        bot: Optional[Dict[str, Any]],
        payload: BotManualOrderSchema,
        notional: float,
        result: Optional[Dict[str, Any]] = None,
        block_detail: Optional[Dict[str, Any]] = None,
        source: str,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = result or {}
        block_detail = block_detail or {}
        code = block_detail.get("code")
        message = (
            block_detail.get("message")
            or result.get("message")
            or ("Live order geblokkeerd." if code else "Live order safety check vastgelegd.")
        )
        execution_audit = {
            "type": event_type,
            "source": source,
            "trace_id": trace_id,
            "bot_id": payload.bot_id,
            "strategy_id": (bot or {}).get("strategy_id"),
            "setup_id": (bot or {}).get("setup_id"),
            "asset": str(payload.symbol or (bot or {}).get("symbol") or "").upper(),
            "side": payload.side,
            "quantity": payload.quantity,
            "price": payload.price,
            "notional_eur": notional,
            "is_live": bool((bot or {}).get("is_live")),
            "idempotency_key": payload.idempotency_key,
            "risk_acknowledged": bool(payload.risk_acknowledged),
            "setup_block_acknowledged": bool(payload.setup_block_acknowledged),
            "missing_indicator_acknowledged": bool(payload.missing_indicator_acknowledged),
            "missing_indicators": result.get("missing_indicators"),
            "live_preflight_token": payload.live_preflight_token or payload.live_preflight_action_id,
            "code": code,
            "message": message,
            "not_persisted": result.get("not_persisted"),
            "exchange_order_created": result.get("exchange_order_created"),
            "order_id": result.get("order_id"),
            "live_market_price": result.get("live_market_price") or block_detail.get("live_market_price"),
            "decision_freshness": result.get("decision_freshness") or block_detail.get("freshness"),
            "live_order_guardrails": result.get("live_order_guardrails"),
            "bot_guardrails": result.get("bot_guardrails"),
            "blocked_detail": block_detail if block_detail else None,
        }
        return {
            "action": {
                "type": event_type,
                "payload": {
                    "bot_id": payload.bot_id,
                    "symbol": execution_audit["asset"],
                    "side": payload.side,
                    "notional_eur": notional,
                    "source": source,
                },
            },
            "result": {
                "ok": not bool(code),
                "status": "blocked" if code else "executed",
                "message": message,
                "verified": {
                    "execution_audit": True,
                    "not_persisted": bool(result.get("not_persisted")) if result else None,
                    "no_exchange_order": result.get("exchange_order_created") is False if result else None,
                },
                "execution_audit": execution_audit,
                "trace_id": trace_id,
                "behavioral_event": block_detail.get("behavioral_event") if isinstance(block_detail.get("behavioral_event"), dict) else None,
            },
        }

    async def _record_execution_audit_event(
        self,
        user_id: int,
        event_type: str,
        audit_payload: Dict[str, Any],
        *,
        trace_id: Optional[str] = None,
    ) -> None:
        try:
            now = _utc_db_timestamp()
            payload = {
                **audit_payload,
                "trace_id": trace_id,
                "updated_at": now.isoformat(),
            }
            await self.session.execute(text("""
                INSERT INTO ai_pending_actions (id, user_id, type, payload, status, expires_at, trace_id)
                VALUES (:id, :user_id, :type, CAST(:payload AS JSONB), 'executed', :expires_at, :trace_id)
            """), {
                "id": f"finn-exec-{uuid.uuid4().hex[:16]}",
                "user_id": user_id,
                "type": event_type,
                "payload": json.dumps(payload),
                "expires_at": now + timedelta(days=30),
                "trace_id": trace_id,
            })
            await self.session.commit()
        except Exception as exc:
            logger.warning("Kon execution audit event niet loggen: %s", exc)

    async def record_live_order_block_from_exception(
        self,
        payload: BotManualOrderSchema,
        user_id: int,
        exc: HTTPException,
        *,
        source: str,
        trace_id: Optional[str] = None,
    ) -> None:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        code = str(detail.get("code") or "")
        if not code.startswith("LIVE_"):
            return
        try:
            bot = await self.repository.get_bot_config(user_id, payload.bot_id)
            notional = round(float(payload.quantity or 0) * float(payload.price or 0), 2)
            audit_payload = self._manual_order_audit_payload(
                "live_manual_order_blocked",
                bot=bot,
                payload=payload,
                notional=notional,
                block_detail=detail,
                source=source,
                trace_id=trace_id,
            )
            await self._record_execution_audit_event(user_id, "live_manual_order_blocked", audit_payload, trace_id=trace_id)
            if payload.setup_block_acknowledged:
                await self._record_execution_audit_event(
                    user_id,
                    "live_setup_block_acknowledged",
                    self._manual_order_audit_payload(
                        "live_setup_block_acknowledged",
                        bot=bot,
                        payload=payload,
                        notional=notional,
                        block_detail=detail,
                        source=source,
                        trace_id=trace_id,
                    ),
                    trace_id=trace_id,
                )
        except Exception as audit_exc:
            logger.warning("Kon live order block audit niet loggen: %s", audit_exc)

    # ==========================
    # BOT DECISIONS (TODAY/HISTORY)
    # ==========================
    async def get_bot_today(self, user_id: int, symbol: str = "BTC", *, lean: bool = False) -> dict:
        today = date.today()
        unresolved_orders = [] if lean else [{
            "id": row["id"], "bot_id": row["bot_id"], "status": row["status"],
            "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        } for row in await self.repository.get_unresolved_live_orders(user_id)]
        # The bot summary must use the same source-verified Score 2.0 view as
        # Analyse and FINN. A score stored for today can still have stale raw
        # indicator evidence and must not be displayed as current.
        from backend.services.setup_market_match_service import SetupMarketMatchService

        assessment = await SetupMarketMatchService(self.session).for_asset(
            user_id, symbol, setups=[]
        )
        reported = assessment["reported_scores"]
        daily_scores = {
            "macro": reported["macro_score"],
            "technical": reported["technical_score"],
            "market": reported["market_score"],
            # A setup match belongs to a specific setup/bot decision, not to
            # the asset-wide score header.
            "setup": None,
        }
        
        bot_rows = await self.repository.get_active_bots_with_setups(user_id)
        if not bot_rows:
            return {"date": str(today), "scores": daily_scores, "decisions": [], "orders": unresolved_orders, "executions": []}
            
        bots_by_id = {
            int(r["id"]): {
                "bot_id": int(r["id"]), "bot_name": r["name"], "symbol": r["symbol"], 
                "timeframe": r["timeframe"], "setup_type": r["setup_type"], "setup_name": r["setup_name"],
                "setup_id": r.get("setup_id"), "strategy_id": r.get("strategy_id"),
                "is_live": bool(r.get("is_live")),
                "setup_last_validated": r.get("setup_last_validated"),
                "bot_updated_at": r.get("bot_updated_at"),
            } for r in bot_rows
        }
        
        decision_rows = await self.repository.get_bot_decisions_by_date(user_id, today)
        decisions_by_bot = {}
        
        for r in decision_rows:
            bot_id = int(r["bot_id"])
            if bot_id in decisions_by_bot: continue
            bot = bots_by_id.get(bot_id)
            if not bot: continue
            scores_payload = self._safe_json(r["scores_json"], {})

            # A saved setup edit changes the meaning of the decision. Keep the
            # stored decision in history, but never present its old match or
            # guardrail result as today's assessment of the edited setup.
            setup_revision = bot.get("setup_last_validated")
            decision_time = r.get("decision_ts") or r.get("created_at")
            decision_stale = (
                bot.get("setup_id") is not None
                and r.get("setup_id") != bot.get("setup_id")
            ) or (
                bot.get("strategy_id") is not None
                and r.get("strategy_id") != bot.get("strategy_id")
            )
            if "setup_revision" in scores_payload:
                current_revision = setup_revision.isoformat() if setup_revision else None
                decision_stale = decision_stale or scores_payload["setup_revision"] != current_revision
            elif setup_revision and decision_time and bot.get("setup_id") == r.get("setup_id"):
                revision_utc = setup_revision.replace(tzinfo=timezone.utc) if setup_revision.tzinfo is None else setup_revision.astimezone(timezone.utc)
                decision_utc = decision_time.replace(tzinfo=timezone.utc) if decision_time.tzinfo is None else decision_time.astimezone(timezone.utc)
                decision_stale = decision_stale or revision_utc > decision_utc
            bot_updated_at = bot.get("bot_updated_at")
            if bot_updated_at and decision_time and r.get("status") != "executed":
                updated_utc = bot_updated_at.replace(tzinfo=timezone.utc) if bot_updated_at.tzinfo is None else bot_updated_at.astimezone(timezone.utc)
                decision_utc = decision_time.replace(tzinfo=timezone.utc) if decision_time.tzinfo is None else decision_time.astimezone(timezone.utc)
                decision_stale = decision_stale or updated_utc > decision_utc
            if decision_stale:
                decisions_by_bot[bot_id] = {
                    "bot_id": bot_id, "bot_name": bot["bot_name"], "symbol": r["symbol"],
                    "setup_name": bot.get("setup_name"), "setup_id": r["setup_id"],
                    "strategy_id": r["strategy_id"], "decision_stale": True,
                    "setup_last_validated": setup_revision.isoformat() if setup_revision else None,
                    "previous_decision_at": decision_time.isoformat() if decision_time else None,
                    "action": None, "setup_match": None, "guardrails_result": None,
                    "safety_check": {
                        "state": "stale", "allowed_amount_eur": 0,
                        "checked_at": None, "reason_code": "setup_changed",
                        "reason": "De gekoppelde bot of setup is gewijzigd na deze beslissing.",
                        "next_step": "Laat de bot opnieuw controleren voordat je handelt.",
                    },
                }
                continue

            if scores_payload and scores_payload.get("score_semantics") != "verified_score_2":
                # Old decisions can contain fabricated 10/50 placeholders.
                # Preserve the decision record, never present those values as
                # current Score 2.0 evidence.
                scores_payload = {**scores_payload, **{
                    key: None for key in ("macro", "technical", "market", "setup", "combined", "setup_match")
                }, "score_semantics": "legacy_unverified"}
            reasons_payload = self._display_reasons(self._safe_json(r["reason_json"], []))
            
            trade_plan = {"entry_plan": [], "stop_loss": {}, "targets": [], "risk": {}}
            if not lean:
                tp_row = await self.repository.get_bot_trade_plan(user_id, r["id"])
                if tp_row:
                    trade_plan = {
                        "entry_plan": self._safe_json(tp_row["entry_plan"], []),
                        "stop_loss": self._safe_json(tp_row["stop_loss"], {}),
                        "targets": self._safe_json(tp_row["targets"], []),
                        "risk": self._safe_json(tp_row["risk_json"], {})
                    }
                elif scores_payload.get("trade_plan"):
                    trade_plan = scores_payload.get("trade_plan")
            elif scores_payload.get("trade_plan"):
                trade_plan = scores_payload.get("trade_plan")

            decisions_by_bot[bot_id] = {
                "id": r["id"],
                "bot_id": bot_id,
                "bot_name": bot["bot_name"],
                "symbol": r["symbol"],
                "setup_name": bot.get("setup_name"),
                "action": r["action"],
                "confidence": r["confidence"],
                "decision_basis": scores_payload.get("decision_basis"),
                "market_quote_source_ref": self._market_quote_source_ref(scores_payload),
                "scores_json": scores_payload or daily_scores,
                "requested_amount_eur": scores_payload.get("requested_amount_eur"),
                "amount_eur": scores_payload.get("amount_eur"),
                "guardrails_result": scores_payload.get("guardrails_result"),
                "guardrail_reason": scores_payload.get("guardrail_reason"),
                "guardrails_checked_at": scores_payload.get("guardrails_checked_at"),
                "execution_failure": scores_payload.get("execution_failure"),
                "strategy_reason": scores_payload.get("strategy_reason"),
                "metrics": {
                    "position_size": scores_payload.get("position_size"),
                    "exposure_multiplier": scores_payload.get("exposure_multiplier"),
                },
                "reasons": reasons_payload,
                "setup_id": r["setup_id"],
                "strategy_id": r["strategy_id"],
                "status": r["status"],
                "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
                "setup_match": scores_payload.get("setup_match"),
                "trade_plan": trade_plan,
                "watch_levels": scores_payload.get("watch_levels"),
            }
            decisions_by_bot[bot_id]["safety_check"] = self._safety_contract(decisions_by_bot[bot_id], bool(bot.get("is_live")))
            
        return {
            "date": str(today),
            "scores": daily_scores,
            "decisions": list(decisions_by_bot.values()),
            "orders": unresolved_orders, "executions": []
        }

    async def get_bot_history(self, user_id: int, days: int) -> List[dict]:
        end_date = date.today()
        start_date = end_date - timedelta(days=max(1, min(days, 365)) - 1)
        
        rows = await self.repository.get_bot_history(user_id, start_date, end_date)
        out = []
        for r in rows:
            scores = self._safe_json(r["scores_json"], {})
            reasons = self._display_reasons(self._safe_json(r["reason_json"], []))
            
            setup_match = (
                scores.get("setup_match")
                if scores.get("score_semantics") == "verified_score_2" else None
            ) or {
                "status": "no_snapshot", "summary": "Geen strategie context",
                "detail": "Er is geen actief strategy snapshot beschikbaar.",
                "score": None, "confidence": "low",
            }
            out.append({
                "decision_id": r["id"],
                "bot_id": r["bot_id"],
                "bot_name": r["bot_name"],
                "symbol": r["symbol"],
                "date": str(r["decision_date"]),
                "decision_ts": _utc_iso(r.get("decision_ts")),
                "decision_kind": r.get("decision_kind") or "assessment",
                "action": r["action"],
                "confidence": r["confidence"],
                "decision_basis": scores.get("decision_basis"),
                "market_quote_source_ref": self._market_quote_source_ref(scores),
                "exit_evidence": _paper_exit_evidence(r.get("decision_kind"), scores),
                "amount_eur": r["amount_eur"],
                "setup_match": setup_match,
                "reasons": reasons,
                "guardrails_result": scores.get("guardrails_result"),
                "guardrails_checked_at": scores.get("guardrails_checked_at"),
                "requested_amount_eur": scores.get("requested_amount_eur"),
                "execution_failure": scores.get("execution_failure"),
                "status": r["status"],
                "safety_check": self._safety_contract({
                    "id": r["id"], "bot_id": r["bot_id"],
                    "status": r["status"],
                    "created_at": _utc_iso(r.get("decision_ts")),
                    "guardrails_result": scores.get("guardrails_result"),
                    "guardrails_checked_at": scores.get("guardrails_checked_at"),
                    "requested_amount_eur": scores.get("requested_amount_eur"),
                    "execution_failure": scores.get("execution_failure"),
                }, bool(r.get("is_live")), historical=True),
            })
        return out

    # ==========================
    # MANUL ORDER & SKIP
    # ==========================
    async def preview_manual_order(self, payload: BotManualOrderSchema, user_id: int):
        """
        Provides a real-time preview of a manual order with fees and guardrails.
        This endpoint never executes or persists an order.
        """
        bot = await self.repository.get_bot_config(user_id, payload.bot_id)
        if not bot:
            raise HTTPException(404, "Bot niet gevonden.")
        if not bot.get("is_active", True):
            raise HTTPException(409, "Deze bot is gepauzeerd. Hervat de bot voordat je een order voorbereidt.")
        self._require_manual_order_bot_symbol(bot, payload)

        self._validate_manual_order_payload(payload)

        paper_match = await self._paper_manual_buy_match(user_id, bot, payload)
        if not paper_match["allowed"]:
            return {
                "ok": False, "blocked": True, "code": ("PAPER_INDICATOR_ACK_REQUIRED"
                    if paper_match["status"] == "indicator_confirmation_required" else
                    "PAPER_DCA_NOT_DUE" if paper_match["status"] == "dca_not_due" else
                    "PAPER_DCA_PERIOD_ALREADY_USED" if paper_match["status"] == "dca_period_already_used" else
                    "PAPER_SETUP_MATCH_REQUIRED"),
                "message": paper_match["message"],
                "safe_next_step": paper_match["safe_next_step"],
                "setup_match_status": paper_match["status"],
                "missing_indicators": paper_match.get("missing_indicators") or {},
                "existing_order_id": paper_match.get("existing_order_id"),
                "existing_order_status": paper_match.get("existing_order_status"),
                "existing_decision_id": paper_match.get("existing_decision_id"),
                "bot_id": payload.bot_id, "symbol": payload.symbol,
                "side": payload.side, "is_live": False,
                "not_persisted": True, "exchange_order_created": False,
            }

        live_indicator_gate = await self._live_missing_indicator_buy_ack(user_id, bot, payload)
        if not live_indicator_gate["allowed"]:
            return {
                "ok": False, "blocked": True, "code": "LIVE_INDICATOR_ACK_REQUIRED",
                "message": live_indicator_gate["message"],
                "safe_next_step": live_indicator_gate["safe_next_step"],
                "missing_indicators": live_indicator_gate["missing_indicators"],
                "bot_id": payload.bot_id, "symbol": payload.symbol,
                "side": payload.side, "is_live": True,
                "not_persisted": True, "exchange_order_created": False,
            }

        # Immediate Paper fills use only the server's dated market price.
        price = payload.price
        if not bot.get("is_live"):
            if not payload.idempotency_key:
                raise HTTPException(400, "Een unieke orderreferentie is vereist voor Paper.")
            paper_quote = await self._verified_paper_trade_quote(bot, payload.symbol)
            quote = paper_quote["quote_currency"]
            price = paper_quote["market_price_eur"]
        amount_eur = payload.value_eur or (payload.quantity * price)
        fee_rate = 0.0025 # Default Bitvavo taker fee
        fee_eur = amount_eur * fee_rate
        stats = await self.repository.get_bot_ledger_stats(user_id, payload.bot_id, date.today())

        if bot.get("is_live"):
            keys = await self.exchange_repo.get_active_keys(user_id)
            if keys:
                key = keys[0]
                try:
                    client = await ExchangeService.get_client(
                        key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
                    )
                    ticker = await ExchangeService.fetch_ticker(client, payload.symbol)
                    if ticker and 'last' in ticker:
                        price = float(ticker['last'])
                    
                    # Re-instantiate for fees
                    client = await ExchangeService.get_client(
                        key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
                    )
                    fees = await ExchangeService.fetch_trading_fees(client, payload.symbol)
                    if fees and 'taker' in fees:
                        fee_rate = float(fees['taker'])
                except Exception as e:
                    logger.warning(f"⚠️ Could not fetch live preview data: {e}")

        # Recalculate based on best available data
        fee_eur = amount_eur * fee_rate
        quantity = (amount_eur - fee_eur) / price if payload.side == "buy" else (amount_eur / price)
        
        # If selling, fee is usually deducted from the received EUR
        if payload.side == "sell":
             quantity = payload.quantity
             gross_eur = quantity * price
             fee_eur = gross_eur * fee_rate
             net_eur = gross_eur - fee_eur
        else:
             # Buying: We spend amount_eur total (Gross)
             gross_eur = amount_eur
             net_eur = amount_eur - fee_eur

        invested = abs(float(stats.get("executed_cash", 0) or 0))
        today_allocated = float(stats.get("today_spent", 0) or 0) + float(stats.get("today_reserved", 0) or 0)
        current_asset_value = max(float(stats.get("net_qty", 0) or 0), 0.0) * price
        total_budget = float(bot.get("budget_total_eur", 0) or 0)
        if not bot.get("is_live") and str(payload.symbol).upper() != str(bot.get("symbol") or "").upper():
            raise HTTPException(400, "Paper-orderasset wijkt af van de gekoppelde botasset.")
        cash_balance = (
            max(total_budget - invested, 0.0) if total_budget > 0 else max(amount_eur, 0.0)
        ) if bot.get("is_live") else await self.repository.get_paper_cash(
            user_id=user_id, bot_id=payload.bot_id, symbol=str(payload.symbol).upper(),
        )
        portfolio_value = max(total_budget, current_asset_value, invested, amount_eur)
        guardrails = apply_guardrails(
            proposed_amount_eur=gross_eur if payload.side == "buy" else 0.0,
            portfolio_value_eur=portfolio_value,
            current_asset_value_eur=current_asset_value,
            invested_eur=invested,
            today_allocated_eur=today_allocated,
            cash_balance_eur=cash_balance,
            kill_switch=bool(bot.get("is_active", True)),
            max_trade_risk_eur=bot.get("budget_max_order_eur"),
            daily_allocation_eur=bot.get("budget_daily_limit_eur"),
            max_asset_exposure_pct=bot.get("max_asset_exposure_pct"),
            total_budget_eur=bot.get("budget_total_eur"),
            min_order_eur=bot.get("budget_min_order_eur"),
        )
        if payload.side == "buy" and not bot.get("is_live") and float(guardrails.get("adjusted_amount_eur") or 0) + 0.001 < gross_eur:
            if guardrails.get("allowed"):
                # A partial allocation must not silently turn an explicitly
                # requested Paper order into a smaller fill.
                guardrails.update(allowed=False, blocked_by="paper_order_exceeds_limits",
                                  reason="De volledige Paper-order past niet binnen de ingestelde limieten. "
                                         + str(guardrails.get("reason") or ""))
            # Keep a specific refusal such as below_min_order or
            # insufficient_funds. Replacing it with a generic limit message
            # obscures the actual stored constraint from the user.

        if payload.side == "sell":
            current_qty = max(float(stats.get("net_qty", 0) or 0), 0.0)
            sell_allowed = payload.quantity > 0 and payload.quantity <= current_qty
            minimum = float(bot.get("budget_min_order_eur", 0) or 0)
            below_minimum = (sell_allowed and minimum > 0 and gross_eur < minimum - 0.01
                             and not self._paper_full_position_close(bot, stats, payload))
            if below_minimum:
                sell_allowed = False
            sell_reason = (f"Een gedeeltelijke verkoop onder de minimumorder van €{minimum:.2f} is niet toegestaan."
                           if below_minimum else "Niet genoeg positie om dit aantal te verkopen")
            guardrails = {
                "allowed": sell_allowed,
                "adjusted_amount_eur": round(gross_eur if sell_allowed else 0.0, 2),
                "original_amount_eur": round(gross_eur, 2),
                "warnings": [] if sell_allowed else ["below_min_order" if below_minimum else "insufficient_position"],
                "blocked_by": None if sell_allowed else ("below_min_order" if below_minimum else "insufficient_position"),
                "reason": None if sell_allowed else sell_reason,
                "debug_code": None if sell_allowed else ("below_min_order" if below_minimum else "insufficient_position"),
                "guardrails": {
                    "current_qty": round(current_qty, 8),
                    "requested_qty": round(payload.quantity, 8),
                },
            }

        draft = {
            "type": "manual_order_preview",
            "bot_id": payload.bot_id,
            "bot_name": bot.get("name"),
            "symbol": payload.symbol,
            "side": payload.side,
            "paper_or_live": "live" if bot.get("is_live", False) else "paper",
            "requires_explicit_confirmation": True,
            "not_persisted": True,
        }

        block_reason = guardrails.get("reason")
        if guardrails.get("blocked_by") == "below_min_order":
            block_reason = next(
                (item.get("message") for item in guardrails.get("explanations", [])
                 if item.get("code") == "below_min_order_size"), block_reason,
            )

        return {
            "ok": bool(guardrails.get("allowed")),
            "blocked": not bool(guardrails.get("allowed")),
            "message": block_reason if not guardrails.get("allowed") else None,
            "symbol": payload.symbol,
            "side": payload.side,
            "price": price,
            "price_currency": "EUR" if not bot.get("is_live") else payload.price_currency,
            "price_source_quote_currency": quote if not bot.get("is_live") else None,
            "price_is_fx_converted": bool(not bot.get("is_live") and quote != "EUR"),
            "price_source_observed_at": paper_quote["market_price_at"] if not bot.get("is_live") else None,
            "fx_source_observed_at": paper_quote["market_fx_as_of"] if not bot.get("is_live") else None,
            "gross_eur": round(gross_eur, 2),
            "fee_eur": round(fee_eur, 2),
            "fee_rate": fee_rate,
            "net_eur": round(net_eur, 2),
            "quantity": round(quantity, 8),
            "is_live": bot.get("is_live", False),
            "guardrails": guardrails,
            "draft": draft,
            "paper_preview_token": (
                self._paper_preview_token(
                    user_id=user_id, payload=payload, quantity=quantity,
                    price=price, gross_eur=gross_eur,
                    source_quote_currency=quote,
                    missing_indicators=paper_match.get("missing_indicators"),
                ) if not bot.get("is_live") and guardrails.get("allowed") else None
            ),
        }

    async def create_manual_order(self, payload: BotManualOrderSchema, user_id: int, trace_id: Optional[str] = None) -> dict:
        self._validate_manual_order_payload(payload)

        await self.repository.lock_live_account(user_id)
        await self.repository.lock_bot_config(user_id, payload.bot_id)
        # Read the current configuration under the same lock as deletion.
        bot = await self.repository.get_bot_config(user_id, payload.bot_id)
        if not bot:
            raise HTTPException(404, "Bot niet gevonden")
        if not bot.get("is_active", True):
            raise HTTPException(409, "Deze bot is gepauzeerd. Hervat de bot voordat je een order plaatst.")
        self._require_manual_order_bot_symbol(bot, payload)

        # A replay of a confirmed Paper order is an idempotent read. Check it
        # before the period guard, which correctly blocks a *new* weekly buy.
        if not bot.get("is_live") and payload.idempotency_key:
            existing = await self.repository.get_manual_order_by_idempotency_key(
                user_id, payload.idempotency_key,
            )
            if existing:
                if (int(existing["bot_id"]) != payload.bot_id
                        or existing["symbol"] != payload.symbol or existing["side"] != payload.side
                        or abs(float(existing["quantity"]) - payload.quantity) > 1e-8
                        or abs(float(existing["limit_price"]) - payload.price) > 1e-8
                        or existing["execution_environment"] != "paper"):
                    raise HTTPException(409, "Idempotency key hoort bij een andere order.")
                if payload.advice_decision_id:
                    from backend.services.finn_advice_learning_service import FinnAdviceLearningService
                    await FinnAdviceLearningService(self.session).verify_replay_link(
                        user_id=user_id, decision_id=payload.advice_decision_id,
                        order_id=int(existing["id"]),
                    )
                return {
                    "ok": True, "duplicate": True, "order_id": existing["id"],
                    "symbol": existing["symbol"], "side": existing["side"],
                    "quantity": float(existing["quantity"]),
                    "price": float(existing["limit_price"]),
                    "notional_eur": float(existing["quote_amount_eur"] or 0),
                    "mode": "manual", "status": existing["status"],
                    "trace_id": trace_id,
                }

        if payload.advice_decision_id:
            if bot.get("is_live") or bot.get("market_id") is None:
                raise HTTPException(409, "Een advieskeuze kan alleen bij een exact Paper-handelspaar worden gebruikt")
            from backend.services.finn_advice_learning_service import FinnAdviceLearningService
            await FinnAdviceLearningService(self.session).require_order_link(
                user_id=user_id, decision_id=payload.advice_decision_id,
                market_id=int(bot["market_id"]), order_side=payload.side,
            )

        paper_match = await self._paper_manual_buy_match(user_id, bot, payload)
        if not paper_match["allowed"]:
            raise HTTPException(409, {
                "code": ("PAPER_DCA_NOT_DUE" if paper_match["status"] == "dca_not_due" else
                         "PAPER_DCA_PERIOD_ALREADY_USED" if paper_match["status"] == "dca_period_already_used" else
                         "PAPER_SETUP_MATCH_REQUIRED"),
                "message": paper_match["message"],
                "safe_next_step": paper_match["safe_next_step"],
                "setup_match_status": paper_match["status"],
            })

        if bot.get("is_live") and payload.side == "buy" and bot.get("setup_id") is not None:
            await self.repository.lock_manual_paper_setup(
                user_id, int(bot["setup_id"]), payload.symbol, bot.get("market_id"))
        live_indicator_gate = await self._live_missing_indicator_buy_ack(user_id, bot, payload)
        if not live_indicator_gate["allowed"]:
            raise HTTPException(409, {
                "code": "LIVE_INDICATOR_ACK_REQUIRED",
                "message": live_indicator_gate["message"],
                "safe_next_step": live_indicator_gate["safe_next_step"],
                "missing_indicators": live_indicator_gate["missing_indicators"],
            })

        if bot.get("is_live"):
            notional = round(payload.quantity * payload.price, 2)
        else:
            # Reject a missing or altered signed preview before reading market
            # data. A valid preview still requires a fresh quote after locks.
            notional = self._verify_paper_preview(
                payload, user_id, missing_indicators=paper_match.get("missing_indicators"))
        if notional <= 0:
            raise HTTPException(400, "Orderwaarde moet groter zijn dan 0.")

        live_context = await self.require_live_manual_order_preflight_context(user_id, bot, payload, notional)

        if bot.get("is_live"):
            if not payload.idempotency_key:
                raise HTTPException(400, "Live orders vereisen een idempotency key.")
            existing = await self.repository.get_manual_order_by_idempotency_key(
                user_id, payload.idempotency_key
            )
            if existing:
                if (int(existing["bot_id"]) != payload.bot_id
                        or existing["symbol"] != payload.symbol or existing["side"] != payload.side
                        or abs(float(existing["quantity"]) - payload.quantity) > 1e-8
                        or abs(float(existing["limit_price"]) - payload.price) > 1e-8):
                    raise HTTPException(409, "Idempotency key hoort bij een andere order.")
                return {
                    "ok": True, "duplicate": True, "order_id": existing["id"],
                    "symbol": existing["symbol"], "side": existing["side"],
                    "quantity": float(existing["quantity"]),
                    "price": float(existing["limit_price"]),
                    "notional_eur": float(existing["quote_amount_eur"] or 0),
                    "mode": "manual", "status": existing["status"],
                    "trace_id": trace_id,
                }
            if await self.repository.get_unresolved_live_orders(user_id):
                raise HTTPException(409, "Er staat nog een live-order open of de exchange-status is onzeker. Controleer deze eerst.")

        paper_cash = None
        if not bot.get("is_live"):
            if str(payload.symbol).upper() != str(bot.get("symbol") or "").upper():
                raise HTTPException(400, "Paper-orderasset wijkt af van de gekoppelde botasset.")
            paper_cash = await self.repository.get_paper_cash(
                user_id=user_id, bot_id=payload.bot_id,
                symbol=str(payload.symbol).upper(), lock=True,
            )
            # get_paper_cash locks the bot row. Read the configuration again after
            # waiting for that lock so concurrent budget or mode edits cannot be
            # checked against the pre-lock snapshot.
            bot = await self.repository.get_bot_config(user_id, payload.bot_id)
            if not bot:
                raise HTTPException(404, "Bot niet gevonden")
            if not bot.get("is_active", True):
                raise HTTPException(409, "Deze bot is gepauzeerd. Hervat de bot voordat je een order plaatst.")
            if bot.get("is_live"):
                raise HTTPException(409, "Botmodus is gewijzigd. Controleer het voorstel opnieuw.")
            self._require_manual_order_bot_symbol(bot, payload)
            if str(payload.symbol).upper() != str(bot.get("symbol") or "").upper():
                raise HTTPException(409, "Botasset is gewijzigd. Controleer het voorstel opnieuw.")
            if payload.side == "buy" and bot.get("setup_id") is not None:
                await self.repository.lock_manual_paper_setup(
                    user_id, int(bot["setup_id"]), payload.symbol, bot.get("market_id"))
            paper_match = await self._paper_manual_buy_match(user_id, bot, payload)
            if not paper_match["allowed"]:
                raise HTTPException(409, {
                    "code": ("PAPER_DCA_NOT_DUE" if paper_match["status"] == "dca_not_due" else
                             "PAPER_DCA_PERIOD_ALREADY_USED" if paper_match["status"] == "dca_period_already_used" else
                             "PAPER_SETUP_MATCH_REQUIRED"),
                    "message": paper_match["message"],
                    "safe_next_step": paper_match["safe_next_step"],
                    "setup_match_status": paper_match["status"],
                })
            current_quote = await self._verified_paper_trade_quote(bot, payload.symbol)
            self._verify_paper_preview(
                payload, user_id, current_quote["quote_currency"],
                missing_indicators=paper_match.get("missing_indicators"))
            if abs(current_quote["market_price_eur"] - payload.price) > payload.price * 0.005:
                raise HTTPException(409, "De Paper-koers is gewijzigd. Vernieuw de preview voor bevestiging.")

        # 2. Fetch current stats
        stats = await self.repository.get_bot_ledger_stats(user_id, payload.bot_id, date.today())
        
        # 3. Guardrail check for BUY and SELL orders
        cash_balance = await self._actual_cash_for_order(bot, user_id, payload.symbol) if bot.get("is_live") and payload.side == "buy" else paper_cash
        self._validate_manual_order_budget_context(bot, stats, payload, notional, cash_balance)
        if bot.get("is_live") and payload.side == "sell":
            await self._require_live_sell_balance(user_id, payload.symbol, payload.quantity)

        live_keys = None
        if bot.get("is_live"):
            live_keys = await self.exchange_repo.get_active_keys(user_id)
            if len(live_keys) != 1:
                raise HTTPException(409, "Kies precies één actieve exchange-koppeling voordat je live handelt.")

        order_id, is_new_order = await self.repository.create_manual_order(
            user_id, payload.bot_id, payload.symbol, payload.side,
            payload.quantity, payload.price,
            idempotency_key=payload.idempotency_key,
            quote_amount_eur=notional,
            status="sending" if bot.get("is_live") else "filled",
            is_live=bool(bot.get("is_live")),
            exchange_name=live_keys[0].exchange_name if live_keys else None,
        )
        if not is_new_order:
            existing = await self.repository.get_manual_order_by_idempotency_key(
                user_id, payload.idempotency_key
            )
            if (not existing or int(existing["bot_id"]) != payload.bot_id
                    or existing["symbol"] != payload.symbol or existing["side"] != payload.side
                    or abs(float(existing["quantity"]) - payload.quantity) > 1e-8
                    or abs(float(existing["limit_price"]) - payload.price) > 1e-8):
                raise HTTPException(409, "Idempotency key hoort bij een andere order.")
            return {
                "ok": True, "duplicate": True, "order_id": order_id,
                "symbol": existing["symbol"], "side": existing["side"],
                "quantity": float(existing["quantity"]),
                "price": float(existing["limit_price"]),
                "notional_eur": float(existing["quote_amount_eur"] or 0),
                "mode": "manual", "status": existing["status"],
                "trace_id": trace_id,
            }

        cash_delta = -notional if payload.side == "buy" else notional
        qty_delta = payload.quantity if payload.side == "buy" else -payload.quantity

        if bot.get("is_live"):
            # Commit a unique sending intent before contacting the exchange. The
            # external outcome can be uncertain, so this key must never submit twice.
            await self.session.commit()
            key = live_keys[0]
            try:
                client = await ExchangeService.get_client(
                    key.exchange_name, key.api_key, key.api_secret, key.api_passphrase
                )
                exchange_order = await ExchangeService.create_order(
                    client, payload.symbol, payload.side, payload.quantity,
                    payload.price, order_type="limit",
                )
            except Exception:
                logger.error("Live order outcome uncertain: local order %s", order_id)
                await self.session.rollback()
                await self.repository.set_exchange_order_details(
                    user_id, order_id, key.exchange_name, None, payload.symbol,
                    "unknown_exchange_state",
                )
                await self.session.commit()
                raise HTTPException(502, {
                    "code": "LIVE_ORDER_STATE_UNKNOWN",
                    "message": "Exchange antwoord onzeker. Controleer de order bij de exchange; verstuur geen tweede order.",
                    "order_id": order_id,
                })
            exchange_id = str((exchange_order or {}).get("id") or "")
            await self.repository.set_exchange_order_details(
                user_id, order_id, key.exchange_name, exchange_id or None,
                str((exchange_order or {}).get("symbol") or f"{payload.symbol}/EUR"),
                "sent" if exchange_id else "unknown_exchange_state",
            )
            await self.session.commit()
            if exchange_id:
                try:
                    await asyncio.to_thread(reconcile_live_orders, user_id=user_id, order_id=order_id)
                except Exception:
                    logger.exception("Immediate live order reconciliation failed: local order %s", order_id)
            current_order = await self.repository.get_manual_order_by_idempotency_key(
                user_id, payload.idempotency_key
            )
            result = {
                "ok": True, "order_id": order_id, "symbol": payload.symbol,
                "side": payload.side, "quantity": payload.quantity,
                "price": payload.price, "notional_eur": notional,
                "mode": "manual", "status": current_order["status"] if current_order else
                    ("sent" if exchange_id else "unknown_exchange_state"),
                "duplicate": False, "trace_id": trace_id,
            }
            await self._record_execution_audit_event(
                user_id, "live_manual_order_confirmed",
                self._manual_order_audit_payload(
                    "live_manual_order_confirmed", bot=bot, payload=payload,
                    notional=notional, result={**result, "not_persisted": False,
                    "exchange_order_created": bool(exchange_id),
                    "missing_indicators": live_indicator_gate.get("missing_indicators")},
                    source="manual_order_execute", trace_id=trace_id,
                ), trace_id=trace_id,
            )
            return result

        await self.repository.create_bot_execution(user_id, order_id, payload.quantity, payload.price)
        await self.repository.insert_bot_ledger(
            user_id, payload.bot_id, order_id, payload.symbol, cash_delta, qty_delta,
            payload.price, valuation_version=2 if not bot.get("is_live") else 1,
        )
        if payload.advice_decision_id:
            await FinnAdviceLearningService(self.session).link_order(
                user_id=user_id, decision_id=payload.advice_decision_id,
                market_id=int(bot["market_id"]), order_id=int(order_id),
            )
        
        await self.session.commit()
        if paper_match.get("status") == "partial_confirmed":
            await self._record_execution_audit_event(
                user_id, "paper_missing_indicator_acknowledged",
                self._manual_order_audit_payload(
                    "paper_missing_indicator_acknowledged", bot=bot, payload=payload,
                    notional=notional,
                    result={"order_id": order_id, "not_persisted": False,
                            "exchange_order_created": False,
                            "missing_indicators": paper_match.get("missing_indicators")},
                    source="manual_order_execute", trace_id=trace_id,
                ), trace_id=trace_id,
            )
        try:
            await asyncio.to_thread(sync_snapshot_all_for_user, user_id)
        except Exception:
            # The order and ledger have already committed. A projection failure
            # must never be reported as a failed execution that invites a retry.
            logger.exception("Post-order portfolio snapshot failed for user=%s order=%s", user_id, order_id)
        
        result = {
            "ok": True, "order_id": order_id, "symbol": payload.symbol, "side": payload.side,
            "quantity": payload.quantity,
            "price": payload.price,
            "notional_eur": notional,
            "mode": "manual",
            "status": "filled",
            "duplicate": False,
            "trace_id": trace_id,
        }
        return result

    async def preflight_manual_order(self, payload: BotManualOrderSchema, user_id: int, trace_id: Optional[str] = None) -> dict:
        self._validate_manual_order_payload(payload)
        bot = await self.repository.get_bot_config(user_id, payload.bot_id)
        if not bot:
            raise HTTPException(404, "Bot niet gevonden")
        if not bot.get("is_active", True):
            raise HTTPException(409, "Deze bot is gepauzeerd. Hervat de bot voordat je een order voorbereidt.")
        self._require_manual_order_bot_symbol(bot, payload)

        notional = round(payload.quantity * payload.price, 2)
        if notional <= 0:
            raise HTTPException(400, "Orderwaarde moet groter zijn dan 0.")

        paper_match = await self._paper_manual_buy_match(user_id, bot, payload)
        if not paper_match["allowed"]:
            raise HTTPException(409, {
                "code": (
                    "PAPER_DCA_NOT_DUE" if paper_match["status"] == "dca_not_due" else
                    "PAPER_DCA_PERIOD_ALREADY_USED" if paper_match["status"] == "dca_period_already_used" else
                    "PAPER_SETUP_MATCH_REQUIRED"
                ),
                "message": paper_match["message"],
                "safe_next_step": paper_match["safe_next_step"],
                "setup_match_status": paper_match["status"],
                "existing_order_id": paper_match.get("existing_order_id"),
                "existing_order_status": paper_match.get("existing_order_status"),
                "existing_decision_id": paper_match.get("existing_decision_id"),
            })

        live_indicator_gate = await self._live_missing_indicator_buy_ack(user_id, bot, payload)
        if not live_indicator_gate["allowed"]:
            return {
                "ok": False, "blocked": True, "code": "LIVE_INDICATOR_ACK_REQUIRED",
                "message": live_indicator_gate["message"],
                "safe_next_step": live_indicator_gate["safe_next_step"],
                "missing_indicators": live_indicator_gate["missing_indicators"],
                "bot_id": payload.bot_id, "symbol": payload.symbol,
                "side": payload.side, "is_live": True,
                "not_persisted": True, "exchange_order_created": False,
            }

        live_context = await self.require_live_manual_order_preflight_context(user_id, bot, payload, notional)
        stats = await self.repository.get_bot_ledger_stats(user_id, payload.bot_id, date.today())
        paper_cash = None
        if not bot.get("is_live"):
            if str(payload.symbol).upper() != str(bot.get("symbol") or "").upper():
                raise HTTPException(400, "Paper-orderasset wijkt af van de gekoppelde botasset.")
            paper_cash = await self.repository.get_paper_cash(
                user_id=user_id, bot_id=payload.bot_id,
                symbol=str(payload.symbol).upper(),
            )
        cash_balance = await self._actual_cash_for_order(bot, user_id, payload.symbol) if bot.get("is_live") and payload.side == "buy" else paper_cash
        bot_guardrails = self._validate_manual_order_budget_context(bot, stats, payload, notional, cash_balance)
        if bot.get("is_live") and payload.side == "sell":
            await self._require_live_sell_balance(user_id, payload.symbol, payload.quantity)

        result = {
            "ok": True,
            "mode": "manual_order_preflight",
            "not_persisted": True,
            "exchange_order_created": False,
            "order_id": None,
            "bot_id": payload.bot_id,
            "symbol": payload.symbol,
            "side": payload.side,
            "quantity": payload.quantity,
            "price": payload.price,
            "notional_eur": notional,
            "is_live": bool(bot.get("is_live")),
            "live_preflight": live_context.get("live_preflight"),
            "decision_freshness": live_context.get("decision_freshness"),
            "live_market_price": live_context.get("live_market_price"),
            "live_order_guardrails": live_context.get("live_order_guardrails"),
            "bot_guardrails": bot_guardrails,
            "trace_id": trace_id,
            "verified": {
                "manual_order_preflight": True,
                "not_persisted": True,
                "no_exchange_order": True,
                "live_preflight": bool(live_context.get("live_preflight")) if bot.get("is_live") else None,
                "fresh_decision_context": bool((live_context.get("decision_freshness") or {}).get("fresh")) if bot.get("is_live") else None,
                "fresh_market_price": bool(live_context.get("live_market_price")) if bot.get("is_live") else None,
                "live_order_guardrails": bool((live_context.get("live_order_guardrails") or {}).get("ok")) if bot.get("is_live") else None,
            },
        }
        if bot.get("is_live"):
            await self._record_execution_audit_event(
                user_id,
                "live_manual_order_preflight",
                self._manual_order_audit_payload(
                    "live_manual_order_preflight",
                    bot=bot,
                    payload=payload,
                    notional=notional,
                    result=result,
                    source="manual_order_preflight",
                    trace_id=trace_id,
                ),
                trace_id=trace_id,
            )
            if payload.setup_block_acknowledged:
                await self._record_execution_audit_event(
                    user_id,
                    "live_setup_block_acknowledged",
                    self._manual_order_audit_payload(
                        "live_setup_block_acknowledged",
                        bot=bot,
                        payload=payload,
                        notional=notional,
                        result=result,
                        source="manual_order_preflight",
                        trace_id=trace_id,
                    ),
                    trace_id=trace_id,
                )
        return result

    def _require_manual_order_bot_symbol(self, bot: Dict[str, Any], payload: BotManualOrderSchema) -> None:
        # Live pair routing still needs an exchange-specific execution contract.
        # Paper orders settle in virtual EUR and already bind their preview to
        # the bot's exact market quote, FX source and owner-scoped score match.
        if bot.get("is_live") and bot.get("market_id") is not None:
            raise HTTPException(409, {
                "code": "EXACT_MARKET_EXECUTION_PENDING",
                "message": "Handmatige Live-orders voor dit handelspaar zijn nog niet beschikbaar.",
            })
        if str(payload.symbol or "").strip().upper() != str(bot.get("symbol") or "").strip().upper():
            raise HTTPException(400, "Orderasset wijkt af van de gekoppelde botasset.")

    def _validate_manual_order_payload(self, payload: BotManualOrderSchema) -> None:
        side = str(payload.side or "").lower().strip()
        if side not in {"buy", "sell"}:
            raise HTTPException(400, "side moet 'buy' of 'sell' zijn.")
        payload.side = side

        symbol = str(payload.symbol or "").strip().upper()
        if len(symbol) < 2 or len(symbol) > 20:
            raise HTTPException(400, "symbol is verplicht en moet 2-20 karakters lang zijn.")
        payload.symbol = symbol

        if payload.quantity is None or not isfinite(float(payload.quantity)) or float(payload.quantity) <= 0:
            raise HTTPException(400, "quantity moet groter zijn dan 0.")
        if payload.price is None or not isfinite(float(payload.price)) or float(payload.price) <= 0:
            raise HTTPException(400, "price moet groter zijn dan 0.")
        if not isfinite(float(payload.quantity) * float(payload.price)):
            raise HTTPException(400, "Orderwaarde moet een eindig bedrag zijn.")
        if payload.value_eur is not None and (not isfinite(float(payload.value_eur)) or float(payload.value_eur) <= 0):
            raise HTTPException(400, "value_eur moet groter zijn dan 0 wanneer meegegeven.")
        if payload.idempotency_key is not None:
            key = str(payload.idempotency_key).strip()
            if len(key) < 8 or len(key) > 120:
                raise HTTPException(400, "idempotency_key moet tussen 8 en 120 karakters lang zijn.")
            payload.idempotency_key = key

    async def skip_bot_today(self, bot_id: int, report_date_str: Optional[str], user_id: int) -> dict:
        report_date = date.fromisoformat(report_date_str) if report_date_str else datetime.now(ZoneInfo("Europe/Amsterdam")).date()
        decision_id = await self.repository.mark_decision_skipped(user_id, bot_id, report_date)
        if not decision_id:
            raise HTTPException(409, "Decision is al afgehandeld")
            
        await self.repository.cancel_orders_for_decision(user_id, bot_id, decision_id)
        await self.session.commit()
        try:
            bot = await self.repository.get_bot_config(user_id, bot_id)
            if bot and not bot.get("is_live"):
                from backend.celery_task.store_daily_scores_task import publish_coach_bot_decision
                publish_coach_bot_decision.delay(user_id, decision_id)
        except Exception:
            logger.warning("FINN Paper decision feed dispatch failed after skip", exc_info=True)
        return {"ok": True, "status": "skipped"}

    # ==========================
    # AGENT TRIGGERS
    # ==========================
    async def run_bot_agent_generate(
        self,
        bot_id: int,
        report_date_str: Optional[str],
        user_id: int,
        trace_id: Optional[str] = None,
        paper_only: bool = False,
    ) -> dict:
        report_date = datetime.now(ZoneInfo("Europe/Amsterdam")).date() if paper_only else (
            date.fromisoformat(report_date_str) if report_date_str else datetime.now(ZoneInfo("Europe/Amsterdam")).date()
        )
        if paper_only:
            bot = await self.repository.get_bot_config(user_id, bot_id)
            if not bot or bool(bot.get("is_live")) or not bool(bot.get("is_active")):
                raise HTTPException(409, "Paper-bot is niet meer actief als Paper")

        result = await asyncio.to_thread(sync_run_trading_bot_execution, user_id, report_date, bot_id, paper_only)
        
        if not result or not getattr(result, "get", lambda k: False)("ok"):
            if result and result.get("error") == "paper_mode_changed":
                raise HTTPException(409, "Bot is niet meer actief als Paper")
            raise HTTPException(502, "Botbeoordeling kon niet worden afgerond")
        decisions = result.get("decisions") or []
        skip_reasons = result.get("skip_reasons") or {}
        skip_reason = skip_reasons.get(bot_id) or skip_reasons.get(str(bot_id))
        execution_statuses = [str(row.get("execution_status") or "") for row in decisions]
        if paper_only:
            outcome = (
                "execution_failed" if any(status.startswith("failed:") for status in execution_statuses)
                else "paper_order_filled" if "filled" in execution_statuses
                else "decision_created" if decisions
                else skip_reason if skip_reason in {"not_due", "already_executed"}
                else "no_new_decision"
            )
            assessment = await self.repository.record_paper_assessment(
                user_id, bot_id, report_date, outcome, trace_id,
            )
            await self.session.commit()
        else:
            assessment = None
        return {
            "ok": True, "bot_id": bot_id, "date": str(report_date),
            "generated": bool(decisions),
            "skip_reason": skip_reason if not decisions and skip_reason in {"not_due", "already_executed"} else None,
            "paper_order_filled": any(status == "filled" for status in execution_statuses),
            "execution_failed": any(status.startswith("failed:") for status in execution_statuses),
            "decision_ids": [row.get("decision_id") for row in decisions if row.get("decision_id") is not None],
            "trace_id": trace_id,
            "paper_assessment": assessment,
        }

    async def mark_bot_executed(self, bot_id: int, decision_id: int, user_id: int) -> dict:
        try:
            await asyncio.to_thread(sync_execute_manual_decision, user_id, bot_id, decision_id)
        except Exception as e:
            raise HTTPException(409, str(e))
        # The fill is committed by sync_execute_manual_decision. A later
        # snapshot failure cannot turn that confirmed fill into a rejected
        # order response, or the owner might retry an already executed trade.
        snapshot_updated = True
        try:
            await asyncio.to_thread(sync_snapshot_all_for_user, user_id)
        except Exception:
            logger.exception("Paper snapshot failed after confirmed manual fill: decision=%s", decision_id)
            snapshot_updated = False
        return {
            "ok": True, "bot_id": bot_id, "decision_id": decision_id,
            "mode": "manual", "snapshot_updated": snapshot_updated,
        }

    # ==========================
    # BOT PORTFOLIOS
    # ==========================
    async def get_bot_portfolios(self, user_id: int) -> List[dict]:
        bots = await self.repository.get_bot_portfolios_base(user_id)
        if not bots: return []

        from backend.services.portfolio_fx_service import price_in_eur
        symbols = sorted({str(b.get("symbol") or "").strip().upper() for b in bots if b.get("symbol")})
        price_rows = await self.repository.get_valuatable_market_prices(symbols)
        exact_price_rows = await self.repository.get_valuatable_exact_market_prices([
            b["market_id"] for b in bots if b.get("market_id") is not None
        ]) if any(b.get("market_id") is not None for b in bots) else {}
        quote_currencies = await self.repository.get_asset_quote_currencies(symbols)
        fx_rates = await self.repository.get_portfolio_fx_rates()
        
        today = date.today()
        out = []
        for b in bots:
            bot_id = b["id"]
            unverified_ledger = bool(b.get("unverified_ledger"))
            symbol = str(b.get("symbol") or "").strip().upper()
            stats_raw = await self.repository.get_bot_ledger_stats(user_id, bot_id, today)
            
            stats = {
                "net_cash_delta_eur": stats_raw["net_cash"],
                "net_executed_cash_delta_eur": stats_raw["executed_cash"],
                "gross_executed_buys_eur": stats_raw.get("gross_executed_buys_eur"),
                "net_qty": stats_raw["net_qty"],
                "today_spent_eur": stats_raw["today_spent"],
                "today_reserved_eur": stats_raw["today_reserved"],
                "today_executed_eur": stats_raw["today_spent"],
                "last_price": None,
                "position_value_eur": None,
                "invested_eur": abs(stats_raw["executed_cash"]),
                "paper_cash_eur": (
                    float(b["paper_cash_eur"])
                    if not b["is_live"] and b.get("paper_cash_eur") is not None else None
                ),
                "paper_cash_configured": bool(
                    not b["is_live"] and b.get("paper_cash_eur") is not None
                ),
            }
            if unverified_ledger:
                stats["net_cash_delta_eur"] = None
                stats["net_executed_cash_delta_eur"] = None
                stats["gross_executed_buys_eur"] = None
                stats["net_qty"] = None
                stats["invested_eur"] = None
                stats["paper_cash_eur"] = None
            
            stats["remaining_budget_limit_eur"] = (
                max(float(b["budget_total_eur"]) - stats["invested_eur"], 0)
                if stats["invested_eur"] is not None else None
            )
            stats["remaining_daily_eur"] = (
                max(float(b["budget_daily_limit_eur"]) - stats["today_spent_eur"], 0)
                if not unverified_ledger else None
            )
            
            # Bot cards use the same dated EUR price as FINN and Portfolio.
            market_id = b.get("market_id")
            market = (exact_price_rows.get(int(market_id)) or {}) if market_id is not None else (price_rows.get(symbol) or {})
            quote = market.get("quote_currency")
            expected_quote = b.get("quote_currency") if market_id is not None else quote_currencies.get(symbol)
            if (quote != expected_quote or (market_id is not None and
                    str(market.get("symbol") or "").upper() != symbol)):
                market = {}
                quote = None
            eur_price, source_at, factor, fx_at = price_in_eur(
                price=market.get("price"),
                price_at=market.get("source_observed_at" if market_id is not None else "observed_at"),
                quote_currency=quote, fx=fx_rates.get(str(quote or "").upper()),
            )
            stats["last_price"] = eur_price
            stats["price_currency"] = "EUR" if eur_price is not None else None
            stats["price_source_at"] = source_at
            stats["fx_eur_per_unit"] = factor
            stats["fx_source_at"] = fx_at
            if stats["net_qty"] == 0 and not unverified_ledger:
                stats["position_value_eur"] = 0.0
            elif eur_price is not None and not unverified_ledger:
                stats["position_value_eur"] = round(stats["net_qty"] * eur_price, 2)
            
            out.append({
                "bot_id": bot_id,
                "name": b["name"],
                "is_active": bool(b["is_active"]),
                "is_live": bool(b["is_live"]),
                "valuation_status": (
                    "unverified_ledger" if unverified_ledger else
                    "unpriced_position" if stats["position_value_eur"] is None else "available"
                ),
                "mode": b["mode"],
                "risk_profile": b["risk_profile"],
                "symbol": symbol,
                "budget": {
                    "total_eur": float(b["budget_total_eur"]),
                    "daily_limit_eur": float(b["budget_daily_limit_eur"]),
                    "min_order_eur": float(b["budget_min_order_eur"]),
                    "max_order_eur": float(b["budget_max_order_eur"]),
                },
                "stats": stats
            })
        return out

    async def get_bot_trades(self, bot_id: int, limit: int, user_id: int) -> List[dict]:
        rows = await self.repository.get_bot_trades(user_id, bot_id, max(1, min(100, limit)))
        out = []
        for r in rows:
            out.append({
                "id": r["execution_id"],
                "bot_id": bot_id,
                "symbol": r["symbol"],
                "side": r["side"],
                "qty": float(r["filled_qty"] or 0),
                "price": float(r["avg_fill_price"]) if r["avg_fill_price"] is not None else None,
                "amount_eur": round(float(r["filled_qty"] or 0) * float(r["avg_fill_price"] or 0), 2),
                "executed_at": _utc_iso(r.get("created_at")),
                "mode": r.get("executed_by") or ("manual" if r.get("source") == "manual" else "unknown"),
                "environment": r.get("execution_environment") or "unknown",
                "status": r["status"],
                "exit_evidence": _paper_exit_evidence(r.get("decision_kind"), r.get("decision_evidence")),
            })
        return out

    async def get_account_bot_trades(self, user_id: int, limit: int, offset: int) -> dict:
        limit = max(1, min(100, limit))
        offset = max(0, offset)
        rows = await self.repository.get_account_bot_trades(user_id, limit + 1, offset)
        items = [{
            "id": r["execution_id"], "bot_id": r["bot_id"], "bot_name": r["bot_name"],
            "symbol": r["symbol"], "side": r["side"],
            "qty": float(r["filled_qty"] or 0),
            "price": float(r["avg_fill_price"]) if r["avg_fill_price"] is not None else None,
            "amount_eur": round(float(r["filled_qty"] or 0) * float(r["avg_fill_price"] or 0), 2),
            "executed_at": _utc_iso(r.get("executed_at")),
            "environment": r.get("execution_environment") or "unknown",
            "execution_mode": r.get("executed_by") or ("manual" if r.get("source") == "manual" else "unknown"),
            "status": r["status"],
            "exit_evidence": _paper_exit_evidence(r.get("decision_kind"), r.get("decision_evidence")),
        } for r in rows[:limit]]
        return {"items": items, "has_more": len(rows) > limit,
                "next_offset": offset + limit if len(rows) > limit else None}

    # ==========================
    # BOT TRADE PLAN CRUD
    # ==========================
    async def save_trade_plan(self, decision_id: int, payload: TradePlanUpsertSchema, user_id: int) -> dict:
        exists = await self.repository.get_bot_decision(user_id, decision_id)
        if not exists:
            raise HTTPException(404, "Decision niet gevonden")
            
        await self.repository.upsert_bot_trade_plan(
            user_id, decision_id, payload.entry_plan, payload.stop_loss, payload.targets, payload.risk
        )
        await self.session.commit()
        
        return {"ok": True, "decision_id": decision_id, "trade_plan": payload.dict()}

    async def get_trade_plan(self, decision_id: int, user_id: int) -> dict:
        row = await self.repository.get_bot_trade_plan(user_id, decision_id)
        if not row:
            return {"entry_plan": [], "stop_loss": {}, "targets": [], "risk": {}}
        return {
            "entry_plan": self._safe_json(row["entry_plan"], []),
            "stop_loss": self._safe_json(row["stop_loss"], {}),
            "targets": self._safe_json(row["targets"], []),
            "risk": self._safe_json(row["risk_json"], {})
        }

    # ==========================
    # BALANCE HISTORY (PORTFOLIO/BOT)
    # ==========================
    async def get_portfolio_history(self, bucket: str, limit: int, user_id: int, is_live: Optional[bool] = None) -> List[dict]:
        if is_live is not None:
            rows = await self.repository.get_filtered_portfolio_balance_history(user_id, is_live, bucket, max(1, min(limit, 2000)))
            return [{
                "ts": r["ts"].isoformat() if r.get("ts") else None,
                "equity": float(r["equity_eur"] or 0),
                "cash": float(r["cash_eur"] or 0),
                "btc_qty": float(r["btc_qty"] or 0),
                "btc_value": float(r["btc_value_eur"] or 0),
                "invested": float(r["invested_eur"] or 0),
                "unrealized_pnl": float(r["unrealized_pnl_eur"] or 0)
            } for r in rows]

        rows = await self.repository.get_portfolio_balance_history(user_id, bucket, max(1, min(limit, 2000)))
        return [{
            "ts": r["ts"].isoformat() if r.get("ts") else None,
            "equity": float(r["equity_eur"] or 0),
            "cash": float(r["cash_eur"] or 0),
            "btc_qty": float(r["btc_qty"] or 0),
            "btc_value": float(r["btc_value_eur"] or 0),
            "invested": float(r["invested_eur"] or 0),
            "unrealized_pnl": float(r["unrealized_pnl_eur"] or 0)
        } for r in rows]

    async def get_bot_balance_history(self, bot_id: int, bucket: str, limit: int, user_id: int) -> List[dict]:
        rows = await self.repository.get_bot_balance_history(user_id, bot_id, bucket, max(1, min(limit, 2000)))
        out = []
        for r in rows:
            qty = float(r["net_qty"] or 0)
            price = float(r["price_eur"] or 0)
            invested = float(r["invested_eur"] or 0)
            btc_value = qty * price
            out.append({
                "ts": r["ts"].isoformat() if r.get("ts") else None,
                "equity": float(r["equity_eur"] or 0),
                "cash": float(r["cash_eur"] or 0),
                "btc_qty": qty,
                "price": price,
                "invested": invested,
                "btc_value": btc_value,
                "unrealized_pnl": btc_value - invested
            })
        return out
