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
    assert "LIMIT 6" in sql
    assert params == {"user_id": 7, "asset": "BTC", "asset_prefix": "BTC/%"}
    assert payload["schema_name"] == "ConfirmedLessonsData"
    assert payload["data"].sample_count == 1
    lesson = payload["data"].lessons[0]
    assert lesson["symbol"] == "BTC"
    assert lesson["confirmed_lesson"]["confirmed_at"] == "2026-09-02T00:00:00+00:00"
    assert lesson["confirmed_lesson"]["lesson_text"] == "Wacht op de sluiting. Controleer risico."
    assert "read_confirmed_lessons" in FinnV2ToolRegistryService().ordered_tool_names()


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
                        execution_environment TEXT,exit_at TIMESTAMPTZ,input_revision INTEGER
                    )"""))
                    await connection.execute(text("""CREATE TEMP TABLE finn_trade_review_lessons (
                        review_id INTEGER,user_id INTEGER,status TEXT,evidence_revision INTEGER,
                        lesson_text TEXT,confirmed_at TIMESTAMPTZ
                    )"""))
                    await connection.execute(text("""INSERT INTO finn_trade_reviews
                        VALUES (1,7,'BTC',1,'paper',NOW(),1)"""))
                    await connection.execute(text("""INSERT INTO finn_trade_review_lessons
                        VALUES (1,7,'active',1,'bounded lesson',NOW())"""))
                    async with AsyncSession(bind=connection) as session:
                        adapter = ReviewToolAdapter(session)
                        assert (await adapter.confirmed_lessons(user_id=7, asset="BTC"))["data"].sample_count == 1
                        assert (await adapter.confirmed_lessons(user_id=7, asset="AAPL"))["data"].sample_count == 0
                        assert (await adapter.confirmed_lessons(user_id=7))["data"].sample_count == 1
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()

    asyncio.run(verify())
