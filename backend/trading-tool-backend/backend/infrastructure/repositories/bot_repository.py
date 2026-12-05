from typing import List, Dict, Optional, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import bindparam, text
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

from backend.services.platform_metrics import increment_execution_safety_counter
from backend.infrastructure.repositories.market_data_repository import MarketDataRepository

class BotRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def lock_bot_config(self, user_id: int, bot_id: int) -> None:
        await self.session.execute(text("""
            SELECT id FROM bot_configs WHERE user_id=:user_id AND id=:bot_id FOR UPDATE
        """), {"user_id": user_id, "bot_id": bot_id})

    async def lock_manual_paper_setup(self, user_id: int, setup_id: int, symbol: str,
                                      market_id: int | None) -> None:
        """Keep the scored setup and today's score stable until the fill commits."""
        await self.session.execute(text("""
            SELECT id FROM setups WHERE user_id=:user_id AND id=:setup_id FOR SHARE
        """), {"user_id": user_id, "setup_id": setup_id})
        await self.session.execute(text("""
            SELECT id FROM daily_scores
            WHERE user_id=:user_id AND symbol=:symbol AND report_date=CURRENT_DATE
              AND market_id IS NOT DISTINCT FROM :market_id
            FOR SHARE
        """), {"user_id": user_id, "symbol": symbol, "market_id": market_id})

    async def has_execution_history(self, user_id: int, bot_id: int) -> bool:
        result = await self.session.execute(text("""
            SELECT 1 WHERE EXISTS (
                SELECT 1 FROM bot_orders WHERE user_id=:user_id AND bot_id=:bot_id
            ) OR EXISTS (
                SELECT 1 FROM bot_ledger WHERE user_id=:user_id AND bot_id=:bot_id
            ) OR EXISTS (
                SELECT 1 FROM bot_portfolios WHERE user_id=:user_id AND bot_id=:bot_id
                  AND (cash_eur <> 0 OR position_qty <> 0 OR invested_eur <> 0
                       OR realized_pnl_eur <> 0)
            )
        """), {"user_id": user_id, "bot_id": bot_id})
        return result.fetchone() is not None

    async def check_table_exists(self, table_name: str) -> bool:
        query = text("""
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema='public' AND table_name=:table_name
        """)
        result = await self.session.execute(query, {"table_name": table_name})
        return result.fetchone() is not None

    async def check_column_exists(self, table_name: str, column_name: str) -> bool:
        query = text("""
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema='public'
              AND table_name=:table_name
              AND column_name=:column_name
        """)
        result = await self.session.execute(
            query,
            {"table_name": table_name, "column_name": column_name},
        )
        return result.fetchone() is not None

    async def get_bot_configs(self, user_id: int) -> List[dict]:
        has_base_currency = await self.check_column_exists("bot_configs", "base_currency")
        base_currency_select = "b.base_currency" if has_base_currency else "'EUR' AS base_currency"
        query = text("""
            SELECT
              b.id, b.name, b.is_active, b.is_live, b.mode, b.cadence, b.risk_profile,
              b.budget_total_eur, b.paper_initial_cash_eur, b.budget_daily_limit_eur, b.budget_min_order_eur,
              b.budget_max_order_eur, b.max_asset_exposure_pct, """ + base_currency_select + """, b.last_run,
              COALESCE(s.symbol, s.data->>'symbol', st.symbol) AS symbol, b.market_id,
              tm.quote_currency, tm.provider_symbol, tm.tradingview_symbol,
              b.created_at, b.updated_at,
              s.id AS strategy_id, s.name AS strategy_name, s.setup_type AS setup_type,
              s.execution_mode, s.base_amount, s.decision_curve,
              s.data->>'dca_amount_semantics' AS dca_amount_semantics,
              st.id AS setup_id, st.name AS setup_name, st.symbol AS setup_symbol,
              COALESCE(s.timeframe, s.data->>'timeframe', st.timeframe) AS timeframe,
              st.timeframe AS setup_timeframe,
              st.dca_frequency, st.dca_trigger_mode, st.dca_day, st.dca_month_day
            FROM bot_configs b
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st    ON st.id = s.setup_id AND st.user_id = b.user_id
            LEFT JOIN trading_markets tm ON tm.id = b.market_id
            WHERE b.user_id = :user_id
            ORDER BY b.id ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_bot_config(self, user_id: int, bot_id: int) -> Optional[dict]:
        has_base_currency = await self.check_column_exists("bot_configs", "base_currency")
        base_currency_select = "b.base_currency" if has_base_currency else "'EUR' AS base_currency"
        query = text("""
            SELECT
              b.id, b.name, b.is_active, b.is_live, b.mode, b.cadence, b.risk_profile,
              b.budget_total_eur, b.paper_initial_cash_eur, b.budget_daily_limit_eur, b.budget_min_order_eur,
              b.budget_max_order_eur, b.max_asset_exposure_pct, """ + base_currency_select + """, b.last_run,
              COALESCE(s.symbol, s.data->>'symbol', st.symbol) AS symbol, b.market_id,
              tm.quote_currency, tm.provider_symbol, tm.tradingview_symbol,
              b.created_at, b.updated_at,
              s.id AS strategy_id, s.name AS strategy_name, s.setup_type AS setup_type,
              s.execution_mode, s.base_amount, s.decision_curve,
              s.data->>'dca_amount_semantics' AS dca_amount_semantics,
              st.id AS setup_id, st.name AS setup_name, st.symbol AS setup_symbol,
              COALESCE(s.timeframe, s.data->>'timeframe', st.timeframe) AS timeframe,
              st.timeframe AS setup_timeframe,
              st.dca_frequency, st.dca_trigger_mode, st.dca_day, st.dca_month_day
            FROM bot_configs b
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st    ON st.id = s.setup_id AND st.user_id = b.user_id
            LEFT JOIN trading_markets tm ON tm.id = b.market_id
            WHERE b.user_id = :user_id AND b.id = :bot_id
            LIMIT 1
        """)
        result = await self.session.execute(query, {"user_id": user_id, "bot_id": bot_id})
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def record_paper_assessment(
        self, user_id: int, bot_id: int, decision_date: date,
        outcome: str, trace_id: str | None,
    ) -> dict:
        """Record an owner-bound manual check, including a no-decision result."""
        result = await self.session.execute(text("""
            INSERT INTO bot_paper_assessments
                (user_id, bot_id, checked_at, decision_date, outcome, trace_id)
            SELECT CAST(:user_id AS INTEGER), b.id, clock_timestamp(),
                   :decision_date, :outcome, :trace_id
            FROM bot_configs b WHERE b.id=:bot_id AND b.user_id=:user_id
            RETURNING id, checked_at, decision_date, outcome
        """), {
            "user_id": user_id, "bot_id": bot_id, "decision_date": decision_date,
            "outcome": outcome, "trace_id": trace_id,
        })
        row = result.mappings().first()
        if row is None:
            raise LookupError("paper_assessment_bot_not_owned")
        return dict(row)

    async def latest_paper_assessments(self, user_id: int) -> dict[int, dict]:
        result = await self.session.execute(text("""
            SELECT DISTINCT ON (a.bot_id) a.bot_id, a.checked_at,
                   a.decision_date, a.outcome
            FROM bot_paper_assessments a
            JOIN bot_configs b ON b.id=a.bot_id AND b.user_id=a.user_id
            WHERE a.user_id=:user_id
            ORDER BY a.bot_id, a.checked_at DESC, a.id DESC
        """), {"user_id": user_id})
        return {int(row["bot_id"]): dict(row) for row in result.mappings()}

    async def get_active_bots_with_setups(self, user_id: int) -> List[dict]:
        query = text("""
            SELECT b.id, b.name, b.is_live, b.updated_at AS bot_updated_at,
              COALESCE(NULLIF(UPPER(b.symbol), ''), NULLIF(UPPER(s.symbol), ''),
                       NULLIF(UPPER(s.data->>'symbol'), ''), NULLIF(UPPER(st.symbol), '')) AS symbol,
              COALESCE(s.timeframe, s.data->>'timeframe', st.timeframe, '—') AS timeframe,
              s.setup_type, s.id AS strategy_id,
              st.name AS setup_name, st.id AS setup_id,
              st.last_validated AS setup_last_validated
            FROM bot_configs b
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st    ON st.id = s.setup_id AND st.user_id = b.user_id
            WHERE b.user_id=:user_id AND b.is_active=TRUE
            ORDER BY b.id ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_bot_decisions_by_date(self, user_id: int, decision_date: date) -> List[dict]:
        if not await self.check_table_exists("bot_decisions"):
            return []
        query = text("""
            SELECT
              id, bot_id, symbol, decision_ts, action, confidence,
              scores_json, reason_json, setup_id, strategy_id, status,
              created_at, updated_at
            FROM bot_decisions
            WHERE user_id=:user_id AND decision_date=:decision_date
              AND decision_kind='assessment'
            ORDER BY bot_id ASC, id DESC
        """)
        result = await self.session.execute(query, {"user_id": user_id, "decision_date": decision_date})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_bot_trade_plan(self, user_id: int, decision_id: int) -> Optional[dict]:
        if not await self.check_table_exists("bot_trade_plans"):
            return None
        query = text("""
            SELECT entry_plan, stop_loss, targets, risk_json
            FROM bot_trade_plans
            WHERE decision_id=:decision_id AND user_id=:user_id
        """)
        result = await self.session.execute(query, {"decision_id": decision_id, "user_id": user_id})
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def get_bot_history(self, user_id: int, start_date: date, end_date: date) -> List[dict]:
        if not await self.check_table_exists("bot_decisions"):
            return []
        query = text("""
            SELECT
              d.id, d.bot_id, b.name AS bot_name, b.is_live, d.symbol, d.decision_ts, d.decision_date,
              d.decision_kind, d.action, d.confidence, d.amount_eur, d.scores_json, d.reason_json, d.status
            FROM bot_decisions d
            JOIN bot_configs b ON b.id = d.bot_id AND b.user_id = d.user_id
            WHERE d.user_id=:user_id AND d.decision_date BETWEEN :start AND :end
            ORDER BY d.decision_ts DESC, d.id DESC
        """)
        result = await self.session.execute(query, {"user_id": user_id, "start": start_date, "end": end_date})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_latest_bot_decision(self, user_id: int, bot_id: int) -> Optional[dict]:
        """Read the same persisted decision fields used by the bot screen."""
        result = await self.session.execute(text("""
            SELECT id, bot_id, decision_kind, action, status, decision_ts, scores_json
            FROM bot_decisions
            WHERE user_id=:user_id AND bot_id=:bot_id
            ORDER BY decision_ts DESC, id DESC
            LIMIT 1
        """), {"user_id": user_id, "bot_id": bot_id})
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def get_bot_decisions_in_window(
        self, user_id: int, start_utc: datetime, end_utc: datetime,
    ) -> List[dict]:
        """Owner-scoped historical checks for one explicitly requested minute."""
        if not await self.check_table_exists("bot_decisions"):
            return []
        result = await self.session.execute(text("""
            SELECT d.id AS decision_id, d.bot_id, b.name AS bot_name,
                   b.is_live, COALESCE(d.symbol, s.symbol, s.data->>'symbol', st.symbol) AS symbol,
                   d.action, d.status, d.decision_ts,
                   d.decision_kind, d.created_at, d.scores_json, d.reason_json
            FROM bot_decisions d
            JOIN bot_configs b ON b.id = d.bot_id AND b.user_id = d.user_id
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st ON st.id = s.setup_id AND st.user_id = b.user_id
            WHERE d.user_id = :user_id
              AND d.decision_ts >= :start_utc AND d.decision_ts < :end_utc
            ORDER BY d.decision_ts DESC, d.id DESC
            LIMIT 20
        """), {
            "user_id": user_id,
            "start_utc": start_utc.replace(tzinfo=None),
            "end_utc": end_utc.replace(tzinfo=None),
        })
        return [dict(row._mapping) for row in result.fetchall()]

    async def get_latest_bot_decisions_for_owner(self, user_id: int) -> List[dict]:
        """One saved latest decision per owner bot, regardless of decision age."""
        if not await self.check_table_exists("bot_decisions"):
            return []
        result = await self.session.execute(text("""
            SELECT b.name AS bot_name, b.is_live, b.id AS bot_id,
                   COALESCE(d.symbol, s.symbol, s.data->>'symbol', st.symbol) AS symbol,
                   tm.quote_currency, d.action, d.status, d.decision_ts,
                   d.decision_kind, d.id AS decision_id, d.created_at,
                   d.scores_json, d.reason_json
            FROM bot_configs b
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st ON st.id = s.setup_id AND st.user_id = b.user_id
            LEFT JOIN trading_markets tm ON tm.id = b.market_id
            JOIN LATERAL (
                SELECT id, symbol, action, status, decision_ts, decision_kind,
                       created_at, scores_json, reason_json
                FROM bot_decisions
                WHERE user_id = b.user_id AND bot_id = b.id
                ORDER BY decision_ts DESC, id DESC
                LIMIT 1
            ) d ON TRUE
            WHERE b.user_id = :user_id
            ORDER BY b.id
        """), {"user_id": user_id})
        return [dict(row._mapping) for row in result.fetchall()]

    # ==========================
    # MANUAL ORDER / LEDGER
    # ==========================
    async def create_manual_order(
        self,
        user_id: int,
        bot_id: int,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        *,
        idempotency_key: Optional[str] = None,
        quote_amount_eur: Optional[float] = None,
        status: str = "filled",
        is_live: bool = False,
        exchange_name: Optional[str] = None,
    ) -> tuple[int, bool]:
        query = text("""
            INSERT INTO bot_orders (
                user_id, bot_id, decision_id, symbol, market_id, side, order_type,
                estimated_qty, estimated_price_eur, quote_amount_eur,
                executed_qty, executed_price_eur, status, idempotency_key,
                execution_environment, exchange_name, created_at, updated_at
            )
            VALUES (:user_id,:bot_id,NULL,:symbol,
                    (SELECT market_id FROM bot_configs WHERE id=:bot_id AND user_id=:user_id),
                    :side,'market',:quantity,:price,:quote_amount_eur,
                    CASE WHEN CAST(:status AS text)='filled' THEN CAST(:quantity AS numeric) ELSE NULL END,
                    CASE WHEN CAST(:status AS text)='filled' THEN CAST(:price AS numeric) ELSE NULL END,
                    :status,:idempotency_key,:execution_environment,:exchange_name,NOW(),NOW())
            ON CONFLICT (user_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
            RETURNING id
        """)
        result = await self.session.execute(query, {
            "user_id": user_id,
            "bot_id": bot_id,
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "price": price,
            "quote_amount_eur": quote_amount_eur,
            "status": status,
            "idempotency_key": idempotency_key,
            "execution_environment": "live" if is_live else "paper",
            "exchange_name": exchange_name,
        })
        row = result.fetchone()
        if row:
            return row[0], True

        if not idempotency_key:
            raise RuntimeError("Manual order insert failed without idempotency conflict.")

        existing = await self.get_manual_order_by_idempotency_key(user_id, idempotency_key)
        if not existing:
            raise RuntimeError("Manual order idempotency conflict occurred but existing order was not found.")
        return int(existing["id"]), False

    async def lock_live_account(self, user_id: int) -> None:
        await self.session.execute(text("SELECT pg_advisory_xact_lock(:user_id, 0)"),
                                   {"user_id": user_id})

    async def get_live_pending_order_exposure(self, user_id: int) -> List[dict]:
        result = await self.session.execute(text("""
            SELECT symbol, side,
              COALESCE(quote_amount_eur, estimated_qty * estimated_price_eur, 0) AS notional_eur
            FROM bot_orders
            WHERE user_id=:user_id AND execution_environment='live'
              AND status IN ('ready', 'pending', 'sending', 'sent', 'unknown_exchange_state')
        """), {"user_id": user_id})
        return [dict(row._mapping) for row in result.fetchall()]

    async def get_manual_order_by_idempotency_key(self, user_id: int, idempotency_key: str) -> Optional[dict]:
        query = text("""
            SELECT id, bot_id, symbol, side, estimated_qty AS quantity,
                   estimated_price_eur AS limit_price, quote_amount_eur,
                   status, execution_environment, exchange_name, exchange_order_id, created_at
            FROM bot_orders
            WHERE user_id = :user_id AND idempotency_key = :idempotency_key
            LIMIT 1
        """)
        result = await self.session.execute(query, {"user_id": user_id, "idempotency_key": idempotency_key})
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def update_manual_order_status(self, user_id: int, order_id: int, status: str) -> None:
        query = text("""
            UPDATE bot_orders
            SET status = :status, updated_at = NOW()
            WHERE id = :order_id AND user_id = :user_id
        """)
        await self.session.execute(query, {"user_id": user_id, "order_id": order_id, "status": status})

    async def set_exchange_order_details(
        self, user_id: int, order_id: int, exchange_name: str,
        exchange_order_id: Optional[str], exchange_symbol: str, status: str,
    ) -> None:
        await self.session.execute(text("""
            UPDATE bot_orders SET exchange_name=:exchange_name,
                exchange_order_id=:exchange_order_id, exchange_symbol=:exchange_symbol,
                status=:status, updated_at=NOW()
            WHERE user_id=:user_id AND id=:order_id AND execution_environment='live'
        """), {
            "user_id": user_id, "order_id": order_id,
            "exchange_name": exchange_name, "exchange_order_id": exchange_order_id,
            "exchange_symbol": exchange_symbol, "status": status,
        })

    async def create_bot_execution(self, user_id: int, order_id: int, quantity: float, price: float) -> int:
        query = text("""
            INSERT INTO bot_executions (
                user_id, bot_order_id, filled_qty, avg_fill_price, status, created_at, updated_at
            )
            VALUES (:user_id,:order_id,:quantity,:price,'filled',NOW(),NOW())
            ON CONFLICT (user_id, bot_order_id) DO UPDATE SET
                filled_qty = EXCLUDED.filled_qty,
                avg_fill_price = EXCLUDED.avg_fill_price,
                status = 'filled',
                updated_at = NOW()
            RETURNING id
        """)
        result = await self.session.execute(query, {"user_id": user_id, "order_id": order_id, "quantity": quantity, "price": price})
        return result.fetchone()[0]

    async def insert_bot_ledger(self, user_id: int, bot_id: int, order_id: int, symbol: str, cash_delta: float, qty_delta: float, price_eur: Optional[float] = None, valuation_version: int = 1):
        # 1. Insert into ledger (record everything)
        query_ledger = text("""
            INSERT INTO bot_ledger (
                user_id, bot_id, order_id, symbol, market_id, entry_type,
                cash_delta_eur, qty_delta, price_eur, fill_sequence, valuation_version, ts
            )
            VALUES (:user_id,:bot_id,:order_id,:symbol,
                    (SELECT market_id FROM bot_orders
                     WHERE id=:order_id AND user_id=:user_id AND bot_id=:bot_id),
                    'execute',:cash_delta,:qty_delta,:price_eur,0,:valuation_version,NOW())
            ON CONFLICT (user_id, order_id, entry_type, fill_sequence) WHERE entry_type = 'execute' AND order_id IS NOT NULL DO NOTHING
            RETURNING id
        """)
        ledger_result = await self.session.execute(query_ledger, {
            "user_id": user_id, "bot_id": bot_id, "order_id": order_id, "symbol": symbol, 
            "cash_delta": cash_delta, "qty_delta": qty_delta, "price_eur": price_eur,
            "valuation_version": valuation_version,
        })
        if ledger_result.fetchone() is None:
            increment_execution_safety_counter("execution_duplicate_guard_hits")
            return

        # 2. Atomic Portfolio Update (WAC Logic)
        # We gebruiken een UPSERT om de staat bij te werken.
        # Bij een BUY (qty_delta > 0): invested_eur stijgt, avg_entry wordt herberekend.
        # Bij een SELL (qty_delta < 0): realized_pnl wordt geboekt, invested_eur daalt proportioneel.
        query_portfolio = text("""
            INSERT INTO bot_portfolios (user_id, bot_id, symbol, cash_eur, position_qty, invested_eur, avg_entry, realized_pnl_eur, updated_at)
            SELECT 
                :user_id, :bot_id, :symbol, CAST(:cash_delta AS NUMERIC), CAST(:qty_delta AS NUMERIC),
                CASE WHEN CAST(:qty_delta AS NUMERIC) > 0 THEN ABS(CAST(:cash_delta AS NUMERIC)) ELSE 0 END,
                CASE WHEN CAST(:qty_delta AS NUMERIC) > 0 THEN ABS(CAST(:cash_delta AS NUMERIC)) / CAST(:qty_delta AS NUMERIC) ELSE 0 END,
                0, NOW()
            ON CONFLICT (bot_id, symbol) DO UPDATE SET
                cash_eur = bot_portfolios.cash_eur + EXCLUDED.cash_eur,
                realized_pnl_eur = bot_portfolios.realized_pnl_eur + (
                    CASE 
                        WHEN EXCLUDED.position_qty < 0 AND bot_portfolios.position_qty > 0 THEN
                            ABS(EXCLUDED.cash_eur) - (ABS(EXCLUDED.position_qty) / bot_portfolios.position_qty * bot_portfolios.invested_eur)
                        ELSE 0 
                    END
                ),
                invested_eur = (
                    CASE 
                        WHEN EXCLUDED.position_qty > 0 THEN bot_portfolios.invested_eur + ABS(EXCLUDED.cash_eur)
                        WHEN EXCLUDED.position_qty < 0 AND bot_portfolios.position_qty > 0 THEN
                            bot_portfolios.invested_eur - (ABS(EXCLUDED.position_qty) / bot_portfolios.position_qty * bot_portfolios.invested_eur)
                        ELSE bot_portfolios.invested_eur
                    END
                ),
                position_qty = bot_portfolios.position_qty + EXCLUDED.position_qty,
                avg_entry = (
                    CASE 
                        WHEN (bot_portfolios.position_qty + EXCLUDED.position_qty) > 0 THEN
                            (
                                CASE 
                                    WHEN EXCLUDED.position_qty > 0 THEN bot_portfolios.invested_eur + ABS(EXCLUDED.cash_eur)
                                    ELSE bot_portfolios.invested_eur - (ABS(EXCLUDED.position_qty) / bot_portfolios.position_qty * bot_portfolios.invested_eur)
                                END
                            ) / (bot_portfolios.position_qty + EXCLUDED.position_qty)
                        ELSE 0
                    END
                ),
                updated_at = NOW();
        """)
        
        await self.session.execute(query_portfolio, {
            "user_id": user_id, "bot_id": bot_id, "symbol": symbol,
            "cash_delta": cash_delta, "qty_delta": qty_delta
        })

    # ==========================
    # BOT CONFIG CRUD
    # ==========================
    async def create_bot_config(self, payload: dict) -> int:
        query = text("""
            INSERT INTO bot_configs (
                user_id, name, strategy_id, mode, is_live, is_active, risk_profile, cadence,
                budget_total_eur, paper_initial_cash_eur, budget_daily_limit_eur, budget_min_order_eur,
                budget_max_order_eur, max_asset_exposure_pct, base_currency, symbol, market_id, created_at, updated_at
            )
            VALUES (:user_id, :name, :strategy_id, :mode, :is_live, :is_active, :risk_profile, :cadence,
                    :budget_total_eur, :paper_initial_cash_eur, :budget_daily_limit_eur, :budget_min_order_eur,
                    :budget_max_order_eur, :max_asset_exposure_pct, :base_currency, :symbol, :market_id, NOW(), NOW())
            RETURNING id
        """)
        result = await self.session.execute(query, payload)
        return result.fetchone()[0]

    async def seed_initial_paper_cash(self, *, user_id: int, bot_id: int, symbol: str, amount_eur: float) -> bool:
        """Book one explicit virtual credit in the same transaction as bot creation."""
        result = await self.session.execute(text("""
            INSERT INTO bot_ledger (
                user_id, bot_id, entry_type, symbol, cash_delta_eur, qty_delta,
                note, meta, ts
            ) VALUES (
                :user_id, :bot_id, 'paper_initial_funding', :symbol, :amount_eur, 0,
                'Virtueel Paper-startkapitaal', CAST(:meta AS JSONB), NOW()
            )
            ON CONFLICT (user_id, bot_id, entry_type)
            WHERE entry_type = 'paper_initial_funding' DO NOTHING
            RETURNING id
        """), {
            "user_id": user_id, "bot_id": bot_id, "symbol": symbol,
            "amount_eur": amount_eur,
            "meta": json.dumps({"source": "paper_bot_creation", "currency": "EUR"}),
        })
        if result.fetchone() is None:
            return False
        await self.session.execute(text("""
            INSERT INTO bot_portfolios (
                user_id, bot_id, symbol, cash_eur, position_qty, invested_eur,
                avg_entry, realized_pnl_eur, updated_at
            ) VALUES (:user_id, :bot_id, :symbol, :amount_eur, 0, 0, 0, 0, NOW())
            ON CONFLICT (bot_id, symbol) DO UPDATE SET
                cash_eur = bot_portfolios.cash_eur + EXCLUDED.cash_eur,
                updated_at = NOW()
        """), {
            "user_id": user_id, "bot_id": bot_id, "symbol": symbol,
            "amount_eur": amount_eur,
        })
        return True

    async def transfer_paper_cash(
        self, *, user_id: int, source_bot_id: int, target_bot_id: int,
        amount_eur: str, idempotency_key: str,
    ) -> dict:
        """Move existing virtual cash atomically; the caller commits once."""
        params = {"user_id": user_id, "source_bot_id": source_bot_id,
                  "target_bot_id": target_bot_id, "amount_eur": amount_eur,
                  "idempotency_key": idempotency_key}
        await self.session.execute(text(
            "SELECT pg_advisory_xact_lock(:user_id, hashtext(:idempotency_key))"
        ), params)
        prior = await self.session.execute(text("""
            SELECT id, source_bot_id, target_bot_id, amount_eur
            FROM paper_cash_transfers
            WHERE user_id=:user_id AND idempotency_key=:idempotency_key
        """), params)
        existing = prior.fetchone()
        if existing:
            if (int(existing[1]) != source_bot_id or int(existing[2]) != target_bot_id
                    or str(existing[3]) != amount_eur):
                raise ValueError("paper_transfer_key_reused")
            return {"transfer_id": int(existing[0]), "replayed": True}

        bots = {}
        for bot_id in sorted((source_bot_id, target_bot_id)):
            result = await self.session.execute(text("""
                SELECT b.id, b.is_live,
                       COALESCE(NULLIF(UPPER(b.symbol), ''), NULLIF(UPPER(s.symbol), ''),
                                NULLIF(UPPER(s.data->>'symbol'), ''), NULLIF(UPPER(st.symbol), '')) AS symbol
                FROM bot_configs b
                LEFT JOIN strategies s ON s.id=b.strategy_id AND s.user_id=b.user_id
                LEFT JOIN setups st ON st.id=s.setup_id AND st.user_id=s.user_id
                WHERE b.id=:bot_id AND b.user_id=:user_id
                FOR UPDATE OF b
            """), {"user_id": user_id, "bot_id": bot_id})
            row = result.fetchone()
            if not row or row[1] or not row[2]:
                raise ValueError("paper_transfer_bot_invalid")
            bots[bot_id] = str(row[2]).upper()

        # A bot with an unverified historical ledger cannot receive a new
        # allocation until its valuation is reconciled.
        unverified = await self.session.execute(text("""
            SELECT 1 WHERE EXISTS (
                SELECT 1 FROM portfolio_unverified_paper_bots
                WHERE user_id=:user_id AND bot_id IN (:source_bot_id, :target_bot_id)
            ) OR EXISTS (
                SELECT 1 FROM bot_ledger legacy
                WHERE legacy.user_id=:user_id
                  AND legacy.bot_id IN (:source_bot_id, :target_bot_id)
                  AND legacy.entry_type='execute' AND legacy.valuation_version < 2
            )
            LIMIT 1
        """), params)
        if unverified.fetchone():
            raise ValueError("paper_transfer_unverified_ledger")

        for bot_id in sorted((source_bot_id, target_bot_id)):
            await self.session.execute(text("""
                SELECT cash_eur FROM bot_portfolios
                WHERE user_id=:user_id AND bot_id=:bot_id AND symbol=:symbol
                FOR UPDATE
            """), {"user_id": user_id, "bot_id": bot_id, "symbol": bots[bot_id]})

        debited = await self.session.execute(text("""
            UPDATE bot_portfolios SET cash_eur=cash_eur-CAST(:amount_eur AS NUMERIC),
                updated_at=NOW()
            WHERE user_id=:user_id AND bot_id=:source_bot_id
              AND symbol=:symbol AND cash_eur >= CAST(:amount_eur AS NUMERIC)
            RETURNING cash_eur
        """), {**params, "symbol": bots[source_bot_id]})
        if debited.fetchone() is None:
            raise ValueError("paper_transfer_insufficient_cash")
        await self.session.execute(text("""
            INSERT INTO bot_portfolios
                (user_id, bot_id, symbol, cash_eur, position_qty, invested_eur,
                 avg_entry, realized_pnl_eur, updated_at)
            VALUES (:user_id, :target_bot_id, :symbol, CAST(:amount_eur AS NUMERIC),
                    0, 0, 0, 0, NOW())
            ON CONFLICT (bot_id, symbol) DO UPDATE SET
                cash_eur=bot_portfolios.cash_eur+EXCLUDED.cash_eur,
                updated_at=NOW()
        """), {**params, "symbol": bots[target_bot_id]})
        inserted = await self.session.execute(text("""
            INSERT INTO paper_cash_transfers
                (user_id, source_bot_id, target_bot_id, amount_eur, idempotency_key)
            VALUES (:user_id, :source_bot_id, :target_bot_id,
                    CAST(:amount_eur AS NUMERIC), :idempotency_key)
            RETURNING id
        """), params)
        transfer_id = int(inserted.scalar_one())
        for bot_id, symbol, direction in (
            (source_bot_id, bots[source_bot_id], -1),
            (target_bot_id, bots[target_bot_id], 1),
        ):
            await self.session.execute(text("""
                INSERT INTO bot_ledger
                    (user_id, bot_id, entry_type, symbol, cash_delta_eur,
                     qty_delta, note, meta, ts)
                VALUES (:user_id, :bot_id, 'paper_cash_transfer', :symbol,
                        CAST(:cash_delta_eur AS NUMERIC), 0,
                        'Overboeking bestaande virtuele Paper-kas', CAST(:meta AS JSONB), NOW())
            """), {"user_id": user_id, "bot_id": bot_id, "symbol": symbol,
                   "cash_delta_eur": str(Decimal(amount_eur) * direction),
                   "meta": json.dumps({"transfer_id": transfer_id,
                                       "idempotency_key": idempotency_key,
                                       "other_bot_id": target_bot_id if direction < 0 else source_bot_id,
                                       "currency": "EUR"})})
        return {"transfer_id": transfer_id, "replayed": False}

    async def get_paper_cash(self, *, user_id: int, bot_id: int, symbol: str, lock: bool = False) -> float:
        """Read actual virtual cash; lock both rows before any Paper debit."""
        if lock:
            # Separate statements make the cash read use a snapshot taken after
            # waiting for a concurrent bot transaction to finish.
            owner = await self.session.execute(text("""
                SELECT id FROM bot_configs
                WHERE id=:bot_id AND user_id=:user_id AND is_live=FALSE
                FOR UPDATE
            """), {"user_id": user_id, "bot_id": bot_id})
            if owner.fetchone() is None:
                raise ValueError("paper_bot_not_found")
            cash = await self.session.execute(text("""
                SELECT cash_eur FROM bot_portfolios
                WHERE bot_id=:bot_id AND user_id=:user_id AND symbol=:symbol
                FOR UPDATE
            """), {"user_id": user_id, "bot_id": bot_id, "symbol": symbol})
            row = cash.fetchone()
            return float(row[0] or 0) if row else 0.0
        query = text("""
            SELECT COALESCE(p.cash_eur, 0) AS cash_eur
            FROM bot_configs b
            LEFT JOIN bot_portfolios p
              ON p.bot_id = b.id AND p.user_id = b.user_id AND p.symbol = :symbol
            WHERE b.id = :bot_id AND b.user_id = :user_id AND b.is_live = FALSE
        """)
        result = await self.session.execute(query, {
            "user_id": user_id, "bot_id": bot_id, "symbol": symbol,
        })
        row = result.fetchone()
        if row is None:
            raise ValueError("paper_bot_not_found")
        return float(row[0] or 0)

    async def can_seed_existing_paper_bot(self, *, user_id: int, bot_id: int) -> bool:
        """Lock the bot and allow first funding only before any Paper activity."""
        result = await self.session.execute(text("""
            SELECT b.id,
                   NOT EXISTS (
                       SELECT 1 FROM bot_portfolios p WHERE p.bot_id=b.id
                         AND (COALESCE(p.cash_eur, 0) <> 0
                           OR COALESCE(p.position_qty, 0) <> 0
                           OR COALESCE(p.invested_eur, 0) <> 0
                           OR COALESCE(p.realized_pnl_eur, 0) <> 0)
                   ) AS no_funded_or_invested_portfolio,
                   NOT EXISTS (SELECT 1 FROM bot_ledger l WHERE l.bot_id=b.id) AS no_ledger,
                   NOT EXISTS (SELECT 1 FROM bot_orders o WHERE o.bot_id=b.id) AS no_orders
            FROM bot_configs b
            WHERE b.id=:bot_id AND b.user_id=:user_id AND b.is_live=FALSE
            FOR UPDATE OF b
        """), {"user_id": user_id, "bot_id": bot_id})
        row = result.fetchone()
        return bool(row and row[1] and row[2] and row[3])

    async def update_bot_config(self, user_id: int, bot_id: int, updates: dict) -> Optional[int]:
        if not updates:
            return None
            
        set_clauses = []
        for key in updates.keys():
            set_clauses.append(f"{key} = COALESCE(:{key}, {key})")
            
        set_clauses.append("updated_at = NOW()")
        query_str = f"UPDATE bot_configs SET {', '.join(set_clauses)} WHERE id = :_id AND user_id = :_uid RETURNING id"
        
        params = updates.copy()
        params["_id"] = bot_id
        params["_uid"] = user_id
        
        query = text(query_str)
        result = await self.session.execute(query, params)
        row = result.fetchone()
        return row[0] if row else None

    async def delete_bot_config(self, user_id: int, bot_id: int) -> int:
        query = text("DELETE FROM bot_configs WHERE id = :id AND user_id = :user_id RETURNING id")
        result = await self.session.execute(query, {"id": bot_id, "user_id": user_id})
        row = result.fetchone()
        return row[0] if row else None

    # ==========================
    # DECISION SKIPPING
    # ==========================
    async def mark_decision_skipped(self, user_id: int, bot_id: int, report_date: date) -> Optional[int]:
        query = text("""
            UPDATE bot_decisions
            SET status='skipped', updated_at=NOW()
            WHERE user_id=:user_id AND bot_id=:bot_id AND decision_date=:report_date AND status='planned'
            RETURNING id
        """)
        result = await self.session.execute(query, {"user_id": user_id, "bot_id": bot_id, "report_date": report_date})
        row = result.fetchone()
        return row[0] if row else None

    async def cancel_orders_for_decision(self, user_id: int, bot_id: int, decision_id: int):
        if not await self.check_table_exists("bot_orders"):
            return
        query = text("""
            UPDATE bot_orders
            SET status='cancelled', updated_at=NOW()
            WHERE user_id=:user_id AND bot_id=:bot_id AND decision_id=:decision_id
        """)
        await self.session.execute(query, {"user_id": user_id, "bot_id": bot_id, "decision_id": decision_id})

    # ==========================
    # BOT PORTFOLIOS
    # ==========================
    async def get_bot_portfolios_base(self, user_id: int) -> List[dict]:
        has_base_currency = await self.check_column_exists("bot_configs", "base_currency")
        base_currency_select = (
            "COALESCE(b.base_currency, 'EUR') as base_currency"
            if has_base_currency
            else "'EUR' as base_currency"
        )
        query = text("""
            SELECT
              b.id, b.name, b.is_active, b.is_live, b.mode, b.market_id,
              tm.quote_currency, COALESCE(b.risk_profile,'balanced') as risk_profile,
              COALESCE(b.budget_total_eur,0) as budget_total_eur, COALESCE(b.budget_daily_limit_eur,0) as budget_daily_limit_eur,
              COALESCE(b.budget_min_order_eur,0) as budget_min_order_eur, COALESCE(b.budget_max_order_eur,0) as budget_max_order_eur,
              COALESCE(
                NULLIF(UPPER(b.symbol), ''), NULLIF(UPPER(s.symbol), ''),
                NULLIF(UPPER(s.data->>'symbol'), ''), NULLIF(UPPER(st.symbol), '')
              ) AS symbol,
              p.cash_eur AS paper_cash_eur,
              (u.bot_id IS NOT NULL OR (b.is_live=FALSE AND EXISTS (
                SELECT 1 FROM bot_ledger legacy
                WHERE legacy.user_id=b.user_id AND legacy.bot_id=b.id
                  AND legacy.entry_type='execute' AND legacy.valuation_version < 2
              ))) AS unverified_ledger,
              """ + base_currency_select + """
            FROM bot_configs b
            LEFT JOIN trading_markets tm ON tm.id=b.market_id AND tm.is_active=TRUE
            LEFT JOIN strategies s ON s.id = b.strategy_id AND s.user_id = b.user_id
            LEFT JOIN setups st ON st.id = s.setup_id AND st.user_id = b.user_id
            LEFT JOIN bot_portfolios p ON p.bot_id = b.id AND p.user_id = b.user_id
              AND p.symbol = COALESCE(
                NULLIF(UPPER(b.symbol), ''), NULLIF(UPPER(s.symbol), ''),
                NULLIF(UPPER(s.data->>'symbol'), ''), NULLIF(UPPER(st.symbol), '')
              )
            LEFT JOIN portfolio_unverified_paper_bots u
              ON u.user_id=b.user_id AND u.bot_id=b.id AND b.is_live=FALSE
            WHERE b.user_id=:user_id
            ORDER BY b.id ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_bot_ledger_stats(self, user_id: int, bot_id: int, today: date) -> dict:
        # 1. Total stats (Invested)
        query1 = text("""
            SELECT
              COALESCE(SUM(cash_delta_eur),0) as net_cash,
              COALESCE(SUM(qty_delta),0) as net_qty
            FROM bot_ledger
            WHERE user_id=:user_id AND bot_id=:bot_id
        """)
        res1 = await self.session.execute(query1, {"user_id": user_id, "bot_id": bot_id})
        row1 = res1.fetchone()

        # 2. Net executed cash and gross buys. Net cash is not a cost basis
        # after sells: a closed €100 round trip can have only €0.38 net cash.
        query2 = text("""
            SELECT COALESCE(SUM(cash_delta_eur),0),
                   COALESCE(SUM(CASE WHEN cash_delta_eur < 0
                                     THEN -cash_delta_eur ELSE 0 END),0)
            FROM bot_ledger
            WHERE user_id=:user_id AND bot_id=:bot_id AND entry_type='execute'
        """)
        res2 = await self.session.execute(query2, {"user_id": user_id, "bot_id": bot_id})
        row2 = res2.fetchone()

        # 3. Today spent (Daily consumption)
        query3 = text("""
            SELECT COALESCE(SUM(ABS(cash_delta_eur)), 0)
            FROM bot_ledger
            WHERE user_id=:user_id AND bot_id=:bot_id
              AND DATE(ts) = :today
              AND entry_type = 'execute'
              AND cash_delta_eur < 0
        """)
        res3 = await self.session.execute(query3, {"user_id": user_id, "bot_id": bot_id, "today": today})
        row3 = res3.fetchone()

        # 4. Today reserved (Pending consumption)
        query4 = text("""
            SELECT COALESCE(SUM(ABS(cash_delta_eur)), 0)
            FROM bot_ledger
            WHERE user_id=:user_id AND bot_id=:bot_id
              AND DATE(ts) = :today
              AND entry_type = 'reserve'
              AND cash_delta_eur < 0
        """)
        res4 = await self.session.execute(query4, {"user_id": user_id, "bot_id": bot_id, "today": today})
        row4 = res4.fetchone()

        return {
            "net_cash": float(row1[0] or 0),
            "net_qty": float(row1[1] or 0),
            "executed_cash": float(row2[0] or 0),
            "gross_executed_buys_eur": float(row2[1] or 0),
            "today_spent": float(row3[0] or 0),
            "today_reserved": float(row4[0] or 0)
        }

    async def get_live_daily_spend(self, user_id: int, today: date) -> float:
        query = text("""
            SELECT COALESCE(SUM(ABS(l.cash_delta_eur)), 0)
            FROM bot_ledger l
            LEFT JOIN bot_orders o ON o.id=l.order_id AND o.user_id=l.user_id
            WHERE l.user_id = :user_id
              AND (o.execution_environment='live' OR o.execution_environment IS NULL)
              AND DATE(l.ts) = :today
              AND l.entry_type = 'execute'
              AND l.cash_delta_eur < 0
        """)
        result = await self.session.execute(query, {"user_id": user_id, "today": today})
        row = result.fetchone()
        return float(row[0] or 0)

    async def get_market_price_snapshot(self, symbol: str) -> Optional[dict]:
        # Live preflight uses the provider moment and the quote unit from the
        # same verified row. A conflicting top-instant quote is unavailable.
        row = await MarketDataRepository(self.session).get_latest_quoted_snapshot(symbol)
        if not row:
            return None
        return {
            "price": float(row.price) if row.price is not None else None,
            "timestamp": row.source_observed_at,
            "quote_currency": str(row.quote_currency or "").upper(),
        }

    async def get_market_price(self, symbol: str) -> Optional[float]:
        snapshot = await self.get_market_price_snapshot(symbol)
        return snapshot.get("price") if snapshot else None

    async def get_market_prices(self, symbols: List[str]) -> Dict[str, float]:
        normalized = sorted({str(symbol or "").upper() for symbol in symbols if str(symbol or "").strip()})
        if not normalized:
            return {}

        query = text("""
            SELECT DISTINCT ON (symbol) symbol, price
            FROM market_data
            WHERE symbol = ANY(:symbols)
              AND market_id IS NULL
            ORDER BY symbol, timestamp DESC
        """)
        result = await self.session.execute(query, {"symbols": normalized})

        prices: Dict[str, float] = {}
        for row in result.fetchall():
            mapping = row._mapping
            symbol = str(mapping["symbol"]).upper()
            price = mapping["price"]
            prices[symbol] = float(price) if price is not None else 0.0
        return prices

    async def get_market_price_timestamps(self, symbols: List[str]) -> Dict[str, datetime]:
        normalized = sorted({str(symbol or "").upper() for symbol in symbols if str(symbol or "").strip()})
        if not normalized:
            return {}
        result = await self.session.execute(text("""
            SELECT DISTINCT ON (symbol) symbol, timestamp
            FROM market_data
            WHERE symbol = ANY(:symbols) AND price IS NOT NULL AND price > 0
              AND market_id IS NULL
            ORDER BY symbol, timestamp DESC
        """), {"symbols": normalized})
        return {str(row._mapping["symbol"]).upper(): row._mapping["timestamp"] for row in result.fetchall()}

    async def get_valuatable_market_prices(self, symbols: List[str]) -> Dict[str, dict]:
        """Price and true provider moment from one row; receipt time is not evidence."""
        normalized = sorted({str(symbol or "").upper() for symbol in symbols if str(symbol or "").strip()})
        if not normalized:
            return {}
        rows = await MarketDataRepository(self.session).get_latest_quoted_snapshots(normalized)
        return {str(row.symbol).upper(): {
            "price": float(row.price),
            "observed_at": row.source_observed_at,
            "quote_currency": str(row.quote_currency).upper(),
        } for row in rows if row.price is not None and float(row.price) > 0}

    async def get_valuatable_exact_market_prices(self, market_ids: List[int]) -> Dict[int, dict]:
        """Keep each pair bot's valuation on its saved, verified venue and quote."""
        ids = sorted({int(value) for value in market_ids if value is not None})
        if not ids:
            return {}
        rows = await MarketDataRepository(self.session).get_latest_exact_market_snapshots(ids)
        return {market_id: {
            "market_id": market_id, "symbol": row.symbol, "price": row.price,
            "source_observed_at": row.source_observed_at,
            "quote_currency": row.quote_currency,
        } for market_id, row in rows.items()
                if row.price is not None and float(row.price) > 0}

    async def get_asset_quote_currencies(self, symbols: List[str]) -> Dict[str, str]:
        normalized = sorted({str(symbol or "").upper() for symbol in symbols if str(symbol or "").strip()})
        if not normalized:
            return {}
        query = text("""
            SELECT symbol, quote_currency FROM asset_catalog
            WHERE symbol IN :symbols
        """).bindparams(bindparam("symbols", expanding=True))
        result = await self.session.execute(query, {"symbols": normalized})
        return {
            str(row._mapping["symbol"]).upper(): str(row._mapping["quote_currency"] or "").upper()
            for row in result.fetchall()
        }

    async def get_portfolio_fx_rates(self) -> Dict[str, dict]:
        result = await self.session.execute(text("""
            SELECT quote_currency, eur_per_unit, provider, provider_pair, observed_at
            FROM portfolio_fx_rates WHERE quote_currency IN ('USD', 'USDT')
        """), {})
        return {
            str(row._mapping["quote_currency"]).upper(): dict(row._mapping)
            for row in result.fetchall()
        }

    # ==========================
    # BOT TRADES
    # ==========================
    async def get_unresolved_live_orders(self, user_id: int) -> List[dict]:
        result = await self.session.execute(text("""
            SELECT DISTINCT ON (bot_id) id, bot_id, status, created_at
            FROM bot_orders
            WHERE user_id=:user_id AND execution_environment='live'
              AND status IN ('ready', 'pending', 'sending', 'sent', 'unknown_exchange_state')
            ORDER BY bot_id, created_at DESC, id DESC
        """), {"user_id": user_id})
        return [dict(row._mapping) for row in result.fetchall()]

    async def get_bot_trades(self, user_id: int, bot_id: int, limit: int) -> List[dict]:
        if not await self.check_table_exists("bot_executions") or not await self.check_table_exists("bot_orders"):
            return []
        query = text("""
            SELECT
              e.id AS execution_id, o.id AS order_id, o.symbol, o.side,
              e.filled_qty, e.avg_fill_price, o.quote_amount_eur, e.status, e.created_at,
              o.execution_environment,
              CASE WHEN o.decision_id IS NULL THEN 'manual' ELSE 'decision' END AS source,
              d.executed_by, d.decision_kind, d.scores_json AS decision_evidence
            FROM bot_executions e
            JOIN bot_orders o ON o.id = e.bot_order_id AND o.user_id = e.user_id
            LEFT JOIN bot_decisions d ON d.id = o.decision_id AND d.user_id=e.user_id AND d.bot_id=o.bot_id
            WHERE e.user_id = :user_id AND o.bot_id = :bot_id AND e.status IN ('filled', 'partial')
            ORDER BY e.created_at DESC
            LIMIT :limit
        """)
        result = await self.session.execute(query, {"user_id": user_id, "bot_id": bot_id, "limit": limit})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_account_bot_trades(self, user_id: int, limit: int, offset: int) -> List[dict]:
        query = text("""
            SELECT e.id AS execution_id, o.bot_id, b.name AS bot_name,
                   o.symbol, o.side, e.filled_qty, e.avg_fill_price,
                   o.quote_amount_eur, e.status, e.updated_at AS executed_at,
                   o.execution_environment,
                   CASE WHEN o.decision_id IS NULL THEN 'manual' ELSE 'decision' END AS source,
                   d.executed_by, d.decision_kind, d.scores_json AS decision_evidence
            FROM bot_executions e
            JOIN bot_orders o ON o.id=e.bot_order_id AND o.user_id=e.user_id
            JOIN bot_configs b ON b.id=o.bot_id AND b.user_id=e.user_id
            LEFT JOIN bot_decisions d ON d.id=o.decision_id AND d.user_id=e.user_id AND d.bot_id=o.bot_id
            WHERE e.user_id=:user_id AND e.status IN ('filled', 'partial')
            ORDER BY e.updated_at DESC, e.id DESC
            LIMIT :limit OFFSET :offset
        """)
        result = await self.session.execute(query, {
            "user_id": user_id, "limit": limit, "offset": offset,
        })
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_dca_period_buy(self, user_id: int, bot_id: int,
                                 period_start: date, period_end: date) -> dict | None:
        """Return the order reserving a saved DCA period, including its state.

        The caller holds the bot_configs row lock when confirming a purchase.
        """
        result = await self.session.execute(text("""
            SELECT o.id AS order_id, o.status, o.decision_id
            FROM bot_orders o
            WHERE o.user_id=:user_id AND o.bot_id=:bot_id
              AND o.execution_environment='paper' AND o.side='buy'
              AND o.status IN ('ready', 'pending', 'sending', 'sent',
                               'unknown_exchange_state', 'filled', 'partial')
              AND (CASE WHEN pg_typeof(o.created_at)::text='timestamp with time zone'
                    THEN (o.created_at AT TIME ZONE 'Europe/Amsterdam')::date
                    ELSE (o.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Amsterdam')::date
                   END) >= :period_start
              AND (CASE WHEN pg_typeof(o.created_at)::text='timestamp with time zone'
                    THEN (o.created_at AT TIME ZONE 'Europe/Amsterdam')::date
                    ELSE (o.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Amsterdam')::date
                   END) < :period_end
            ORDER BY CASE
              WHEN o.status IN ('filled', 'partial') THEN 0
              WHEN o.status IN ('sending', 'sent', 'unknown_exchange_state') THEN 1
              ELSE 2 END, o.created_at DESC, o.id DESC
            LIMIT 1
        """), {"user_id": user_id, "bot_id": bot_id,
               "period_start": period_start, "period_end": period_end})
        row = result.first()
        return dict(row._mapping) if row is not None else None

    async def has_dca_period_buy(self, user_id: int, bot_id: int,
                                 period_start: date, period_end: date) -> bool:
        """Whether a Paper order already reserves this DCA period."""
        return (await self.get_dca_period_buy(user_id, bot_id, period_start, period_end)) is not None

    async def get_owner_paper_fills(self, user_id: int, *, asset: str | None = None,
                                    quote_currency: str | None = None,
                                    bot_id: int | None = None, market_id: int | None = None,
                                    limit: int = 30) -> List[dict]:
        """Filter owner, market and fill state before limiting coach evidence."""
        result = await self.session.execute(text("""
            SELECT e.id AS execution_id, o.bot_id, b.name AS bot_name, o.market_id,
                   o.symbol, tm.quote_currency, o.side, e.filled_qty,
                   o.quote_amount_eur, o.execution_environment, e.status,
                   COALESCE(fill_ledger.ts, CASE WHEN o.decision_id IS NULL
                     THEN e.created_at ELSE e.updated_at END) AS executed_at,
                   CASE WHEN o.decision_id IS NULL THEN 'manual' ELSE 'decision' END AS source
            FROM bot_executions e
            JOIN bot_orders o ON o.id=e.bot_order_id AND o.user_id=e.user_id
            JOIN bot_configs b ON b.id=o.bot_id AND b.user_id=e.user_id
            LEFT JOIN trading_markets tm ON tm.id=o.market_id
            LEFT JOIN LATERAL (
              SELECT ts FROM bot_ledger l
              WHERE l.user_id=e.user_id AND l.order_id=o.id AND l.entry_type='execute'
              ORDER BY l.id LIMIT 1
            ) fill_ledger ON TRUE
            WHERE e.user_id=:user_id AND o.execution_environment='paper'
              AND e.status='filled'
              AND (CAST(:asset AS TEXT) IS NULL OR UPPER(SPLIT_PART(o.symbol, '/', 1))=CAST(:asset AS TEXT))
              AND (CAST(:quote_currency AS TEXT) IS NULL OR UPPER(tm.quote_currency)=CAST(:quote_currency AS TEXT))
              AND (CAST(:bot_id AS BIGINT) IS NULL OR o.bot_id=CAST(:bot_id AS BIGINT))
              AND (CAST(:market_id AS BIGINT) IS NULL OR o.market_id=CAST(:market_id AS BIGINT))
            ORDER BY executed_at DESC, e.id DESC
            LIMIT :limit
        """), {"user_id": user_id, "asset": asset.upper() if asset else None,
               "quote_currency": quote_currency.upper() if quote_currency else None,
               "bot_id": bot_id, "market_id": market_id,
               "limit": min(max(limit, 1), 30)})
        return [dict(row) for row in result.mappings().all()]

    async def get_bot_decision(self, user_id: int, decision_id: int) -> bool:
        query = text("""
            SELECT 1 FROM bot_decisions WHERE id=:id AND user_id=:user_id
        """)
        result = await self.session.execute(query, {"id": decision_id, "user_id": user_id})
        return result.fetchone() is not None

    async def upsert_bot_trade_plan(self, user_id: int, decision_id: int, entry_plan: list, stop_loss: dict, targets: list, risk: dict):
        query = text("""
            INSERT INTO bot_trade_plans (
                user_id, decision_id, entry_plan, stop_loss, targets, risk_json, created_at, updated_at
            )
            VALUES (:user_id,:decision_id,:entry_plan,:stop_loss,:targets,:risk,NOW(),NOW())
            ON CONFLICT (decision_id) DO UPDATE SET
                entry_plan = EXCLUDED.entry_plan,
                stop_loss  = EXCLUDED.stop_loss,
                targets    = EXCLUDED.targets,
                risk_json  = EXCLUDED.risk_json,
                updated_at = NOW()
            RETURNING decision_id
        """)
        await self.session.execute(query, {
            "user_id": user_id, "decision_id": decision_id,
            "entry_plan": json.dumps(entry_plan), "stop_loss": json.dumps(stop_loss),
            "targets": json.dumps(targets), "risk": json.dumps(risk)
        })

    # ==========================
    # BOT BALANCE HISTORY
    # ==========================
    async def get_portfolio_balance_history(self, user_id: int, bucket: str, limit: int) -> List[dict]:
        if not await self.check_table_exists("bot_portfolio_snapshots"):
            return []
        query = text("""
            SELECT * FROM (
                SELECT s.ts, SUM(s.equity_eur) AS equity_eur,
                       SUM(s.cash_eur) AS cash_eur,
                       SUM(CASE WHEN UPPER(s.symbol)='BTC' THEN s.net_qty ELSE 0 END) AS btc_qty,
                       SUM(CASE WHEN UPPER(s.symbol)='BTC' THEN s.net_qty * s.price_eur ELSE 0 END) AS btc_value_eur,
                       SUM(s.invested_eur) AS invested_eur,
                       SUM(s.equity_eur - s.cash_eur - s.invested_eur) AS unrealized_pnl_eur
                FROM bot_portfolio_snapshots s
                JOIN bot_configs b ON b.id=s.bot_id AND b.user_id=s.user_id
                WHERE s.user_id = :user_id AND s.bucket = :bucket AND b.is_live=FALSE
                GROUP BY s.ts
                ORDER BY s.ts DESC LIMIT :limit
            ) latest ORDER BY ts ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id, "bucket": bucket, "limit": limit})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_bot_balance_history(self, user_id: int, bot_id: int, bucket: str, limit: int) -> List[dict]:
        if not await self.check_table_exists("bot_portfolio_snapshots"):
            return []
        query = text("""
            SELECT * FROM (
                SELECT ts, equity_eur, cash_eur, net_qty, price_eur, invested_eur
                FROM bot_portfolio_snapshots s
                JOIN bot_configs b ON b.id = s.bot_id AND b.user_id = s.user_id
                WHERE s.user_id = :user_id AND s.bot_id = :bot_id AND s.bucket = :bucket
                  AND b.is_live = FALSE
                ORDER BY ts DESC LIMIT :limit
            ) latest ORDER BY ts ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id, "bot_id": bot_id, "bucket": bucket, "limit": limit})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_filtered_portfolio_balance_history(self, user_id: int, is_live: bool, bucket: str, limit: int) -> List[dict]:
        if is_live:
            # Historical live ledger cash is an unfunded trade delta. Existing
            # snapshots cannot prove exchange equity and must not be charted.
            return []
        if not await self.check_table_exists("bot_portfolio_snapshots"):
            return []
        
        # We aggregate all snapshots for bots matching the is_live filter
        query = text("""
            SELECT * FROM (
            SELECT
                s.ts,
                SUM(s.equity_eur) as equity_eur,
                SUM(s.cash_eur) as cash_eur,
                SUM(CASE WHEN UPPER(s.symbol)='BTC' THEN s.net_qty ELSE 0 END) as btc_qty,
                SUM(CASE WHEN UPPER(s.symbol)='BTC' THEN s.net_qty * s.price_eur ELSE 0 END) as btc_value_eur,
                SUM(s.invested_eur) as invested_eur,
                SUM(s.equity_eur - s.cash_eur - s.invested_eur) as unrealized_pnl_eur
            FROM bot_portfolio_snapshots s
            JOIN bot_configs b ON b.id = s.bot_id AND b.user_id = s.user_id
            WHERE s.user_id = :user_id AND b.is_live = :is_live AND s.bucket = :bucket
            GROUP BY s.ts
            ORDER BY s.ts DESC
            LIMIT :limit
            ) latest ORDER BY ts ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id, "is_live": is_live, "bucket": bucket, "limit": limit})
        return [dict(r._mapping) for r in result.fetchall()]

    async def get_portfolio_intelligence_context(self, user_id: int) -> Dict[str, Any]:
        """
        Reads owner-scoped bot ledgers and only values positions when the
        market quote and any FX conversion are dated and recent.
        """
        query = text("""
            SELECT 
                c.id AS bot_id, 
                c.name, 
                COALESCE(p.symbol, NULLIF(UPPER(c.symbol), ''), st.symbol, 'BTC') AS symbol,
                p.bot_id IS NOT NULL AS portfolio_initialized,
                (u.bot_id IS NOT NULL OR (c.is_live=FALSE AND p.bot_id IS NULL AND EXISTS (
                    SELECT 1 FROM bot_ledger missing
                    WHERE missing.user_id=c.user_id AND missing.bot_id=c.id
                )) OR (c.is_live=FALSE AND EXISTS (
                    SELECT 1 FROM bot_ledger legacy
                    WHERE legacy.user_id=c.user_id AND legacy.bot_id=c.id
                      AND legacy.entry_type='execute' AND legacy.valuation_version < 2
                ))) AS unverified_ledger,
                COALESCE(p.cash_eur, 0) AS cash_eur, 
                COALESCE(p.position_qty, 0) AS position_qty, 
                COALESCE(p.invested_eur, 0) AS invested_eur, 
                COALESCE(p.avg_entry, 0) AS avg_entry, 
                COALESCE(p.realized_pnl_eur, 0) AS realized_pnl_eur,
                c.is_active, 
                c.is_live,
                c.mode,
                s.id AS strategy_id,
                s.name AS strategy_name,
                st.id AS setup_id,
                st.name AS setup_name,
                COALESCE(c.budget_total_eur, 0) AS budget_total_eur,
                COALESCE(c.budget_daily_limit_eur, 0) AS budget_daily_limit_eur,
                COALESCE(c.risk_profile, 'balanced') AS risk_profile,
                c.market_id AS market_id
            FROM bot_configs c
            LEFT JOIN strategies s     ON s.id = c.strategy_id AND s.user_id = c.user_id
            LEFT JOIN setups st        ON st.id = s.setup_id AND st.user_id = c.user_id
            LEFT JOIN bot_portfolios p
                   ON p.bot_id = c.id
                  AND p.user_id = c.user_id
                  AND p.symbol = COALESCE(NULLIF(UPPER(c.symbol), ''), NULLIF(UPPER(st.symbol), ''), 'BTC')
            LEFT JOIN portfolio_unverified_paper_bots u
                   ON u.user_id=c.user_id AND u.bot_id=c.id AND c.is_live=FALSE
            WHERE c.user_id = :user_id
            ORDER BY c.id ASC
        """)
        result = await self.session.execute(query, {"user_id": user_id})
        rows = result.fetchall()
        
        # Get unique symbols and retrieve their live market prices in one query
        symbols = [row._mapping["symbol"] for row in rows]
        price_rows = await self.get_valuatable_market_prices(symbols)
        exact_price_rows = await self.get_valuatable_exact_market_prices([
            row._mapping["market_id"] for row in rows if row._mapping["market_id"] is not None
        ])
        quote_currencies = await self.get_asset_quote_currencies(symbols)
        from backend.services.portfolio_fx_service import price_in_eur
        fx_rates = await self.get_portfolio_fx_rates()
        valuation_now = datetime.now(timezone.utc)
            
        bot_states = []
        global_cash = 0.0
        global_invested = 0.0
        global_realized = 0.0
        global_position_value = 0.0
        global_budget = 0.0
        asset_values = {}
        has_live_bot = False
        
        for r in rows:
            mapping = r._mapping
            bot_id = mapping["bot_id"]
            name = mapping["name"]
            sym = mapping["symbol"]
            cash = float(mapping["cash_eur"])
            qty = float(mapping["position_qty"])
            invested = float(mapping["invested_eur"])
            avg_entry = float(mapping["avg_entry"])
            realized = float(mapping["realized_pnl_eur"])
            budget = float(mapping["budget_total_eur"])
            is_active = bool(mapping["is_active"])
            is_live = bool(mapping["is_live"])
            has_live_bot = has_live_bot or is_live
            risk = mapping["risk_profile"]
            
            market_id = mapping["market_id"]
            exact_row = exact_price_rows.get(int(market_id)) if market_id is not None else None
            price_row = (exact_row or {}) if market_id is not None else (price_rows.get(sym) or {})
            if market_id is not None and str(price_row.get("symbol") or "").upper() != str(sym).upper():
                price_row = {}
            price = price_row.get("price")
            # The quote must come from the price row itself. The catalog is a
            # consistency check, never evidence for the unit of an older row.
            quote_currency = price_row.get("quote_currency")
            if market_id is None and quote_currency != quote_currencies.get(sym):
                price_row = {}
                price = None
                quote_currency = None
            observed_at = price_row.get("source_observed_at") if market_id is not None else price_row.get("observed_at")
            eur_price, valuation_source_at, fx_factor, fx_at = price_in_eur(
                price=price, price_at=observed_at, quote_currency=quote_currency,
                fx=fx_rates.get(str(quote_currency or "").upper()), now=valuation_now,
            )
            price_available = qty == 0 or eur_price is not None
            pos_val = qty * eur_price if eur_price is not None and qty != 0 else (0.0 if qty == 0 else None)
            unrealized = pos_val - invested if pos_val is not None else None
            bot_equity = cash + pos_val if pos_val is not None else None
            
            if not is_live:
                global_cash += cash
            global_invested += invested
            global_realized += realized
            if pos_val is not None:
                global_position_value += pos_val
            global_budget += budget
            
            if pos_val is not None:
                asset_values[sym] = asset_values.get(sym, 0.0) + pos_val
            
            bot_states.append({
                "bot_id": bot_id,
                "portfolio_initialized": bool(mapping["portfolio_initialized"]),
                "unverified_ledger": bool(mapping["unverified_ledger"]),
                "price_available": price_available,
                "price_quote_currency": quote_currency,
                "price_as_of": valuation_source_at if qty != 0 and price_available else None,
                "source_price_as_of": observed_at if qty != 0 else None,
                "fx_as_of": fx_at if qty != 0 else None,
                "fx_eur_per_unit": fx_factor if qty != 0 else None,
                "name": name,
                "symbol": sym,
                "cash": None if is_live else cash,
                "qty": qty,
                "invested": invested,
                "avg_entry": avg_entry,
                "realized_pnl": realized,
                "unrealized_pnl": unrealized,
                "position_value": pos_val,
                "equity": None if is_live else bot_equity,
                "budget_total": budget,
                "is_active": is_active,
                "is_live": is_live,
                "mode": mapping["mode"],
                "strategy_id": mapping["strategy_id"],
                "strategy_name": mapping["strategy_name"],
                "setup_id": mapping["setup_id"],
                "setup_name": mapping["setup_name"],
                "risk_profile": risk
            })
            
        valuation_available = bool(bot_states) and all(
            bot["portfolio_initialized"] and bot["price_available"] and not bot["unverified_ledger"]
            for bot in bot_states
        )
        global_equity = global_cash + global_position_value if valuation_available and not has_live_bot else None
        global_unrealized = global_position_value - global_invested if valuation_available else None
        
        allocations = {}
        if global_equity is not None and global_equity > 0:
            allocations["Cash"] = round((global_cash / global_equity) * 100, 2)
            for sym, val in asset_values.items():
                allocations[sym] = round((val / global_equity) * 100, 2)
        elif global_equity is not None:
            allocations["Cash"] = 100.0
            
        return {
            "read_at": datetime.now(timezone.utc),
            "global": {
                "total_equity": global_equity,
                "cash_balance": global_cash if valuation_available and not has_live_bot else None,
                "invested_value": global_invested if valuation_available else None,
                "current_position_value": global_position_value if valuation_available else None,
                "realized_pnl": global_realized if valuation_available else None,
                "unrealized_pnl": global_unrealized if valuation_available else None,
                "total_budget_limit": global_budget,
                "allocations_pct": allocations
            },
            "bots": bot_states
        }

    async def get_user_behavioral_signals(self, user_id: int) -> Dict[str, Any]:
        """
        Calculates user's real-time custom configuration metrics in a single query
        to measure their trading experience level behaviorally.
        """
        query = text("""
            SELECT 
                (SELECT COUNT(*) FROM setups WHERE user_id = :user_id) as setups_count,
                (SELECT COUNT(*) FROM strategies WHERE user_id = :user_id) as strategies_count,
                (SELECT COUNT(*) FROM bot_configs WHERE user_id = :user_id) as bots_count
        """)
        result = await self.session.execute(query, {"user_id": user_id})
        row = result.fetchone()
        
        setups = int(row[0] or 0)
        strategies = int(row[1] or 0)
        bots = int(row[2] or 0)
        total_actions = setups + strategies + bots
        
        # Determine behavioral level based on custom configurations
        if total_actions == 0:
            behavioral_level = "Novice (Uses default templates exclusively)"
        elif 1 <= total_actions <= 3:
            behavioral_level = "Intermediate (Has configured some custom setups, strategies or bots)"
        else:
            behavioral_level = "Experienced (Active usage of custom configurations and trading bots)"
            
        return {
            "setups_count": setups,
            "strategies_count": strategies,
            "bots_count": bots,
            "total_custom_configs": total_actions,
            "behavioral_level": behavioral_level
        }
