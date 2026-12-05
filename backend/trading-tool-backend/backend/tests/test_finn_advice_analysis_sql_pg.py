"""Optional local PostgreSQL check of the exact closed-trade advice projection.

Run with FINN_SQL_PG_INTEGRATION=1. All rows live in transaction-scoped temp
tables; no product or QA account tables are read or written.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from backend.infrastructure.database import sync_engine
from backend.services.finn_trade_review_service import _ADVICE_OUTCOME_SQL


@pytest.mark.skipif(os.getenv("FINN_SQL_PG_INTEGRATION") != "1", reason="local PostgreSQL only")
def test_closed_paper_advice_projection_owner_pair_order_and_chronology():
    assert sync_engine.url.host in {"127.0.0.1", "localhost", "::1"}
    now = datetime.now(timezone.utc).replace(microsecond=0)
    decision_at = now - timedelta(hours=2)
    order_at = now - timedelta(hours=1)
    entry_at = now - timedelta(minutes=45)
    exit_at = now - timedelta(minutes=15)
    with sync_engine.connect() as conn, conn.begin():
        ddl = [
            "CREATE TEMP TABLE finn_trade_reviews (id integer, user_id integer, bot_id integer, opening_ledger_id integer, symbol text, execution_environment text, entry_at timestamptz, exit_at timestamptz) ON COMMIT DROP",
            "CREATE TEMP TABLE bot_ledger (id integer, user_id integer, bot_id integer, order_id integer, entry_type text, symbol text, market_id integer) ON COMMIT DROP",
            "CREATE TEMP TABLE bot_orders (id integer, user_id integer, bot_id integer, market_id integer, symbol text, side text, status text, execution_environment text, created_at timestamp without time zone) ON COMMIT DROP",
            "CREATE TEMP TABLE trading_markets (id integer, asset_symbol text, quote_currency text) ON COMMIT DROP",
            "CREATE TEMP TABLE finn_advice_trade_links (user_id integer, order_id integer, market_id integer, decision_id integer) ON COMMIT DROP",
            "CREATE TEMP TABLE finn_advice_decisions (id integer, user_id integer, market_id integer, trading_pair text, choice text, decided_at timestamptz, advice_snapshot text) ON COMMIT DROP",
        ]
        for statement in ddl:
            conn.exec_driver_sql(statement)
        conn.execute(text("INSERT INTO finn_trade_reviews VALUES (1,77,9,10,'BTC','paper',:entry,:exit)"), {"entry": entry_at, "exit": exit_at})
        conn.exec_driver_sql("INSERT INTO bot_ledger VALUES (10,77,9,20,'execute','BTC',NULL)")
        conn.execute(text("INSERT INTO bot_orders VALUES (20,77,9,100,'BTC','buy','filled','paper',:created)"), {"created": order_at.replace(tzinfo=None)})
        conn.exec_driver_sql("INSERT INTO trading_markets VALUES (100,'BTC','USDT'), (101,'BTC','EUR')")
        conn.exec_driver_sql("INSERT INTO finn_advice_trade_links VALUES (77,20,100,30)")
        conn.execute(text("INSERT INTO finn_advice_decisions VALUES (30,77,100,'BTC/USDT','consider',:decided,'Bekijk de opgeslagen voorwaarden')"), {"decided": decision_at})

        query = text("SELECT " + _ADVICE_OUTCOME_SQL + " AS evidence FROM finn_trade_reviews WHERE id=1 AND user_id=:user_id")

        def projection(user_id=77):
            return conn.execute(query, {"user_id": user_id}).scalar_one_or_none()

        found = projection()
        assert found is not None
        assert found["choice"] == "consider"
        assert found["trading_pair"] == "BTC/USDT"
        assert found["advice_excerpt"] == "Bekijk de opgeslagen voorwaarden"
        assert datetime.fromisoformat(found["decided_at"]) == decision_at
        assert projection(78) is None

        negative_updates = [
            ("finn_advice_decisions", "trading_pair='BTC/EUR'"),
            ("finn_advice_decisions", "user_id=78"),
            ("finn_advice_decisions", "market_id=101"),
            ("finn_advice_decisions", "choice='other'"),
            ("finn_advice_decisions", "decided_at=TIMESTAMPTZ '2100-01-01'"),
            ("finn_advice_trade_links", "market_id=101"),
            ("bot_ledger", "entry_type='fee'"),
            ("bot_ledger", "market_id=101"),
            ("bot_ledger", "symbol='ETH'"),
            ("bot_orders", "side='sell'"),
            ("bot_orders", "status='pending'"),
            ("bot_orders", "execution_environment='live'"),
            ("bot_orders", "symbol='ETH'"),
            ("bot_orders", "created_at=TIMESTAMP '2000-01-01'"),
            ("finn_trade_reviews", "execution_environment='live'"),
        ]
        for table, assignment in negative_updates:
            conn.exec_driver_sql(f"SAVEPOINT negative_case")
            conn.exec_driver_sql(f"UPDATE {table} SET {assignment}")
            assert projection() is None, (table, assignment)
            conn.exec_driver_sql("ROLLBACK TO SAVEPOINT negative_case")
            conn.exec_driver_sql("RELEASE SAVEPOINT negative_case")
