"""Exercise the manual-order repository against the real bot_orders column contract."""

import asyncio
from datetime import datetime, timezone

from sqlalchemy import create_engine, event, text

from backend.infrastructure.repositories.bot_repository import BotRepository


def test_paper_order_insert_and_replay_use_canonical_bot_orders_columns():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _sqlite_now(connection, _record):
        connection.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())

    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE bot_orders (
                id INTEGER PRIMARY KEY, user_id INTEGER, bot_id INTEGER,
                decision_id INTEGER, symbol TEXT, market_id INTEGER, side TEXT, order_type TEXT,
                quote_amount_eur NUMERIC, estimated_price_eur NUMERIC,
                estimated_qty NUMERIC, executed_price_eur NUMERIC,
                executed_qty NUMERIC, status TEXT, created_at TEXT,
                updated_at TEXT, idempotency_key TEXT,
                execution_environment TEXT, exchange_name TEXT, exchange_order_id TEXT
            )
        """))
        connection.execute(text("CREATE TABLE bot_configs (id INTEGER, user_id INTEGER, market_id INTEGER)"))
        connection.execute(text("INSERT INTO bot_configs (id, user_id, market_id) VALUES (9, 7, 43)"))
        connection.execute(text("""
            CREATE UNIQUE INDEX uq_manual_order_owner_key
            ON bot_orders(user_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
        """))

        class Session:
            async def execute(self, query, parameters):
                return connection.execute(query, parameters)

        repo = BotRepository(Session())

        async def exercise():
            first = await repo.create_manual_order(
                7, 9, "BTC", "buy", 0.9975, 100,
                idempotency_key="same-paper-order", quote_amount_eur=100, status="filled",
            )
            second = await repo.create_manual_order(
                7, 9, "BTC", "buy", 0.9975, 100,
                idempotency_key="same-paper-order", quote_amount_eur=100, status="filled",
            )
            row = await repo.get_manual_order_by_idempotency_key(7, "same-paper-order")
            return first, second, row

        first, second, row = asyncio.run(exercise())
        assert first == (second[0], True)
        assert second == (first[0], False)
        assert row["quantity"] == 0.9975
        assert row["limit_price"] == 100
        assert row["quote_amount_eur"] == 100
        stored = connection.execute(text("""
            SELECT executed_qty, executed_price_eur, status, market_id FROM bot_orders WHERE id=:id
        """), {"id": first[0]}).one()
        assert tuple(stored) == (0.9975, 100, "filled", 43)


def test_paper_execution_ledger_keeps_the_order_pair():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _sqlite_now(connection, _record):
        connection.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())

    with engine.begin() as connection:
        connection.execute(text("""CREATE TABLE bot_orders (
            id INTEGER PRIMARY KEY, user_id INTEGER, bot_id INTEGER, market_id INTEGER
        )"""))
        connection.execute(text("""CREATE TABLE bot_ledger (
            id INTEGER PRIMARY KEY, user_id INTEGER, bot_id INTEGER, order_id INTEGER,
            symbol TEXT, market_id INTEGER, entry_type TEXT, cash_delta_eur NUMERIC,
            qty_delta NUMERIC, price_eur NUMERIC, fill_sequence INTEGER,
            valuation_version INTEGER, ts TEXT
        )"""))
        connection.execute(text("""CREATE UNIQUE INDEX uq_execute_ledger
            ON bot_ledger (user_id, order_id, entry_type, fill_sequence)
            WHERE entry_type = 'execute' AND order_id IS NOT NULL"""))
        connection.execute(text("""INSERT INTO bot_orders
            (id, user_id, bot_id, market_id) VALUES (17, 7, 9, 43)"""))

        class LedgerSession:
            async def execute(self, query, parameters):
                # The portfolio update has its own tests. Run the ledger SQL
                # against a real table to check persisted pair lineage.
                if "INSERT INTO bot_portfolios" in str(query):
                    return None
                return connection.execute(query, parameters)

        repo = BotRepository(LedgerSession())
        asyncio.run(repo.insert_bot_ledger(7, 9, 17, "BTC", -5, 0.00005, 100000))
        asyncio.run(repo.insert_bot_ledger(7, 9, 17, "BTC", -5, 0.00005, 100000))
        rows = connection.execute(text("""SELECT user_id, bot_id, order_id,
            market_id, entry_type FROM bot_ledger""")).all()
        assert [tuple(row) for row in rows] == [(7, 9, 17, 43, "execute")]
