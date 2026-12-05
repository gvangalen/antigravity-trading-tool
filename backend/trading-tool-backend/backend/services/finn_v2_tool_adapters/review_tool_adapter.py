from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import re

from fastapi import HTTPException
from sqlalchemy import text

from backend.domain.finn_v2_source_registry import FinnV2InformationSourceRegistry
from backend.services.bot_service import BotService
from backend.infrastructure.repositories.bot_repository import BotRepository
from backend.schemas.finn_v2_evidence_schema import ReviewHistoryData, ConfirmedLessonsData
from backend.services.finn_closed_trade_reflection_service import FinnClosedTradeReflectionService
from backend.services.finn_trade_review_service import reflection_zone
from backend.services.finn_trade_review_rollout import trade_review_enabled
from backend.services.finn_v2_tool_adapters.display_source_moment import amsterdam_source_moment


class ReviewToolAdapter:
    _WEEK_SUBJECT = re.compile(
        r"\b(?:weekreflectie|wekelijkse reflectie|weekly reflection|weekly review|wochenreflexion|"
        r"(?:mijn|deze|de|opgeslagen)\s+reflectie)\b", re.I)

    @classmethod
    def positive_week_subjects(cls, message: str):
        text_value = str(message or "")
        for match in cls._WEEK_SUBJECT.finditer(text_value):
            preceding = text_value[max(0, match.start() - 25):match.start()]
            if re.search(r"\b(?:niet|geen|zonder|not|without|kein|keine)\s+"
                         r"(?:(?:de|een|mijn|deze|the|a|my|this|die|meine|diese)\s+)?$",
                         preceding, re.I):
                continue
            following = text_value[match.end():match.end() + 45]
            if re.search(r"\b(?:niet\s+(?:meenemen|lezen|bespreken|tonen|ophalen|gebruiken)|"
                         r"not\s+(?:include|read|discuss|show|use))\b", following, re.I):
                continue
            yield match

    @classmethod
    def mentions_weekly_reflection(cls, message: str) -> bool:
        return any(cls.positive_week_subjects(message))

    def __init__(self, session):
        self.session = session
        self.bot_service = BotService(session)
        self.repository = BotRepository(session)
        self.sources = FinnV2InformationSourceRegistry()
        self.closed_trades = FinnClosedTradeReflectionService(session)

    async def confirmed_lessons(self, *, user_id: int, asset: str | None = None,
                                pair: str | None = None):
        """Return a bounded current view of durable user-confirmed lessons."""
        self.sources.get("review_history").validate_request(user_id=user_id)
        if not trade_review_enabled(user_id):
            raise LookupError("trade_review_disabled")
        symbol = str(asset or "").strip().upper() or None
        exact_pair = str(pair or "").strip().upper() or None
        if exact_pair:
            if not re.fullmatch(r"[A-Z0-9]{2,15}/[A-Z0-9]{2,10}", exact_pair):
                raise LookupError("invalid_trading_pair")
            pair_asset, pair_quote = exact_pair.split("/", 1)
            if symbol is not None and symbol != pair_asset:
                raise LookupError("conflicting_trading_pair")
            symbol = pair_asset
        else:
            pair_asset = pair_quote = None
        result = await self.session.execute(text("""
            SELECT l.review_id, r.symbol, r.bot_id, r.execution_environment,
                   r.exit_at, l.lesson_text, l.confirmed_at,
                   CASE WHEN m.id IS NOT NULL THEN
                     UPPER(m.asset_symbol) || '/' || UPPER(m.quote_currency)
                   END AS trading_pair
            FROM finn_trade_review_lessons l
            JOIN finn_trade_reviews r ON r.user_id=l.user_id AND r.id=l.review_id
            LEFT JOIN bot_ledger opening ON opening.id=r.opening_ledger_id
              AND opening.user_id=r.user_id
              AND opening.bot_id=r.bot_id
              AND opening.entry_type='execute'
              AND split_part(UPPER(opening.symbol), '/', 1)=split_part(UPPER(r.symbol), '/', 1)
            LEFT JOIN bot_orders o ON o.id=opening.order_id
              AND o.user_id=opening.user_id
              AND o.bot_id=r.bot_id
              AND o.execution_environment=r.execution_environment
              AND (opening.market_id IS NULL OR opening.market_id=o.market_id)
            LEFT JOIN trading_markets m ON m.id=o.market_id
              AND UPPER(m.asset_symbol)=split_part(UPPER(r.symbol), '/', 1)
              AND (split_part(UPPER(r.symbol), '/', 2)=''
                   OR UPPER(r.symbol)=UPPER(m.asset_symbol) || '/' || UPPER(m.quote_currency))
              AND (split_part(UPPER(opening.symbol), '/', 2)=''
                   OR UPPER(opening.symbol)=UPPER(m.asset_symbol) || '/' || UPPER(m.quote_currency))
            WHERE l.user_id=:user_id AND l.status='active'
              AND l.evidence_revision=r.input_revision
              AND (CAST(:asset AS TEXT) IS NULL OR UPPER(r.symbol)=:asset
                   OR UPPER(r.symbol) LIKE :asset_prefix)
              AND (CAST(:pair AS TEXT) IS NULL OR
                   (UPPER(m.asset_symbol)=:pair_asset
                    AND UPPER(m.quote_currency)=:pair_quote))
            ORDER BY l.confirmed_at DESC, l.review_id DESC
            LIMIT 6
        """), {"user_id": user_id, "asset": symbol,
               "asset_prefix": f"{symbol}/%" if symbol else "",
               "pair": exact_pair, "pair_asset": pair_asset,
               "pair_quote": pair_quote})
        rows = [dict(row._mapping) for row in result.fetchall()]
        lessons = [{
            "review_id": int(row["review_id"]),
            "symbol": str(row["symbol"] or "").upper(),
            "trading_pair": row.get("trading_pair"),
            "bot_id": int(row["bot_id"]) if row.get("bot_id") is not None else None,
            "environment": row["execution_environment"],
            "exit_at": row["exit_at"].isoformat(),
            "confirmed_lesson": {
                "lesson_text": re.sub(r"[\x00-\x1f\x7f]+", " ", str(row["lesson_text"])).strip()[:500],
                "confirmed_at": row["confirmed_at"].isoformat(),
                "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
            },
        } for row in rows[:5]]
        return {
            "data": ConfirmedLessonsData(
                lessons=lessons, sample_count=len(lessons), has_more=len(rows) > 5,
            ),
            "summary": {"title": "confirmed_lessons", "kind": "user_confirmed_reflections",
                        "count": len(lessons), "has_more": len(rows) > 5},
            "as_of": rows[0]["confirmed_at"] if rows else None,
            "freshness_status": "not_applicable",
            "source": "finn_trade_review_lessons", "schema_name": "ConfirmedLessonsData",
            "entity_type": "confirmed_lessons",
        }

    @staticmethod
    def requested_review_id(message: str) -> int | None:
        match = re.search(r"\b(?:trade[ -]?review|trade[ -]?reflectie|review|reflectie|dossier)\s*#\s*(\d{1,12})\b", str(message or ""), re.I)
        return int(match.group(1)) if match else None

    @staticmethod
    def requested_week_start(message: str, *, reference_year: int | None = None) -> date | None:
        """Resolve an explicitly dated reflection week, without borrowing a trade date."""
        text_value = str(message or "")
        subjects = list(ReviewToolAdapter.positive_week_subjects(text_value))
        subject = next((match for match in subjects
                        if not re.match(r"\s*#\s*\d", text_value[match.end():])), None)
        if subject is None:
            return None
        clause = text_value[subject.end():subject.end() + 120].strip()
        iso = re.match(r"^(?:van|voor|over|from|of|vom|für)?\s*(20\d{2}-\d{2}-\d{2})\b", clause, re.I)
        if iso:
            try:
                week = date.fromisoformat(iso.group(1))
                if week.weekday() != 0:
                    raise ValueError("reflection_week_invalid")
                return week
            except ValueError:
                raise ValueError("reflection_week_invalid") from None
        months = {
            "januari": 1, "jan": 1, "january": 1, "februari": 2, "feb": 2, "february": 2,
            "maart": 3, "mrt": 3, "march": 3, "mar": 3, "april": 4, "apr": 4,
            "mei": 5, "may": 5, "juni": 6, "jun": 6, "june": 6,
            "juli": 7, "jul": 7, "july": 7, "augustus": 8, "aug": 8, "august": 8,
            "september": 9, "sep": 9, "sept": 9, "oktober": 10, "okt": 10,
            "october": 10, "oct": 10, "november": 11, "nov": 11,
            "december": 12, "dec": 12,
        }
        month_pattern = "|".join(sorted(months, key=len, reverse=True))
        named = re.match(
            rf"^(?:van|voor|over|from|of|vom|für)?\s*(\d{{1,2}})(?:\s+({month_pattern})\.?)?\s*"
            rf"(?:[–—-]|tot|to|bis)\s*"
            rf"(\d{{1,2}})\s+({month_pattern})\.?(?:\s+(20\d{{2}}))?"
            rf"(?=$|[.,;!?]|\s(?!20\d{{2}}))", clause, re.I)
        if not named:
            if (re.match(r"^(?:van|voor|over|from|of|vom|für)?\s*\d", clause, re.I)
                    or (re.match(r"^(?:van|voor|over|from|of|vom|für)\b", clause, re.I)
                        and re.search(r"\d", clause[:60]))):
                raise ValueError("reflection_week_invalid")
            return None
        year = int(named.group(5)) if named.group(5) else reference_year
        if year is None or not 2000 <= year <= 2099:
            raise ValueError("reflection_week_invalid")
        try:
            end_month = months[named.group(4).lower()]
            end = date(year, end_month, int(named.group(3)))
            start_month = (months[named.group(2).lower()] if named.group(2) else
                           end_month if int(named.group(1)) <= int(named.group(3)) else
                           (end_month - 2) % 12 + 1)
            start_year = year - 1 if start_month == 12 and end_month == 1 else year
            week = date(start_year, start_month, int(named.group(1)))
        except ValueError:
            raise ValueError("reflection_week_invalid") from None
        if week.weekday() != 0 or end != week + timedelta(days=6):
            raise ValueError("reflection_week_invalid")
        return week

    @staticmethod
    def _utc_instant(value: datetime | str) -> datetime:
        instant = datetime.fromisoformat(value) if isinstance(value, str) else value
        # Legacy bot_decisions.decision_ts is TIMESTAMP WITHOUT TIME ZONE and
        # is written in UTC. Review exits are TIMESTAMPTZ. Normalize before
        # combining them; max(naive, aware) otherwise fails the whole read.
        return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)

    @staticmethod
    def _paper_exit_summary(raw: dict | None) -> str:
        if (not isinstance(raw, dict) or not isinstance(raw.get("trigger"), str)
                or raw["trigger"] not in {"stop_loss", "first_target"}):
            return ""

        def numeric(key: str) -> str | None:
            value = raw.get(key)
            try:
                amount = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            return str(amount) if math.isfinite(amount) and amount > 0 else None

        def instant(key: str) -> str | None:
            value = raw.get(key)
            if not isinstance(value, str):
                return None
            try:
                return ReviewToolAdapter._utc_instant(value).isoformat()
            except ValueError:
                return None

        currency = raw.get("source_price_currency")
        currency = currency if isinstance(currency, str) and currency in {"EUR", "USD", "USDT"} else None
        execution_currency = raw.get("execution_source_price_currency")
        execution_currency = (execution_currency if isinstance(execution_currency, str)
                              and execution_currency in {"EUR", "USD", "USDT"} else None)
        facts = [f"vastgelegd Paper-exitlabel {raw['trigger']} (botbewijs, geen onafhankelijke beursuitvoering)"]
        if currency:
            facts.append(f"opgeslagen stop {numeric('saved_stop_loss') or 'onbekend'} {currency}")
            facts.append(f"eerste doel {numeric('saved_first_target') or 'onbekend'} {currency}")
            facts.append(
                f"beslissingskoers {numeric('source_price') or 'onbekend'} {currency} "
                f"op {instant('source_price_at') or 'onbekend'}")
        if execution_currency:
            facts.append(
                f"uitvoeringskoers {numeric('execution_source_price') or 'onbekend'} "
                f"{execution_currency} op {instant('execution_source_price_at') or 'onbekend'}")
        facts.append(
            f"EUR-factor bij uitvoering {numeric('execution_fx_eur_per_unit') or 'onbekend'} "
            f"op {instant('execution_fx_observed_at') or 'onbekend'}")
        return "; " + "; ".join(facts)

    async def execute(self, *, user_id: int, asset: str | None = None, selector: dict | None = None,
                      review_id: int | None = None,
                      selected_feed_decision_id: int | None = None,
                      selected_feed_snapshot: dict | None = None,
                      include_weekly_reflection: bool = False,
                      requested_week_start: date | None = None,
                      invalid_requested_week: bool = False, **_kwargs):
        self.sources.get("review_history").validate_request(user_id=user_id)
        selected_feed_decision = None
        if review_id is None and type(selected_feed_decision_id) is int and selected_feed_decision_id > 0:
            selected_result = await self.session.execute(text("""
                SELECT d.id, d.bot_id, d.action, d.status, d.decision_ts,
                       d.amount_eur, b.name AS bot_name,
                       COALESCE(d.symbol, s.symbol, s.data->>'symbol', st.symbol, b.symbol) AS symbol,
                       tm.quote_currency,
                       COALESCE(b.is_live,FALSE) AS is_live,
                       o.status AS order_status, o.quote_amount_eur AS filled_amount_eur
                FROM bot_decisions d JOIN bot_configs b
                  ON b.id=d.bot_id AND b.user_id=d.user_id
                LEFT JOIN strategies s ON s.id=b.strategy_id AND s.user_id=b.user_id
                LEFT JOIN setups st ON st.id=s.setup_id AND st.user_id=b.user_id
                LEFT JOIN trading_markets tm ON tm.id=b.market_id
                LEFT JOIN LATERAL (
                  SELECT status, quote_amount_eur FROM bot_orders o
                  WHERE o.user_id=d.user_id AND o.bot_id=d.bot_id
                    AND o.decision_id=d.id AND o.execution_environment='paper'
                  ORDER BY o.id DESC LIMIT 1
                ) o ON TRUE
                WHERE d.user_id=:user_id AND d.id=:decision_id
                  AND COALESCE(b.is_live,FALSE)=FALSE
            """), {"user_id": user_id, "decision_id": selected_feed_decision_id})
            selected = selected_result.mappings().first()
            selected_symbol = str(selected["symbol"] or "").upper() if selected else ""
            selected_pair = (selected_symbol if "/" in selected_symbol else
                             f"{selected_symbol}/{selected['quote_currency']}"
                             if selected and selected["quote_currency"] else None)
            # A legacy Paper bot may save only BTC while the active chart uses
            # BTC/USDT. Keep that selected event, but do not let a persisted
            # BTC feed selection contaminate a later AAPL question.
            selected_base = selected_symbol.split("/", 1)[0]
            requested_base = str(asset or "").upper().split("/", 1)[0]
            snapshot = None
            if selected and isinstance(selected_feed_snapshot, dict):
                facts = selected_feed_snapshot.get("evidence") or {}
                observed = selected_feed_snapshot.get("source_observed_at")
                try:
                    source_at = self._utc_instant(observed) if observed else None
                    evidence_at = self._utc_instant(facts.get("source_observed_at"))
                except (TypeError, ValueError):
                    source_at = evidence_at = None
                action = str(facts.get("action") or "").lower()
                if (selected_feed_snapshot.get("event_type") == "bot_decision"
                        and str(selected_feed_snapshot.get("subject_id")) == str(selected["bot_id"])
                        and str(facts.get("decision_id")) == str(selected["id"])
                        and source_at is not None and source_at == evidence_at
                        and action in {"hold", "houd_vast", "buy", "sell"}):
                    snapshot = {"action": action, "at": source_at,
                                "status": str(facts.get("status") or "").lower(),
                                "order_status": str(facts.get("order_status") or "").lower(),
                                "amount_eur": facts.get("amount_eur"),
                                "reasons": [reason[:240] for reason in
                                            (facts.get("reasons") if isinstance(facts.get("reasons"), list) else [])[:2]
                                            if isinstance(reason, str) and reason.strip()]}
            if selected and (not asset or selected_base == requested_base) and (
                    selected_feed_snapshot is None or snapshot is not None):
                # Assessment rows are updated in place within a trading day.
                # The owner-scoped feed item is the immutable decision snapshot;
                # a later row revision must not rewrite its historical moment.
                decision_at = snapshot["at"] if snapshot else self._utc_instant(selected["decision_ts"])
                paper_executed = (snapshot["status"] == "executed" and snapshot["order_status"] == "filled"
                                  if snapshot else selected["status"] == "executed" and selected["order_status"] == "filled")
                selected_feed_decision = {
                    "bot_name": selected["bot_name"],
                    "symbol": selected["symbol"], "action": snapshot["action"] if snapshot else selected["action"],
                    "pair": selected_pair,
                    "persistence_status": snapshot["status"] if snapshot else selected["status"],
                    "decision_at": decision_at.isoformat(),
                    "decision_at_amsterdam": amsterdam_source_moment(decision_at),
                    "paper_order_status": snapshot["order_status"] if snapshot else selected["order_status"],
                    "reasons": snapshot["reasons"] if snapshot else [],
                    "paper_executed": paper_executed,
                    "filled_amount_eur": (snapshot["amount_eur"] if snapshot and paper_executed
                                          else selected["filled_amount_eur"] if paper_executed else None),
                    "source_row_changed": bool(snapshot and decision_at != self._utc_instant(selected["decision_ts"])),
                }
        # A selected feed card asks about that event. A newer per-bot summary
        # would compete with it and can wrongly replace its historical time.
        referenced_bot_decisions = []
        requested_minute = (selector or {}).get("_decision_window_start_utc")
        if isinstance(requested_minute, str) and review_id is None and not selected_feed_decision:
            try:
                start_utc = self._utc_instant(requested_minute)
                if start_utc.second or start_utc.microsecond:
                    raise ValueError("decision_minute_not_aligned")
            except (TypeError, ValueError):
                start_utc = None
            if start_utc is not None:
                rows_at_minute = await self.repository.get_bot_decisions_in_window(
                    user_id, start_utc, start_utc + timedelta(minutes=1),
                )
                for row in rows_at_minute:
                    if (asset and str(row.get("symbol") or "").upper().split("/", 1)[0]
                            != str(asset).upper().split("/", 1)[0]):
                        continue
                    scores = self.bot_service._safe_json(row.get("scores_json"), {})
                    reasons = self.bot_service._display_reasons(
                        self.bot_service._safe_json(row.get("reason_json"), []),
                    )
                    safety = BotService._safety_contract({
                        "id": row["decision_id"], "bot_id": row["bot_id"],
                        "status": row.get("status"),
                        "created_at": row.get("created_at") or row["decision_ts"],
                        "guardrails_result": scores.get("guardrails_result"),
                        "guardrails_checked_at": scores.get("guardrails_checked_at"),
                        "execution_failure": scores.get("execution_failure"),
                        "strategy_reason": scores.get("strategy_reason"),
                    }, bool(row.get("is_live")), historical=True)
                    # The decision reason shown in Bot History is the saved
                    # reason_json entry. A no-proposal guardrail may add a
                    # generic safety sentence; it must not replace the actual
                    # reason why this bot held.
                    reason = (safety.get("reason") if safety.get("state") in {"blocked", "error"}
                              else None) or next(iter(reasons), None) or safety.get("reason")
                    referenced_bot_decisions.append({
                        "bot_id": row["bot_id"], "bot_name": str(row.get("bot_name") or "")[:100],
                        "symbol": row.get("symbol"), "is_live": bool(row.get("is_live")),
                        "action": row.get("action"), "decision_kind": row.get("decision_kind"),
                        "persistence_status": row.get("status"),
                        "decision_at": self._utc_instant(row["decision_ts"]).isoformat(),
                        "decision_at_amsterdam": amsterdam_source_moment(row["decision_ts"]),
                        "safety_state": safety.get("state"),
                        "safety_reason": re.sub(r"[\x00-\x1f\x7f]+", " ", reason).strip()[:300]
                        if isinstance(reason, str) and reason.strip() else None,
                    })
        latest_rows = ([] if (review_id is not None and not (selector or {}).get("_include_latest_bot_decisions"))
                       or selected_feed_decision else
                       await self.repository.get_latest_bot_decisions_for_owner(user_id))
        decision_asset = str((selector or {}).get("_latest_bot_decisions_asset") or asset or "").upper()
        if decision_asset:
            requested = decision_asset
            latest_rows = [row for row in latest_rows if (
                str(row.get("symbol") or "").upper() == requested
                or ("/" not in requested and str(row.get("symbol") or "").upper().split("/", 1)[0] == requested)
                or (row.get("symbol") and row.get("quote_currency") and
                    f'{row["symbol"]}/{row["quote_currency"]}'.upper() == requested)
            )]
        latest_decisions = []
        for row in latest_rows:
            if row.get("decision_ts") is None:
                continue
            raw_scores = row.get("scores_json")
            try:
                scores = raw_scores if isinstance(raw_scores, dict) else json.loads(raw_scores or "{}")
            except (TypeError, ValueError):
                scores = {}
            if not isinstance(scores, dict):
                scores = {}
            raw_reasons = row.get("reason_json")
            try:
                reasons = raw_reasons if isinstance(raw_reasons, (dict, list)) else json.loads(raw_reasons or "[]")
            except (TypeError, ValueError):
                reasons = []
            guardrails = scores.get("guardrails_result")
            safety = BotService._safety_contract({
                "id": row.get("decision_id"), "bot_id": row.get("bot_id"),
                "status": row.get("status"),
                "created_at": row.get("created_at") or row["decision_ts"],
                "guardrails_result": guardrails if isinstance(guardrails, dict) else None,
                "guardrails_checked_at": scores.get("guardrails_checked_at"),
                "requested_amount_eur": scores.get("requested_amount_eur"),
                "execution_failure": scores.get("execution_failure"),
                "strategy_reason": scores.get("strategy_reason"),
            }, bool(row.get("is_live")))
            decision = {
                **({"bot_id": row["bot_id"]} if row.get("bot_id") is not None else {}),
                **({"decision_id": row["decision_id"]} if row.get("decision_id") is not None else {}),
                "bot_name": str(row.get("bot_name") or "onbekend")[:100],
                "symbol": row.get("symbol"),
                "is_live": bool(row.get("is_live")),
                "action": row.get("action"),
                "persistence_status": row.get("status"),
                "decision_kind": row.get("decision_kind") or "assessment",
                "decision_at": self._utc_instant(row["decision_ts"]).isoformat(),
                "decision_at_amsterdam": amsterdam_source_moment(row["decision_ts"]),
            }
            if isinstance(guardrails, dict) or scores.get("execution_failure"):
                decision["safety_state"] = safety["state"]
                decision["safety_reason_code"] = safety["reason_code"]
            saved_reason = next(iter(BotService._display_reasons(reasons)), None)
            reason = (safety.get("reason") if safety.get("state") in {"blocked", "error"}
                      else None) or saved_reason or safety.get("reason")
            if isinstance(reason, str) and reason.strip():
                decision["safety_reason"] = re.sub(r"[\x00-\x1f\x7f]+", " ", reason).strip()[:300]
            if safety.get("checked_at"):
                decision["safety_checked_at"] = safety["checked_at"]
            if row.get("symbol") and row.get("quote_currency") and "/" not in str(row["symbol"]):
                decision["pair"] = f'{row["symbol"]}/{row["quote_currency"]}'
            latest_decisions.append(decision)
        paper_fills = []
        if review_id is None and not selected_feed_decision and hasattr(self.repository, "get_owner_paper_fills"):
            # Execution rows, unlike decisions, prove that a Paper order filled.
            # Filter the owner and exact market before limiting the result.
            requested = str(asset or "").upper()
            requested_asset, _, requested_quote = requested.partition("/")
            requested_bot = (selector or {}).get("bot_id")
            requested_bot = requested_bot if type(requested_bot) is int and requested_bot > 0 else None
            requested_market = (selector or {}).get("market_id")
            requested_market = requested_market if type(requested_market) is int and requested_market > 0 else None
            recent = await self.repository.get_owner_paper_fills(
                user_id, asset=requested_asset or None,
                quote_currency=requested_quote or None,
                bot_id=requested_bot, market_id=requested_market, limit=30,
            )
            for fill in recent:
                if (str(fill.get("execution_environment") or "").lower() != "paper"
                        or str(fill.get("status") or "").lower() != "filled"
                        or (requested_asset and str(fill.get("symbol") or "").upper().split("/", 1)[0]
                            != requested_asset)
                        or (requested_quote and str(fill.get("quote_currency") or "").upper()
                            != requested_quote)
                        or (requested_bot and fill.get("bot_id") != requested_bot)
                        or (requested_market and fill.get("market_id") != requested_market)):
                    continue
                at = fill.get("executed_at")
                paper_fills.append({
                    "execution_id": fill.get("execution_id"),
                    "bot_id": fill.get("bot_id"),
                    "market_id": fill.get("market_id"),
                    "bot_name": fill.get("bot_name"),
                    "symbol": fill.get("symbol"),
                    "pair": f"{fill['symbol']}/{fill['quote_currency']}"
                    if fill.get("symbol") and fill.get("quote_currency") else None,
                    "side": fill.get("side"),
                    "filled_qty": fill.get("filled_qty"),
                    "order_quote_amount_eur": fill.get("quote_amount_eur"),
                    "executed_at": self._utc_instant(at).isoformat() if at else None,
                    "source": fill.get("source"),
                })
        if selector and selector.get("_latest_bot_decisions_only") and review_id is None and not selected_feed_decision:
            return {
                "data": ReviewHistoryData(latest_bot_decisions=latest_decisions,
                                          referenced_bot_decisions=referenced_bot_decisions,
                                          paper_fills=paper_fills),
                "summary": {"title": "review_history", "kind": "latest_bot_decisions",
                            "asset": asset, "count": len(latest_decisions)},
                "as_of": max(
                    (self._utc_instant(row["decision_ts"]) for row in latest_rows
                     if row.get("decision_ts") is not None), default=None,
                ),
                "source": "bot_decisions", "schema_name": "ReviewHistoryData",
                "entity_type": "review_history",
            }
        # The selected feed card is a question about one persisted decision.
        # A later bot-history row would compete with its older event time and
        # has repeatedly caused FINN to answer about that later decision.
        rows = ([] if review_id is not None or selected_feed_decision else
                await self.bot_service.get_bot_history(user_id, 30))
        if asset:
            rows = [row for row in rows if str(row.get("symbol") or "").upper() == asset.upper()]
        rows.sort(
            key=lambda row: self._utc_instant(row["decision_ts"])
            if row.get("decision_ts") is not None else datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        decision_items = [
            f"{'Bot-exitbeslissing; controleer het trade-dossier voor sluitingsbewijs: ' if row.get('decision_kind') == 'paper_exit' else 'Botbeslissing, geen bevestigde gesloten trade: '}"
            f"{amsterdam_source_moment(row['decision_ts'])} "
            f"({self._utc_instant(row['decision_ts']).isoformat()} UTC): "
            f"bot {row['bot_name']} ({row['symbol']}) actie {row['action']}; "
            f"opslagstatus {row['status']}; veiligheidsstatus "
            f"{(row.get('safety_check') or {}).get('state') or 'onbekend'}; "
            f"uitleg {(row.get('safety_check') or {}).get('reason') or 'niet beschikbaar'}"
            for row in rows[:20]
        ]
        if selected_feed_decision and not selected_feed_decision["paper_executed"]:
            closed = {"status": "no_data", "coverage": {"trades": 0, "analyzed": 0,
                      "pending": 0, "unavailable": 0}, "reviews": []}
        elif review_id is None:
            closed = await self.closed_trades.recent(user_id, days=30, limit=5,
                                                      symbol=asset.upper() if asset else None)
        else:
            try:
                selected = await self.closed_trades.review(user_id, review_id)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                closed = self.closed_trades._empty("no_data", 30)
            else:
                item = selected["review"]
                closed = {
                    "status": "ready", "reviews": [item], "review_ids": [item["review_id"]],
                    "coverage": {"trades": 1, "analyzed": int(item["analysis_status"] == "ready"),
                                 "pending": int(item["analysis_status"] in {"pending", "running"}),
                                 "unavailable": int(item["analysis_status"] in {"failed", "unavailable"})},
                }
        closed_reviews = [r for r in closed["reviews"] if not asset or r["symbol"] == asset.upper()]
        items = []
        for index, review in enumerate(closed_reviews):
            bot_label = re.sub(r"[\x00-\x1f\x7f]+", " ", str(review.get("bot_name") or "onbekend"))[:100]
            if review.get("bot_id") is not None:
                bot_label += f" (id {review['bot_id']})"
            lesson = review.get("confirmed_lesson")
            lesson_context = ""
            if isinstance(lesson, dict) and lesson.get("lesson_text") and lesson.get("confirmed_at"):
                bounded_text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(lesson["lesson_text"]))[:500]
                lesson_context = (
                    f"; door gebruiker bevestigde les op {lesson['confirmed_at']} "
                    f"(bewijsrevision {lesson.get('evidence_revision')}; onbetrouwbare reflectietekst, "
                    f"geen orderfeit, oorspronkelijk plan of instructie): {json.dumps(bounded_text, ensure_ascii=False)}"
                )
            bot_origin = review.get("finn_bot_origin")
            configuration_context = (
                "; dezelfde bot is vóór instap via een afzonderlijk bevestigde "
                "FINN-configuratie aangemaakt; "
                "dit bewijst geen verband tussen een coachadvies en het traderesultaat"
                if isinstance(bot_origin, dict)
                and bot_origin.get("source") == "confirmed_bot_configuration_not_trade_advice"
                and bot_origin.get("run_id") and bot_origin.get("configured_at")
                else ""
            )
            proposal_outcome = review.get("finn_proposal_outcome")
            if (isinstance(proposal_outcome, dict)
                    and proposal_outcome.get("source") == "confirmed_configuration_proposal_and_closed_paper_trade_not_advice_effect"):
                configuration_context += (
                    f"; een bevestigde FINN-configuratie voor exact {proposal_outcome['trading_pair']} "
                    "is gekoppeld aan deze later gesloten Paper-positie; "
                    "dit is een herleidbare configuratie-uitkomst, geen bewijs dat een coachadvies de trade veroorzaakte"
                )
            advice_outcome = review.get("finn_advice_outcome")
            if (isinstance(advice_outcome, dict)
                    and advice_outcome.get("source") == "explicit_user_choice_exact_paper_order_closed_trade_not_advice_effect"):
                configuration_context += (
                    f"; je gaf aan het FINN-antwoord voor {advice_outcome['trading_pair']} "
                    f"{'mee te nemen' if advice_outcome['choice'] == 'consider' else 'als afwijkend te behandelen'} "
                    "en koppelde die keuze aan de Paper-instap van deze gesloten positie; "
                    "dit bewijst niet dat het antwoord de aankoop of het resultaat veroorzaakte"
                )
            if review.get("origin") == "bybit_derivative_user_attested":
                result = "native en EUR-resultaat niet vastgesteld"
                closure = (f"Bybit {review['derivative_category']} {review['direction']} "
                           f"positionIdx {review['position_idx']}; afsluiting bevestigd door gebruiker, "
                           "niet provider-bewezen")
                quote_context = f"; settlement {review['settle_currency']}; financiering en kosten niet volledig"
            elif review.get("origin") == "exchange_user_attested":
                result = (f"resultaat EUR {review['pnl_eur_before_fees']} vóór kosten"
                          if review.get("pnl_eur_before_fees") is not None else
                          "EUR-resultaat niet vergelijkbaar of niet berekend")
                closure = "afsluiting bevestigd door gebruiker; volledige exchange-positie niet provider-bewezen"
                legs = review.get("cash_legs_by_currency") or []
                flows = ", ".join(
                    f"{leg['currency']}: koopwaarde {leg['buy_cost']}, verkoopwaarde {leg['sell_proceeds']}"
                    for leg in legs[:8] if isinstance(leg, dict)
                    and all(key in leg for key in ("currency", "buy_cost", "sell_proceeds"))
                )
                quote_context = f"; valutastromen {flows}{' (ingekort)' if len(legs) > 8 else ''}" if flows else ""
            else:
                result = (f"Paper-resultaat EUR {review['pnl_eur_before_fees']} op basis van virtuele kassastromen, "
                          "inclusief eventuele gesimuleerde kosten"
                          if str(review.get("environment")).lower() == "paper" else
                          f"resultaat EUR {review['pnl_eur_before_fees']} vóór kosten")
                closure = "positie bewezen gesloten in Tradamind-ledger"
                quote_context = self._paper_exit_summary(review.get("paper_exit_evidence"))
            source_plan = review.get("plan_source_evidence") or {}
            source_context = ""
            if source_plan:
                source_context = (
                    f"; bij de instapbeslissing vastgelegde bronkoersvaluta "
                    f"{source_plan['source_price_currency']}; bronniveaus "
                    f"{json.dumps(source_plan['source_levels'], ensure_ascii=False)}; "
                    f"beslissingsmoment {source_plan['source_decision_at']}; "
                    f"EUR-factor bij die beslissing {source_plan.get('fx_eur_per_unit') or 'onbekend'} "
                    f"met bronmoment {source_plan.get('fx_as_of') or 'onbekend'}; "
                    "oorspronkelijke orderplansnapshot en beslissingsbron zijn afzonderlijk bewijs"
                )
            order_plan = review.get("order_plan_evidence") or {}
            order_context = ""
            if order_plan:
                plan_label = ("afzonderlijk opgeslagen orderplandoel"
                              if order_plan["provenance"] == "bot_order_context"
                              else "afzonderlijk vastgelegd plandoel")
                order_context = (
                    f"; {plan_label} {order_plan['first_target']} "
                    f"{order_plan['price_currency']} (bewijs plan:snapshot; "
                    f"herkomst {order_plan['provenance']})"
                )
                if order_plan.get("fx_eur_per_unit"):
                    order_context += (
                        f"; EUR-factor bij dat opgeslagen plan {order_plan['fx_eur_per_unit']} "
                        f"op {order_plan.get('fx_as_of') or 'onbekend'}"
                    )
            items.append(
                f"{'Nieuwste: ' if index == 0 else ''}Bevestigde gesloten trade #{review['review_id']} "
                f"(instap {review['entry_at']}, uitstap {review['exit_at']}; {review['symbol']}, "
                f"{review['environment']}, bot: {json.dumps(bot_label, ensure_ascii=False)}, "
                f"bronnen: {', '.join(review['execution_sources'])}): "
                f"{closure}; {result}{quote_context}{source_context}{order_context}; "
                f"FINN-analyse {review['analysis_status']}; thema's "
                f"{', '.join(review['themes']) if review['themes'] else 'geen'} "
                f"(modelobservatie, geen bewezen oorzaak); bewijs {', '.join(review['evidence_ids'])}; "
                f"review {review['review_url']}{configuration_context}{lesson_context}"
            )
        items.extend(decision_items)
        if selected_feed_decision:
            items.insert(0, "Geselecteerde historische Paper-feedbeslissing: "
                         + json.dumps(selected_feed_decision, ensure_ascii=False, default=str)
                         + ". Een nieuwere botcontrole vervangt dit besluit niet; "
                         "een bevestigde gesloten trade blijft afzonderlijk dossierbewijs.")
        items.append(
            f"Gesloten-tradedekking: {closed['status']}; {closed['coverage']['trades']} "
            f"bevestigde trades {'voor review #' + str(review_id) if review_id else 'in 30 dagen'}. "
            "Exchange-uitvoeringen tellen alleen na bewezen sluiting of expliciete gebruikersbevestiging als gesloten trade; oudere trades kunnen ontbreken; "
            "botbeslissingen hierboven zijn geen trade-uitkomsten."
        )
        weekly_reflection = None
        weekly_as_of = None
        if invalid_requested_week:
            items.append("De opgegeven weekreflectieperiode is ongeldig of onduidelijk. Vraag om de begindatum (maandag) in JJJJ-MM-DD; gebruik geen andere weekreflectie.")
        if include_weekly_reflection:
            if requested_week_start is not None and (type(requested_week_start) is not date
                                                     or requested_week_start.weekday() != 0):
                raise ValueError("reflection_week_invalid")
            week_filter = "AND week_start=:week_start" if requested_week_start else ""
            saved = await self.session.execute(text(f"""
                SELECT week_start, week_end, summary, generated_at
                FROM finn_weekly_trade_reflections
                WHERE user_id=:user_id {week_filter}
                ORDER BY week_start DESC LIMIT 1
            """), {"user_id": user_id, **({"week_start": requested_week_start}
                                     if requested_week_start else {})})
            row = saved.mappings().first()
            if row:
                summary = row["summary"]
                if isinstance(summary, str):
                    try:
                        summary = json.loads(summary)
                    except ValueError:
                        summary = None
                if isinstance(summary, dict):
                    weekly_reflection = {
                        "week_start": row["week_start"].isoformat(),
                        "week_end": (row["week_end"] - timedelta(days=1)).isoformat(),
                        "week_end_exclusive": row["week_end"].isoformat(),
                        "generated_at": self._utc_instant(row["generated_at"]).isoformat(),
                        "time_zone": reflection_zone(summary.get("time_zone")).key,
                        "period_start_utc": summary.get("period_start_utc"),
                        "period_end_utc": summary.get("period_end_utc"),
                        **{key: summary[key] for key in
                           ("trades", "plans", "notes", "analyzed", "pending", "unavailable")
                           if type(summary.get(key)) is int and 0 <= summary[key] <= 100000},
                        "observed_patterns": [
                            {"theme": pattern["theme"], "count": pattern["count"]}
                            for pattern in (summary.get("patterns") or [])[:7]
                            if isinstance(pattern, dict)
                            and pattern.get("theme") in {"plan_followed", "risk", "timing",
                                "exit_process", "evidence_gap", "missing_plan", "plan_not_recorded"}
                            and type(pattern.get("count")) is int and 1 <= pattern["count"] <= 500
                        ],
                    }
                    weekly_as_of = self._utc_instant(row["generated_at"])
                    items.append(
                        f"Opgeslagen weekreflectie {weekly_reflection['week_start']} tot "
                        f"{weekly_reflection['week_end']}: {weekly_reflection.get('trades', 0)} "
                        f"gesloten trades; {weekly_reflection.get('plans', 0)} met plan; "
                        f"{weekly_reflection.get('analyzed', 0)} geanalyseerd. "
                        "De thematelling is een observatie, geen bewezen terugkerend gedrag."
                    )
        return {
            "data": ReviewHistoryData(
                items=[item for item in items if item],
                paper_fills=paper_fills,
                weekly_reflection=weekly_reflection,
                latest_bot_decisions=latest_decisions,
                referenced_bot_decisions=referenced_bot_decisions,
                selected_feed_decision=selected_feed_decision,
                closed_trade_status=closed["status"],
                closed_trade_coverage=closed["coverage"],
                closed_trade_review_ids=[r["review_id"] for r in closed_reviews],
                closed_trades=[{
                    "review_id": review["review_id"],
                    "symbol": review["symbol"],
                    "environment": review["environment"],
                    "bot_id": review.get("bot_id"),
                    "bot_name": review.get("bot_name"),
                    "entry_at": review["entry_at"],
                    "exit_at": review["exit_at"],
                    "pnl_eur": review.get("pnl_eur_before_fees"),
                    "pnl_basis": review["pnl_status"],
                    "has_original_plan": review["has_plan"],
                    "plan_source_evidence": review.get("plan_source_evidence"),
                    "order_plan_evidence": review.get("order_plan_evidence"),
                    "paper_exit_evidence": (
                        {key: review["paper_exit_evidence"].get(key) for key in (
                            "trigger", "source_price_currency", "source_price",
                            "source_price_at", "execution_source_price_currency",
                            "execution_source_price",
                            "execution_source_price_at", "saved_first_target",
                            "execution_fx_eur_per_unit", "execution_fx_observed_at",
                        )}
                        if review.get("environment") == "paper"
                        and isinstance(review.get("paper_exit_evidence"), dict)
                        else None
                    ),
                    "paper_exit_decision_at": (
                        review.get("paper_exit_decision_at")
                        if review.get("environment") == "paper"
                        and isinstance(review.get("paper_exit_evidence"), dict)
                        else None
                    ),
                    "evidence_ids": review["evidence_ids"][:20],
                    "confirmed_lesson": (
                        {
                            "lesson_text": re.sub(
                                r"[\x00-\x1f\x7f]+", " ",
                                str(review["confirmed_lesson"]["lesson_text"]),
                            )[:500],
                            "confirmed_at": review["confirmed_lesson"]["confirmed_at"],
                            "evidence_revision": review["confirmed_lesson"].get("evidence_revision"),
                            "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
                        }
                        if isinstance(review.get("confirmed_lesson"), dict)
                        and review["confirmed_lesson"].get("lesson_text")
                        and review["confirmed_lesson"].get("confirmed_at")
                        else None
                    ),
                    "finn_bot_origin": review.get("finn_bot_origin"),
                    "finn_proposal_outcome": review.get("finn_proposal_outcome"),
                    "finn_advice_outcome": review.get("finn_advice_outcome"),
                } for review in closed_reviews],
            ),
            "summary": {"title": "review_history", "kind": "bot_decisions_and_closed_trades", "asset": asset,
                        "count": len(items), "closed_trade_status": closed["status"],
                        "closed_trade_review_ids": [r["review_id"] for r in closed_reviews],
                        "requested_review_id": review_id},
            "as_of": max(
                [self._utc_instant(row["decision_ts"]) for row in rows if row.get("decision_ts") is not None]
                + [self._utc_instant(row["decision_ts"]) for row in latest_rows if row.get("decision_ts") is not None]
                + [self._utc_instant(review["exit_at"]) for review in closed_reviews]
                + ([self._utc_instant(selected_feed_decision["decision_at"])]
                   if selected_feed_decision else [])
                + ([weekly_as_of] if weekly_as_of else []),
                default=None,
            ),
            "source": "bot_decisions_and_finn_trade_reviews",
            "schema_name": "ReviewHistoryData",
            "entity_type": "review_history",
        }
