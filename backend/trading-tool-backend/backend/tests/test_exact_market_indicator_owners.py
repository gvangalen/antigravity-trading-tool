import asyncio
from types import SimpleNamespace

from backend.services.exact_market_indicator_service import ExactMarketIndicatorService


def test_exact_pair_live_rsi_uses_persisted_provider_symbol(monkeypatch):
    from backend.services import exact_market_indicator_service as module
    from datetime import datetime, timezone

    observed_at = datetime.now(timezone.utc)
    seen = []

    async def reading(_service, asset):
        seen.append(asset)
        return {"value": 14.91, "observed_at": observed_at}

    monkeypatch.setattr(module.TechnicalDataService, "_rsi_from_live_market_candles", reading)
    market = SimpleNamespace(asset_symbol="BTC", provider="binance", provider_symbol="BTCEUR",
                             venue="BINANCE", quote_currency="EUR")
    result = asyncio.run(ExactMarketIndicatorService(SimpleNamespace())._live_rsi_reading(market))

    assert result == {"value": 14.91, "observed_at": observed_at}
    assert seen[0].provider_symbol == "BTCEUR"
    assert seen[0].quote_currency == "EUR"


def test_exact_pair_rsi_overrides_only_its_own_value_and_source_time(monkeypatch):
    from backend.services import exact_market_indicator_service as module
    from datetime import datetime, timedelta, timezone

    old_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    trade_at = datetime.now(timezone.utc)
    latest = SimpleNamespace(price=100.0, volume=1.0, change_24h=2.0,
                             source_observed_at=trade_at.replace(tzinfo=None))
    prior = SimpleNamespace(price=90.0, high=91.0, low=89.0, source_observed_at=old_at)

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def scalars(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    class Session:
        calls = 0

        async def execute(self, _statement):
            self.calls += 1
            return Result([latest] if self.calls == 1 else [prior])

    monkeypatch.setattr(module, "calculate_exact_market_technical",
                        lambda _candles: {"rsi": 50.0, "macd": 1.0})
    service = ExactMarketIndicatorService(Session())
    market = SimpleNamespace(id=23)

    _, technical, _, moments = asyncio.run(service._source_values(
        market, include_live_rsi=True,
        live_rsi_reading={"value": 14.91, "observed_at": trade_at}))
    assert technical == {"rsi": 14.91, "macd": 1.0}
    assert moments == {"_default": old_at, "rsi": trade_at}


def test_exact_pair_rsi_does_not_reuse_old_value_when_venue_read_fails(monkeypatch):
    from backend.services import exact_market_indicator_service as module
    from datetime import datetime, timezone

    old_at = datetime.now(timezone.utc).replace(tzinfo=None)
    latest = SimpleNamespace(price=100.0, volume=1.0, change_24h=2.0,
                             source_observed_at=old_at)
    prior = SimpleNamespace(price=90.0, high=91.0, low=89.0, source_observed_at=old_at)

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def scalars(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    class Session:
        calls = 0

        async def execute(self, _statement):
            self.calls += 1
            return Result([latest] if self.calls == 1 else [prior])

    monkeypatch.setattr(module, "calculate_exact_market_technical",
                        lambda _candles: {"rsi": 50.0, "macd": 1.0})
    service = ExactMarketIndicatorService(Session())

    _, technical, _, moment = asyncio.run(service._source_values(SimpleNamespace(id=23), include_live_rsi=True))
    assert technical == {"macd": 1.0}
    assert moment == old_at


def test_exact_pair_materialize_keeps_individual_indicator_source_times(monkeypatch):
    from backend.services import exact_market_indicator_service as module
    from datetime import datetime, timedelta, timezone

    trade_at = datetime.now(timezone.utc)
    completed_at = trade_at.replace(tzinfo=None) - timedelta(days=1)
    written = []

    class Session:
        async def execute(self, _statement, _params):
            return None

        async def commit(self):
            pass

    service = ExactMarketIndicatorService(Session())
    async def configured(_market, _owner_ids, *, only_owner):
        return {7: {"market": set(), "technical": {"rsi", "macd"}}}
    async def sources(_market, *, include_live_rsi, live_rsi_reading):
        assert include_live_rsi is True
        assert live_rsi_reading["observed_at"] == trade_at
        return {}, {"rsi": 14.91, "macd": 1.0}, None, {
            "_default": completed_at, "rsi": trade_at,
        }
    async def upsert(_model, *, name, observed_at, **_kwargs):
        written.append((name, observed_at))
    async def to_thread(_func, *_args, **_kwargs):
        return {"score": 50}
    service._configured_owners = configured
    service._source_values = sources
    service._upsert_reading = upsert
    monkeypatch.setattr(module.asyncio, "to_thread", to_thread)

    asyncio.run(service.materialize(
        SimpleNamespace(id=23, asset_symbol="BTC"),
        live_rsi_reading={"value": 14.91, "observed_at": trade_at}))
    assert sorted(written) == sorted([("rsi", trade_at), ("macd", completed_at)])


def test_watched_pair_inherits_owner_indicators_without_setup():
    statements = []

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def all(self):
            return self.rows

        def scalars(self):
            return self

    class Session:
        async def execute(self, statement, _params=None):
            statements.append(str(statement))
            if len(statements) == 1:
                return Result([(7,)])
            if len(statements) == 2:
                return Result([])
            if len(statements) == 3:
                return Result([(7,)])
            return Result([SimpleNamespace(user_id=7, symbol="BTC", category="market",
                                           indicator="price", market_id=None, enabled=True)])

    market = SimpleNamespace(id=73, asset_symbol="BTC", quote_currency="USDT")
    owners = asyncio.run(ExactMarketIndicatorService(Session())._configured_owners(market))

    assert "watchlists WHERE market_id" in statements[0]
    assert "w.market_id IS NULL" in statements[0]
    assert "a.quote_currency = :quote_currency" in statements[0]
    assert "manual_trade_temporary_v1" in statements[2]
    assert owners == {7: {"market": {"price"}, "technical": set()}}


def test_global_pair_sweep_excludes_temporary_qa_owner():
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def all(self):
            return self.rows

    class Session:
        calls = 0

        async def execute(self, _statement, _params=None):
            self.calls += 1
            return Result([(9,)]) if self.calls == 1 else Result([])

    session = Session()
    market = SimpleNamespace(id=73, asset_symbol="BTC", quote_currency="USDT")
    owners = asyncio.run(ExactMarketIndicatorService(session)._configured_owners(market))
    assert owners == {}
    assert session.calls == 3


def test_owner_repair_materializes_only_requested_owner(monkeypatch):
    from backend.services import exact_market_indicator_service as module

    locks = []

    class Session:
        async def execute(self, statement, params):
            locks.append((str(statement), params))

        async def commit(self):
            pass

    service = ExactMarketIndicatorService(Session())
    written = []

    async def configured(_market, _owner_ids, *, only_owner):
        assert only_owner is True
        return {
            7: {"market": {"price"}, "technical": set()},
            8: {"market": {"price"}, "technical": set()},
        }

    async def source_values(_market, *, include_live_rsi, live_rsi_reading):
        assert include_live_rsi is False
        assert live_rsi_reading is None
        from datetime import datetime, timezone
        return {"price": 100.0}, {}, datetime.now(timezone.utc), None

    async def upsert(_model, *, user_id, **_kwargs):
        written.append(user_id)

    async def to_thread(_func, *_args, **_kwargs):
        return {"score": 50}

    service._configured_owners = configured
    service._source_values = source_values
    service._upsert_reading = upsert
    monkeypatch.setattr(module.asyncio, "to_thread", to_thread)

    result = asyncio.run(service.materialize(
        SimpleNamespace(id=23, asset_symbol="BTC"), owner_ids={7}, only_owner=True))

    assert result["owners"] == [7]
    assert result["written"] == 1
    assert written == [7]
    assert "pg_advisory_xact_lock" in locks[0][0]
    assert locks[0][1]["market_id"] == 23


def test_older_owner_repair_cannot_replace_newer_shared_quote_reading():
    from datetime import datetime, timezone
    from backend.infrastructure.models import MarketDataIndicator

    newer = datetime(2026, 11, 9, 21, 10, tzinfo=timezone.utc).replace(tzinfo=None)
    older = datetime(2026, 11, 9, 21, 5, tzinfo=timezone.utc).replace(tzinfo=None)
    existing = SimpleNamespace(value=101.0, score=60, source_observed_at=newer)
    statements = []

    class Result:
        def scalars(self):
            return self

        def first(self):
            return existing

    class Session:
        async def execute(self, statement):
            statements.append(str(statement))
            return Result()

    service = ExactMarketIndicatorService(Session())
    asyncio.run(service._upsert_reading(
        MarketDataIndicator, market=SimpleNamespace(id=23, asset_symbol="BTC"),
        user_id=7, name="change_24h", value=99.0, observed_at=older.replace(tzinfo=timezone.utc),
        scored={"score": 20},
    ))

    assert "FOR UPDATE" in statements[0]
    assert existing.value == 101.0
    assert existing.score == 60
    assert existing.source_observed_at == newer


def test_exact_pair_rsi_upsert_normalizes_trade_time_for_naive_database_row():
    from backend.infrastructure.models import TechnicalDataIndicator
    from datetime import datetime, timedelta, timezone

    old_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    trade_at = datetime.now(timezone.utc)
    existing = SimpleNamespace(value=30.0, score=40, source_observed_at=old_at)

    class Result:
        def scalars(self):
            return self

        def first(self):
            return existing

    class Session:
        async def execute(self, _statement):
            return Result()

    asyncio.run(ExactMarketIndicatorService(Session())._upsert_reading(
        TechnicalDataIndicator, market=SimpleNamespace(id=23, asset_symbol="BTC"),
        user_id=7, name="rsi", value=14.91, observed_at=trade_at,
        scored={"score": 20},
    ))
    assert existing.value == 14.91
    assert existing.source_observed_at == trade_at.replace(tzinfo=None)


def test_owner_repair_queries_only_the_requested_owners_config():
    statements = []

    class Result:
        def scalars(self):
            return self

        def all(self):
            return []

    class Session:
        async def execute(self, statement, _params=None):
            statements.append(str(statement))
            return Result()

    service = ExactMarketIndicatorService(Session())
    owners = asyncio.run(service._configured_owners(
        SimpleNamespace(id=23, asset_symbol="BTC"), {7}, only_owner=True))

    assert len(statements) == 1
    assert "user_indicator_configs.user_id IN" in statements[0]
    assert owners == {7: {"market": set(), "technical": set()}}


def test_parallel_first_materializations_serialize_on_pair_lock(monkeypatch):
    from backend.services import exact_market_indicator_service as module
    from datetime import datetime

    pair_lock = asyncio.Lock()
    rows = []

    class Session:
        async def execute(self, statement, params):
            assert "pg_advisory_xact_lock" in str(statement)
            assert params["market_id"] == 23
            await pair_lock.acquire()

        async def commit(self):
            pair_lock.release()

    async def configured(_market, _owner_ids, *, only_owner):
        return {7: {"market": {"price"}, "technical": set()}}

    async def source_values(_market, *, include_live_rsi, live_rsi_reading):
        assert include_live_rsi is False
        assert live_rsi_reading is None
        return {"price": 100.0}, {}, datetime(2026, 11, 9, 21, 10), None

    async def upsert(_model, **_kwargs):
        exists = bool(rows)
        await asyncio.sleep(0.01)
        if not exists:
            rows.append("price")

    async def to_thread(_func, *_args, **_kwargs):
        return {"score": 50}

    monkeypatch.setattr(module.asyncio, "to_thread", to_thread)

    async def run_one():
        service = ExactMarketIndicatorService(Session())
        service._configured_owners = configured
        service._source_values = source_values
        service._upsert_reading = upsert
        return await service.materialize(
            SimpleNamespace(id=23, asset_symbol="BTC"), owner_ids={7}, only_owner=True)

    async def run_both():
        return await asyncio.gather(run_one(), run_one())

    first, second = asyncio.run(run_both())
    assert first["written"] == second["written"] == 1
    assert rows == ["price"]
