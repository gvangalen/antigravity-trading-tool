"""Durable, owner-bound confirmed reflections exposed to FINN."""

import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.services.finn_v2_tool_adapters.review_tool_adapter import ReviewToolAdapter
from backend.services.finn_v2_tool_registry_service import FinnV2ToolRegistryService


def test_confirmed_lessons_read_is_registered_and_bounded_to_owner_active_revision(monkeypatch):
    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "all")
    seen = []
    row = SimpleNamespace(_mapping={
        "review_id": 12, "symbol": "BTC", "bot_id": 9,
        "execution_environment": "paper",
        "exit_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
        "lesson_text": "Wacht op de sluiting.\nControleer risico.",
        "confirmed_at": datetime(2026, 9, 2, tzinfo=timezone.utc),
    })

    async def execute(query, params):
        seen.append((str(query), params))
        return SimpleNamespace(fetchall=lambda: [row])

    adapter = ReviewToolAdapter(SimpleNamespace(execute=AsyncMock(side_effect=execute)))
    payload = asyncio.run(adapter.confirmed_lessons(user_id=7, asset="BTC"))
    sql, params = seen[0]
    assert "l.user_id=:user_id" in sql
    assert "r.user_id=l.user_id" in sql
    assert "l.status='active'" in sql
    assert "l.evidence_revision=r.input_revision" in sql
    assert "CAST(:asset AS TEXT) IS NULL OR UPPER(r.symbol)=:asset" in sql
    assert "opening.id=r.opening_ledger_id" in sql
    assert "opening.bot_id=r.bot_id" in sql
    assert "o.bot_id=r.bot_id" in sql
    assert "opening.entry_type='execute'" in sql
    assert "opening.market_id IS NULL OR opening.market_id=o.market_id" in sql
    assert "o.market_id" in sql
    assert "UPPER(m.quote_currency)=:pair_quote" in sql
    assert "LIMIT 6" in sql
    assert params == {"user_id": 7, "asset": "BTC", "asset_prefix": "BTC/%",
                      "pair": None, "pair_asset": None, "pair_quote": None}
    assert payload["schema_name"] == "ConfirmedLessonsData"
    assert payload["data"].sample_count == 1
    lesson = payload["data"].lessons[0]
    assert lesson["symbol"] == "BTC"
    assert lesson["trading_pair"] is None
    assert lesson["confirmed_lesson"]["confirmed_at"] == "2026-09-02T00:00:00+00:00"
    assert lesson["confirmed_lesson"]["lesson_text"] == "Wacht op de sluiting. Controleer risico."
    assert "read_confirmed_lessons" in FinnV2ToolRegistryService().ordered_tool_names()


def test_confirmed_lessons_rejects_pair_asset_conflict_before_database(monkeypatch):
    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "all")
    session = SimpleNamespace(execute=AsyncMock())
    adapter = ReviewToolAdapter(session)
    with pytest.raises(LookupError, match="conflicting_trading_pair"):
        asyncio.run(adapter.confirmed_lessons(user_id=7, asset="BTC", pair="ETH/EUR"))
    session.execute.assert_not_awaited()


def test_confirmed_lessons_rollout_off_never_reads_database(monkeypatch):
    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "off")
    session = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(LookupError, match="trade_review_disabled"):
        asyncio.run(ReviewToolAdapter(session).confirmed_lessons(user_id=7))
    session.execute.assert_not_awaited()


def test_confirmed_lessons_allowlist_is_owner_scoped(monkeypatch):
    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "allowlist")
    monkeypatch.setenv("FINN_TRADE_REVIEW_USER_IDS", "8")
    session = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(LookupError, match="trade_review_disabled"):
        asyncio.run(ReviewToolAdapter(session).confirmed_lessons(user_id=7))
    session.execute.assert_not_awaited()


