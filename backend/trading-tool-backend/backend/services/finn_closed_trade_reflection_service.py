"""Owner-scoped, read-only evidence contract for FINN's closed-trade coaching."""

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from backend.services.finn_trade_review_rollout import trade_review_enabled, require_trade_review_access


THEMES = {"plan_followed", "risk", "timing", "exit_process", "evidence_gap"}
REVIEW_PATH = "/report?trade_review_id={review_id}"


class FinnClosedTradeReflectionService:
    def __init__(self, session):
        self.session = session

    async def _available(self) -> bool:
        result = await self.session.execute(text("SELECT to_regclass('public.finn_trade_reviews')"))
        return result.scalar_one_or_none() is not None

    async def recent(self, user_id: int, *, days: int = 7, limit: int = 10,
                     symbol: str | None = None) -> dict[str, Any]:
        if not 1 <= days <= 30 or not 1 <= limit <= 20:
            raise ValueError("Invalid trade-reflection window")
        if not trade_review_enabled(user_id):
            return self._empty("disabled", days)
        if not await self._available():
            return self._empty("migration_unavailable", days)
        symbol = symbol.upper() if symbol else None
        totals = await self.session.execute(text("""
            SELECT COUNT(*) AS trades,
                   COUNT(*) FILTER (WHERE analysis_status='ready') AS analyzed,
                   COUNT(*) FILTER (WHERE analysis_status='pending' OR analysis_status='running') AS pending,
                   COUNT(*) FILTER (WHERE analysis_status IN ('failed','unavailable')) AS unavailable
            FROM finn_trade_reviews
            WHERE user_id=:user_id AND exit_at >= NOW() - (:days * INTERVAL '1 day')
              AND (CAST(:symbol AS TEXT) IS NULL OR symbol=:symbol)
        """), {"user_id": user_id, "days": days, "symbol": symbol})
        coverage = dict(totals.fetchone()._mapping)
        rows = await self.session.execute(text("""
            SELECT id, bot_id,
                   (SELECT b.name FROM bot_configs b WHERE b.id=r.bot_id AND b.user_id=r.user_id) AS bot_name,
                   symbol, execution_environment, execution_sources, entry_at, exit_at,
                   origin, closure_basis, pnl_status, cash_legs_by_currency,
                   derivative_category, position_idx, direction, settle_currency,
                   native_pnl_status,
                   pnl_eur_before_fees, plan_snapshot, plan_provenance,
                   analysis_status, analysis_json, candles_status,
                   (SELECT d.scores_json FROM bot_ledger l
                    JOIN bot_decisions d ON d.id=l.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.closing_ledger_id AND l.user_id=r.user_id
                      AND d.decision_kind='paper_exit') AS paper_exit_evidence,
                   (SELECT d.decision_ts FROM bot_ledger l
                    JOIN bot_decisions d ON d.id=l.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.closing_ledger_id AND l.user_id=r.user_id
                      AND d.decision_kind='paper_exit') AS paper_exit_decision_at,
                   (SELECT jsonb_build_object('order_id',o.id,'decision_id',d.id,
                               'decision_at',d.decision_ts,
                               'trade_plan',d.scores_json->'trade_plan')
                    FROM bot_ledger l
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    JOIN bot_decisions d ON d.id=o.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                   ) AS entry_decision_evidence,
                   (SELECT jsonb_build_object(
                        'lesson_text',l.lesson_text,'confirmed_at',l.confirmed_at,
                        'evidence_revision',l.evidence_revision)
                    FROM finn_trade_review_lessons l
                    WHERE l.user_id=:user_id AND l.review_id=r.id
                      AND l.status='active' AND l.evidence_revision=r.input_revision
                   ) AS confirmed_lesson,
                   (SELECT jsonb_build_object('run_id',e.run_id,'completed_at',e.completed_at)
                    FROM finn_v2_executions e
                    WHERE e.user_id=r.user_id AND e.operation_type='create_bot'
                      AND e.status='succeeded' AND e.completed_at <= r.entry_at
                      AND e.result_json->>'id'=r.bot_id::text
                      AND e.result_json->>'is_live'='false'
                      AND EXISTS (SELECT 1 FROM finn_v2_confirmations c
                                  WHERE c.user_id=e.user_id AND c.proposal_id=e.proposal_id
                                    AND c.confirmed=TRUE)
                    ORDER BY e.completed_at DESC, e.id DESC LIMIT 1
                   ) AS finn_bot_origin,
                   (SELECT jsonb_build_object(
                        'proposal_id',p.id,'run_id',p.run_id,
                        'executed_at',e.completed_at,
                        'trading_pair',tm.asset_symbol || '/' || tm.quote_currency)
                    FROM bot_ledger l
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    JOIN trading_markets tm ON tm.id=o.market_id
                    JOIN finn_v2_executions e ON e.user_id=r.user_id
                       AND e.operation_type='create_bot' AND e.status='succeeded'
                       AND e.result_json->>'id'=r.bot_id::text
                       AND e.result_json->>'is_live'='false'
                       AND e.result_json->'bot'->>'market_id'=o.market_id::text
                       AND e.result_json->'bot'->>'trading_pair'=tm.asset_symbol || '/' || tm.quote_currency
                    JOIN finn_v2_proposals p ON p.id=e.proposal_id AND p.user_id=r.user_id
                       AND p.run_id=e.run_id AND p.operation_type='create_bot'
                    JOIN finn_v2_confirmations c ON c.proposal_id=p.id AND c.user_id=r.user_id
                       AND c.confirmed=TRUE
                    JOIN finn_v2_runs fr ON fr.id=p.run_id AND fr.user_id=r.user_id
                       AND fr.status='completed' AND fr.interaction_mode='CREATE_PROPOSAL'
                       AND fr.response_json->>'proposal_id'=p.id
                       AND fr.response_json->>'confirmation_required'='true'
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                      AND l.bot_id=r.bot_id AND o.bot_id=r.bot_id
                      AND r.execution_environment='paper' AND tm.asset_symbol=r.symbol
                      AND fr.completed_at <= e.completed_at AND p.created_at <= c.created_at
                      AND c.created_at <= e.completed_at
                      AND e.completed_at <= r.entry_at AND r.entry_at < r.exit_at
                    ORDER BY e.completed_at DESC, c.created_at DESC LIMIT 1
                   ) AS finn_proposal_outcome,
                   (SELECT jsonb_build_object(
                        'decision_id',d.id,'source_run_id',d.source_run_id,
                        'choice',d.choice,'decided_at',d.decided_at,
                        'trading_pair',d.trading_pair)
                    FROM bot_ledger l
                    JOIN finn_advice_trade_links x ON x.user_id=l.user_id AND x.order_id=l.order_id
                    JOIN finn_advice_decisions d ON d.user_id=x.user_id AND d.id=x.decision_id
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                      AND l.bot_id=r.bot_id AND o.bot_id=r.bot_id
                      AND r.execution_environment='paper' AND o.market_id=d.market_id
                      AND d.choice IN ('consider','depart')
                      AND d.decided_at <= r.entry_at AND r.entry_at < r.exit_at
                   ) AS finn_advice_outcome,
                   EXISTS (SELECT 1 FROM finn_trade_review_screenshots s
                           WHERE s.user_id=:user_id AND s.review_id=r.id) AS has_screenshot,
                   fills
            FROM finn_trade_reviews r
            WHERE user_id=:user_id AND exit_at >= NOW() - (:days * INTERVAL '1 day')
              AND (CAST(:symbol AS TEXT) IS NULL OR r.symbol=:symbol)
            ORDER BY exit_at DESC, id DESC LIMIT :limit
        """), {"user_id": user_id, "days": days, "limit": limit, "symbol": symbol})
        reviews = []
        themes: dict[str, set[int]] = defaultdict(set)
        for row in rows.fetchall():
            item = self._safe_row(dict(row._mapping))
            reviews.append(item)
            for theme in item["themes"]:
                themes[theme].add(item["review_id"])
        return {
            "contract": "closed_trade_reflection.v1", "action_class": "prepare_only",
            "allowed_side_effects": [], "status": "ready" if coverage["trades"] else "no_data",
            "time_window_days": days, "coverage": coverage,
            "reviews": reviews, "review_ids": [r["review_id"] for r in reviews],
            "patterns": [{"theme": theme, "review_ids": sorted(ids), "count": len(ids)}
                         for theme, ids in sorted(themes.items(), key=lambda item: (-len(item[1]), item[0]))],
            "patterns_limited_to_recent": coverage["trades"] > limit,
            "legacy_notice": "Tradamind-posities komen na bewezen sluiting in beeld. Exchange-reviews met een onvolledige positiebasis verschijnen alleen na expliciete gebruikersbevestiging; oudere of ongekoppelde uitvoeringen kunnen ontbreken.",
        }

    async def review(self, user_id: int, review_id: int) -> dict[str, Any]:
        require_trade_review_access(user_id)
        if not await self._available():
            raise HTTPException(503, "Trade-reflecties nog niet beschikbaar")
        result = await self.session.execute(text("""
            SELECT id, bot_id,
                   (SELECT b.name FROM bot_configs b WHERE b.id=r.bot_id AND b.user_id=r.user_id) AS bot_name,
                   symbol, execution_environment, execution_sources, entry_at, exit_at,
                   origin, closure_basis, pnl_status, cash_legs_by_currency,
                   derivative_category, position_idx, direction, settle_currency,
                   native_pnl_status,
                   pnl_eur_before_fees, plan_snapshot, plan_provenance,
                   analysis_status, analysis_json, candles_status,
                   (SELECT d.scores_json FROM bot_ledger l
                    JOIN bot_decisions d ON d.id=l.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.closing_ledger_id AND l.user_id=r.user_id
                      AND d.decision_kind='paper_exit') AS paper_exit_evidence,
                   (SELECT d.decision_ts FROM bot_ledger l
                    JOIN bot_decisions d ON d.id=l.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.closing_ledger_id AND l.user_id=r.user_id
                      AND d.decision_kind='paper_exit') AS paper_exit_decision_at,
                   (SELECT jsonb_build_object('order_id',o.id,'decision_id',d.id,
                               'decision_at',d.decision_ts,
                               'trade_plan',d.scores_json->'trade_plan')
                    FROM bot_ledger l
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    JOIN bot_decisions d ON d.id=o.decision_id AND d.user_id=l.user_id
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                   ) AS entry_decision_evidence,
                   (SELECT jsonb_build_object(
                        'lesson_text',l.lesson_text,'confirmed_at',l.confirmed_at,
                        'evidence_revision',l.evidence_revision)
                    FROM finn_trade_review_lessons l
                    WHERE l.user_id=:user_id AND l.review_id=r.id
                      AND l.status='active' AND l.evidence_revision=r.input_revision
                   ) AS confirmed_lesson,
                   (SELECT jsonb_build_object('run_id',e.run_id,'completed_at',e.completed_at)
                    FROM finn_v2_executions e
                    WHERE e.user_id=r.user_id AND e.operation_type='create_bot'
                      AND e.status='succeeded' AND e.completed_at <= r.entry_at
                      AND e.result_json->>'id'=r.bot_id::text
                      AND e.result_json->>'is_live'='false'
                      AND EXISTS (SELECT 1 FROM finn_v2_confirmations c
                                  WHERE c.user_id=e.user_id AND c.proposal_id=e.proposal_id
                                    AND c.confirmed=TRUE)
                    ORDER BY e.completed_at DESC, e.id DESC LIMIT 1
                   ) AS finn_bot_origin,
                   (SELECT jsonb_build_object(
                        'proposal_id',p.id,'run_id',p.run_id,
                        'executed_at',e.completed_at,
                        'trading_pair',tm.asset_symbol || '/' || tm.quote_currency)
                    FROM bot_ledger l
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    JOIN trading_markets tm ON tm.id=o.market_id
                    JOIN finn_v2_executions e ON e.user_id=r.user_id
                       AND e.operation_type='create_bot' AND e.status='succeeded'
                       AND e.result_json->>'id'=r.bot_id::text
                       AND e.result_json->>'is_live'='false'
                       AND e.result_json->'bot'->>'market_id'=o.market_id::text
                       AND e.result_json->'bot'->>'trading_pair'=tm.asset_symbol || '/' || tm.quote_currency
                    JOIN finn_v2_proposals p ON p.id=e.proposal_id AND p.user_id=r.user_id
                       AND p.run_id=e.run_id AND p.operation_type='create_bot'
                    JOIN finn_v2_confirmations c ON c.proposal_id=p.id AND c.user_id=r.user_id
                       AND c.confirmed=TRUE
                    JOIN finn_v2_runs fr ON fr.id=p.run_id AND fr.user_id=r.user_id
                       AND fr.status='completed' AND fr.interaction_mode='CREATE_PROPOSAL'
                       AND fr.response_json->>'proposal_id'=p.id
                       AND fr.response_json->>'confirmation_required'='true'
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                      AND l.bot_id=r.bot_id AND o.bot_id=r.bot_id
                      AND r.execution_environment='paper' AND tm.asset_symbol=r.symbol
                      AND fr.completed_at <= e.completed_at AND p.created_at <= c.created_at
                      AND c.created_at <= e.completed_at
                      AND e.completed_at <= r.entry_at AND r.entry_at < r.exit_at
                    ORDER BY e.completed_at DESC, c.created_at DESC LIMIT 1
                   ) AS finn_proposal_outcome,
                   (SELECT jsonb_build_object(
                        'decision_id',d.id,'source_run_id',d.source_run_id,
                        'choice',d.choice,'decided_at',d.decided_at,
                        'trading_pair',d.trading_pair)
                    FROM bot_ledger l
                    JOIN finn_advice_trade_links x ON x.user_id=l.user_id AND x.order_id=l.order_id
                    JOIN finn_advice_decisions d ON d.user_id=x.user_id AND d.id=x.decision_id
                    JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
                    WHERE l.id=r.opening_ledger_id AND l.user_id=r.user_id
                      AND l.bot_id=r.bot_id AND o.bot_id=r.bot_id
                      AND r.execution_environment='paper' AND o.market_id=d.market_id
                      AND d.choice IN ('consider','depart')
                      AND d.decided_at <= r.entry_at AND r.entry_at < r.exit_at
                   ) AS finn_advice_outcome,
                   EXISTS (SELECT 1 FROM finn_trade_review_screenshots s
                           WHERE s.user_id=:user_id AND s.review_id=r.id) AS has_screenshot,
                   fills
            FROM finn_trade_reviews r WHERE r.user_id=:user_id AND r.id=:review_id
        """), {"user_id": user_id, "review_id": review_id})
        row = result.fetchone()
        if row is None:
            raise HTTPException(404, "Trade-reflectie niet gevonden")
        item = self._safe_row(dict(row._mapping))
        return {
            "contract": "closed_trade_reflection.v1", "action_class": "prepare_only",
            "allowed_side_effects": [], "status": item["analysis_status"],
            "review": item, "legacy_notice": "Exchange-sluiting op basis van gebruikersbevestiging blijft onderscheiden van een door de administratie bewezen gesloten positie.",
        }

    @staticmethod
    def _order_plan_evidence(snapshot: Any, provenance: Any,
                             entry_at: datetime | None = None,
                             source_plan: Any = None) -> dict | None:
        """Expose only recorded price fields, never arbitrary plan JSON text."""
        if not isinstance(snapshot, dict) or not isinstance(provenance, dict):
            return None
        currency = snapshot.get("price_currency")
        if (currency is None and provenance.get("source") == "bot_order_context"
                and isinstance(source_plan, dict)
                and source_plan.get("source_evidence") == "linked_entry_decision"
                and source_plan.get("order_plan_price_currency") in {"EUR", "USD", "USDT"}):
            currency = source_plan["order_plan_price_currency"]
        targets = snapshot.get("targets")
        if currency not in {"EUR", "USD", "USDT"} or not isinstance(targets, list) or not targets:
            return None
        first = targets[0]
        if not isinstance(first, dict):
            return None

        def positive(value: Any) -> str | None:
            if isinstance(value, bool):
                return None
            raw = str(value)
            if len(raw) > 64:
                return None
            try:
                number = Decimal(raw)
            except (InvalidOperation, TypeError, ValueError):
                return None
            if (not number.is_finite() or number <= 0 or len(number.as_tuple().digits) > 30
                    or not -30 <= number.adjusted() <= 30):
                return None
            rendered = str(number)
            return rendered if len(rendered) <= 64 else None

        first_target = positive(first.get("price"))
        if first_target is None:
            return None
        source = provenance.get("source")
        evidence = {
            "price_currency": currency,
            "first_target": first_target,
            "provenance": source if source in {"bot_order_context", "linked_plan_at_manual_entry"}
                          else "recorded_plan",
        }
        fx = positive(snapshot.get("fx_eur_per_unit"))
        fx_at = snapshot.get("fx_as_of")
        parsed_fx_at = None
        if isinstance(fx_at, str) and len(fx_at) <= 40:
            try:
                parsed_fx_at = datetime.fromisoformat(fx_at)
            except ValueError:
                pass
        if parsed_fx_at is not None and isinstance(entry_at, datetime):
            source_time = parsed_fx_at.replace(tzinfo=timezone.utc) if parsed_fx_at.tzinfo is None else parsed_fx_at
            entry_time = entry_at.replace(tzinfo=timezone.utc) if entry_at.tzinfo is None else entry_at
            if source_time > entry_time:
                fx = None
                parsed_fx_at = None
        if fx is not None:
            evidence["fx_eur_per_unit"] = fx
        if fx is not None and parsed_fx_at is not None:
            evidence["fx_as_of"] = parsed_fx_at.isoformat()
        return evidence

    @staticmethod
    def _safe_row(row: dict) -> dict:
        from backend.services.bot_service import _paper_exit_evidence
        from backend.services.finn_trade_review_service import attach_entry_decision_plan_evidence
        row = attach_entry_decision_plan_evidence(row)
        analysis = row.get("analysis_json") or {}
        observations = analysis.get("observations") if isinstance(analysis, dict) else []
        themes = sorted({str(item.get("theme")) for item in observations or []
                         if isinstance(item, dict) and item.get("theme") in THEMES})
        fills = row.get("fills") or []
        sampled_fills = fills[:10] + fills[-10:] if len(fills) > 20 else fills
        derivative = row.get("origin") == "bybit_derivative_user_attested"
        exchange = row.get("origin") == "exchange_user_attested"
        has_proven_plan = bool(row.get("plan_snapshot") and row.get("plan_provenance"))
        lesson = row.get("confirmed_lesson")
        confirmed_lesson = None
        if isinstance(lesson, dict) and isinstance(lesson.get("lesson_text"), str) and lesson.get("confirmed_at"):
            confirmed_lesson = {
                "lesson_text": lesson["lesson_text"][:500],
                "confirmed_at": str(lesson["confirmed_at"]),
                "evidence_revision": lesson.get("evidence_revision"),
                "source": "user_confirmed_reflection_not_trade_fact_or_original_plan",
            }
        evidence_ids = ([f"derivative_exec:{item['derivative_execution_id']}:{item['role']}"
                         for item in sampled_fills if isinstance(item, dict)
                         and isinstance(item.get("derivative_execution_id"), int)
                         and item.get("role") in {"open", "close"}]
                        if derivative else
                        [f"exchange_fill:{item['exchange_fill_id']}" for item in sampled_fills
                         if isinstance(item, dict) and isinstance(item.get("exchange_fill_id"), int)]
                        if exchange else
                        [f"fill:{item['ledger_id']}" for item in sampled_fills
                         if isinstance(item, dict) and isinstance(item.get("ledger_id"), int)])
        if exchange or derivative:
            evidence_ids.append("closure:user-confirmed")
        if has_proven_plan:
            evidence_ids.append("plan:snapshot")
            if row.get("entry_decision_source_plan"):
                evidence_ids.append("entry_decision:source_plan")
        paper_exit = (_paper_exit_evidence("paper_exit", row.get("paper_exit_evidence"))
                      if str(row.get("execution_environment") or "").lower() == "paper"
                      else None)
        if (paper_exit and isinstance(paper_exit.get("trigger"), str)
                and paper_exit["trigger"] in {"stop_loss", "first_target"}):
            evidence_ids.append("paper_exit:decision")
        if row.get("candles_status") == "ready":
            evidence_ids.append("chart:binance-eur")
        if row.get("has_screenshot"):
            evidence_ids.append("screenshot:user-upload")
        finn_origin = row.get("finn_bot_origin")
        if not (isinstance(finn_origin, dict)
                and isinstance(finn_origin.get("run_id"), str)
                and isinstance(finn_origin.get("completed_at"), (str, datetime))):
            finn_origin = None
        if finn_origin:
            evidence_ids.append("finn:confirmed_bot_configuration")
        # A confirmation row's created_at is token issuance, not the user's
        # decision time. Expose only the confirmed flag proven by the query;
        # do not invent advice causality or a confirmation timestamp.
        proposal_outcome = row.get("finn_proposal_outcome")
        if not (isinstance(proposal_outcome, dict)
                and all(isinstance(proposal_outcome.get(key), str) and proposal_outcome[key]
                        for key in ("proposal_id", "run_id", "trading_pair"))
                and all(isinstance(proposal_outcome.get(key), (str, datetime))
                        for key in ("executed_at",))
                and re.fullmatch(r"[A-Z0-9._-]{2,20}/[A-Z]{2,12}",
                                 proposal_outcome["trading_pair"])
                and proposal_outcome["trading_pair"].split("/", 1)[0] == str(row.get("symbol") or "").upper()
                and str(row.get("execution_environment") or "").lower() == "paper"):
            proposal_outcome = None
        if proposal_outcome:
            evidence_ids.append("finn:confirmed_proposal_outcome")
        advice_outcome = row.get("finn_advice_outcome")
        if not (isinstance(advice_outcome, dict)
                and all(isinstance(advice_outcome.get(key), str) and advice_outcome[key]
                        for key in ("decision_id", "source_run_id", "choice", "trading_pair"))
                and advice_outcome["choice"] in {"consider", "depart"}
                and isinstance(advice_outcome.get("decided_at"), (str, datetime))
                and re.fullmatch(r"[A-Z0-9._-]{2,20}/[A-Z]{2,12}",
                                 advice_outcome["trading_pair"])
                and advice_outcome["trading_pair"].split("/", 1)[0] == str(row.get("symbol") or "").upper()
                and str(row.get("execution_environment") or "").lower() == "paper"):
            advice_outcome = None
        if advice_outcome:
            evidence_ids.append("finn:explicit_advice_decision_and_paper_order")
        return {
            "review_id": int(row["id"]), "review_url": REVIEW_PATH.format(review_id=int(row["id"])),
            "symbol": re.sub(r"[^A-Z0-9._-]", "", str(row["symbol"]).upper())[:24],
            "environment": row["execution_environment"],
            "bot_id": row.get("bot_id"),
            "bot_name": row.get("bot_name"),
            "origin": row.get("origin") or "bot_position",
            "closure_basis": row.get("closure_basis") or "ledger_flat",
            "closure_label": "Afsluiting bevestigd door gebruiker" if exchange or derivative else "Afgesloten positie",
            "pnl_status": ("paper_cash_flow_including_simulated_costs"
                           if str(row.get("execution_environment")).lower() == "paper"
                           else row.get("pnl_status") or "before_fees_eur"),
            "cash_legs_by_currency": row.get("cash_legs_by_currency") if exchange else None,
            "derivative_category": row.get("derivative_category") if derivative else None,
            "position_idx": row.get("position_idx") if derivative else None,
            "direction": row.get("direction") if derivative else None,
            "settle_currency": row.get("settle_currency") if derivative else None,
            "native_pnl_status": row.get("native_pnl_status") if derivative else None,
            "execution_sources": row.get("execution_sources") or [],
            "paper_exit_evidence": paper_exit,
            "paper_exit_decision_at": (
                row["paper_exit_decision_at"].replace(
                    tzinfo=row["paper_exit_decision_at"].tzinfo or timezone.utc,
                ).astimezone(timezone.utc).isoformat()
                if paper_exit and isinstance(row.get("paper_exit_decision_at"), datetime)
                else None
            ),
            "entry_at": row["entry_at"].isoformat(), "exit_at": row["exit_at"].isoformat(),
            "pnl_eur_before_fees": str(row["pnl_eur_before_fees"]) if row.get("pnl_eur_before_fees") is not None else None,
            "has_plan": has_proven_plan,
            "plan_source_evidence": row.get("entry_decision_source_plan") if has_proven_plan else None,
            "order_plan_evidence": FinnClosedTradeReflectionService._order_plan_evidence(
                row.get("plan_snapshot"), row.get("plan_provenance"), row.get("entry_at"),
                row.get("entry_decision_source_plan"))
                if has_proven_plan else None,
            "confirmed_lesson": confirmed_lesson,
            "finn_bot_origin": ({
                "run_id": finn_origin["run_id"],
                "configured_at": str(finn_origin["completed_at"]),
                "source": "confirmed_bot_configuration_not_trade_advice",
            } if finn_origin else None),
            "finn_proposal_outcome": ({
                "proposal_id": proposal_outcome["proposal_id"],
                "run_id": proposal_outcome["run_id"],
                "executed_at": str(proposal_outcome["executed_at"]),
                "trading_pair": proposal_outcome["trading_pair"],
                "source": "confirmed_configuration_proposal_and_closed_paper_trade_not_advice_effect",
            } if proposal_outcome else None),
            "finn_advice_outcome": ({
                "decision_id": advice_outcome["decision_id"],
                "source_run_id": advice_outcome["source_run_id"],
                "choice": advice_outcome["choice"],
                "decided_at": str(advice_outcome["decided_at"]),
                "trading_pair": advice_outcome["trading_pair"],
                "source": "explicit_user_choice_exact_paper_order_closed_trade_not_advice_effect",
            } if advice_outcome else None),
            "analysis_status": str(row["analysis_status"]),
            "chart_status": str(row["candles_status"]),
            "has_screenshot": bool(row.get("has_screenshot")),
            "evidence_ids": evidence_ids, "themes": themes,
            "evidence_truncated": len(fills) > 20,
            "interpretation_status": "model_assessment" if row["analysis_status"] == "ready" else "no_model_assessment",
        }

    @staticmethod
    def _empty(status: str, days: int) -> dict[str, Any]:
        return {
            "contract": "closed_trade_reflection.v1", "action_class": "prepare_only",
            "allowed_side_effects": [], "status": status, "time_window_days": days,
            "coverage": {"trades": 0, "analyzed": 0, "pending": 0, "unavailable": 0},
            "reviews": [], "review_ids": [], "patterns": [],
            "patterns_limited_to_recent": False,
            "legacy_notice": "Tradamind-posities komen na bewezen sluiting in beeld. Exchange-reviews met een onvolledige positiebasis verschijnen alleen na expliciete gebruikersbevestiging; oudere of ongekoppelde uitvoeringen kunnen ontbreken.",
        }
