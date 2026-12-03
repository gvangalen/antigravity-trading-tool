"""Durable, owner-bound confirmed reflections exposed to FINN."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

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
    assert ":asset IS NULL OR UPPER(r.symbol)=:asset" in sql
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