def test_confirmed_lessons_asset_parameter_on_real_postgres(monkeypatch):
    url = os.getenv("FINN_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("isolated PostgreSQL URL not configured")
    monkeypatch.setenv("FINN_TRADE_REVIEW_ROLLOUT", "all")

    async def verify():
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                transaction = await connection.begin()
                try:
                    await connection.execute(text("""CREATE TEMP TABLE finn_trade_reviews (
                        id INTEGER PRIMARY KEY,user_id INTEGER,symbol TEXT,bot_id INTEGER,
                        execution_environment TEXT,exit_at TIMESTAMPTZ,input_revision INTEGER,
                        opening_ledger_id INTEGER
                    )"""))
                    await connection.execute(text("""CREATE TEMP TABLE finn_trade_review_lessons (
                        review_id INTEGER,user_id INTEGER,status TEXT,evidence_revision INTEGER,
                        lesson_text TEXT,confirmed_at TIMESTAMPTZ
                    )"""))
                    await connection.execute(text("""CREATE TEMP TABLE bot_ledger (
                        id INTEGER PRIMARY KEY,user_id INTEGER,order_id INTEGER,
                        bot_id INTEGER,symbol TEXT,market_id INTEGER,entry_type TEXT
                    )"""))
                    await connection.execute(text("""CREATE TEMP TABLE bot_orders (
                        id INTEGER PRIMARY KEY,user_id INTEGER,market_id INTEGER,
                        bot_id INTEGER,execution_environment TEXT
                    )"""))
                    await connection.execute(text("""CREATE TEMP TABLE trading_markets (
                        id INTEGER PRIMARY KEY,asset_symbol TEXT,quote_currency TEXT
                    )"""))
                    await connection.execute(text("""INSERT INTO finn_trade_reviews
                        VALUES (1,7,'BTC',1,'paper',NOW(),1,101),
                               (2,7,'BTC',2,'paper',NOW(),1,102),
                               (3,8,'BTC',3,'paper',NOW(),1,103),
                               (4,7,'BTC',4,'paper',NOW(),1,104),
                               (5,7,'BTC',5,'paper',NOW(),1,105),
                               (6,7,'BTC',6,'paper',NOW(),1,106),
                               (7,7,'BTC',7,'paper',NOW(),1,107),
                               (8,7,'BTC/EUR',8,'paper',NOW(),1,108)"""))
                    await connection.execute(text("""INSERT INTO finn_trade_review_lessons
                        VALUES (1,7,'active',1,'USDT lesson',NOW()),
                               (2,7,'active',1,'EUR lesson',NOW()),
                               (3,8,'active',1,'other owner',NOW()),
                               (4,7,'active',1,'wrong ledger bot',NOW()),
                               (5,7,'active',1,'wrong order bot',NOW()),
                               (6,7,'active',1,'wrong ledger symbol',NOW()),
                               (7,7,'active',1,'wrong ledger market',NOW()),
                               (8,7,'active',1,'wrong review pair',NOW())"""))
                    await connection.execute(text("""INSERT INTO bot_ledger
                        VALUES (101,7,201,1,'BTC',301,'execute'),
                               (102,7,202,2,'BTC',302,'execute'),
                               (103,8,203,3,'BTC',301,'execute'),
                               (104,7,204,99,'BTC',301,'execute'),
                               (105,7,205,5,'BTC',301,'execute'),
                               (106,7,206,6,'ETH',301,'execute'),
                               (107,7,207,7,'BTC',302,'execute'),
                               (108,7,208,8,'BTC/EUR',301,'execute')"""))
                    await connection.execute(text("""INSERT INTO bot_orders
                        VALUES (201,7,301,1,'paper'),(202,7,302,2,'paper'),
                               (203,8,301,3,'paper'),(204,7,301,4,'paper'),
                               (205,7,301,99,'paper'),(206,7,301,6,'paper'),
                               (207,7,301,7,'paper'),(208,7,301,8,'paper')"""))
                    await connection.execute(text("""INSERT INTO trading_markets
                        VALUES (301,'BTC','USDT'),(302,'BTC','EUR')"""))
                    async with AsyncSession(bind=connection) as session:
                        adapter = ReviewToolAdapter(session)
                        assert (await adapter.confirmed_lessons(user_id=7, asset="BTC"))["data"].sample_count == 5
                        assert (await adapter.confirmed_lessons(user_id=7, asset="AAPL"))["data"].sample_count == 0
                        assert (await adapter.confirmed_lessons(user_id=7))["data"].sample_count == 5
                        usdt = (await adapter.confirmed_lessons(user_id=7, asset="BTC", pair="BTC/USDT"))["data"].lessons
                        eur = (await adapter.confirmed_lessons(user_id=7, asset="BTC", pair="BTC/EUR"))["data"].lessons
                        assert [row["confirmed_lesson"]["lesson_text"] for row in usdt] == ["USDT lesson"]
                        assert [row["confirmed_lesson"]["lesson_text"] for row in eur] == ["EUR lesson"]
                        assert usdt[0]["trading_pair"] == "BTC/USDT"
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()

    asyncio.run(verify())
