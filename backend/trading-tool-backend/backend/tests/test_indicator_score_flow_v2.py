"""The selected indicator, its personal rule, and the category use one value."""

from datetime import datetime, timedelta, timezone

from backend.utils import scoring_utils
from backend.utils import scoring_engine
from backend.schemas.technical_data_schema import TechnicalDataResponse
from backend.utils.market_interpreter import normalize_market_value, normalize_market_value_with_history


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.connection.executed.append((sql, params))
        if "SELECT indicator FROM (" in sql and "FROM user_indicator_configs" in sql:
            self.rows = [("dxy",), ("fear_greed_index",)]
        elif "FROM macro_data" in sql and "source_observed_at::date" in sql:
            now = datetime.now(timezone.utc)
            self.rows = [((now - timedelta(days=index)).date(), value)
                         for index, value in enumerate((90, 95, 100, 105, 110))]
        elif "SELECT DISTINCT ON" in sql:
            now = datetime.now(timezone.utc)
            self.rows = [("dxy", 100, now), ("fear_greed_index", 30, now)]
        elif "SELECT id, config_json, priority FROM user_indicator_configs" in sql:
            indicator = params[-1]
            if indicator == "dxy":
                rules = [
                    {"range_min": lower, "range_max": upper, "score": score}
                    for lower, upper, score in (
                        (0, 20, 10), (20, 40, 25), (40, 60, 80),
                        (60, 80, 75), (80, 100, 100),
                    )
                ]
                self.rows = [(1, {"score_mode": "custom", "weight": 2, "rules": rules}, 100)]
            else:
                self.rows = [(2, {"score_mode": "standard", "weight": 1}, 100)]
        elif "FROM macro_indicator_rules" in sql:
            self.rows = [
                (index, "fear_greed_index", lower, upper, score, None, None,
                 None, "standard", True, 1, None)
                for index, (lower, upper, score) in enumerate(
                    ((0, 20, 10), (20, 40, 25), (40, 60, 50),
                     (60, 80, 75), (80, 100, 100)), 1
                )
            ]
        else:
            raise AssertionError(sql)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    def __init__(self):
        self.executed = []

    def cursor(self):
        return _Cursor(self)

    def close(self):
        pass


def test_personal_indicator_rules_feed_weighted_macro_score(monkeypatch):
    monkeypatch.setattr(scoring_utils, "get_db_connection", _Connection)

    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="BTC")

    assert result["source_status"] == "available"
    assert result["scores"]["dxy"]["value"] == 100
    assert result["scores"]["dxy"]["normalized_value"] == 50
    assert result["scores"]["dxy"]["score"] == 80
    assert result["scores"]["dxy"]["weight"] == 2
    assert result["scores"]["fear_greed_index"]["score"] == 25
    assert result["total_score"] == 62


def test_macro_score_reads_only_the_selected_assets_observations(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(scoring_utils, "get_db_connection", lambda: connection)

    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="AAPL")

    assert result["source_status"] == "available"
    source_reads = [(sql, params) for sql, params in connection.executed
                    if "SELECT DISTINCT ON" in sql and "FROM macro_data" in sql
                    and "SELECT DISTINCT ON (name) name, value, source_observed_at" in sql]
    assert len(source_reads) == 1
    sql, params = source_reads[0]
    assert "WHERE user_id = %s AND symbol = %s" in sql
    assert "source_observed_at DESC NULLS LAST" in sql
    assert "timestamp DESC NULLS LAST, id DESC" in sql
    assert params == (7, "AAPL")


def test_macro_normalization_does_not_borrow_other_assets_history():
    from backend.utils.macro_interpreter import normalize_macro_value_with_history

    class HistoryCursor:
        def __init__(self):
            self.query = None
            self.params = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, params):
            self.query = query
            self.params = params

        def fetchall(self):
            today = datetime.now(timezone.utc).date()
            if "AND symbol = %s" in self.query and self.params[1] == "AAPL":
                return [(today - timedelta(days=1), 102.3)]
            return [(today - timedelta(days=day), 100.0 + day) for day in range(1, 6)]

    cursor = HistoryCursor()
    connection = type("Connection", (), {"cursor": lambda self: cursor})()
    normalized = normalize_macro_value_with_history(
        connection, 7, "dxy", 102.3, symbol="AAPL",
    )

    assert normalized is None
    assert "WHERE user_id = %s AND symbol = %s" in cursor.query
    assert cursor.params == (7, "AAPL", "dxy")


def test_generated_bucket_is_not_decision_grade(monkeypatch):
    monkeypatch.setattr(scoring_engine, "fetch_rules_for_indicator",
                        lambda *_args, **_kwargs: scoring_engine._fallback_fixed_rules("dxy"))
    scored = scoring_engine.score_indicator(_Connection(), "macro", "dxy", 50, 7, "BTC")
    assert scored["rule_origin"] == "generated_fallback"
    assert scored["score"] is None

    monkeypatch.setattr(scoring_utils, "score_indicator", lambda **_kwargs: scored)
    monkeypatch.setattr(scoring_utils, "get_db_connection", _Connection)
    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="BTC")
    assert result["source_status"] == "missing_rule"
    assert result["total_score"] is None


def test_legacy_interpreters_do_not_turn_a_missing_rule_into_ten(monkeypatch):
    from backend.utils import market_interpreter, macro_interpreter, technical_interpreter

    for module, function, indicator, value in (
        (market_interpreter, market_interpreter.interpret_market_indicator, "price", 100),
        (macro_interpreter, macro_interpreter.interpret_macro_indicator, "dxy", 102.25),
    ):
        monkeypatch.setattr(module, "get_score_rule_from_db", lambda *_args, **_kwargs: {"score": None})
        assert function(indicator, value, 7)["score"] is None

    from backend.utils import db, scoring_engine
    class Connection:
        def close(self):
            pass
    monkeypatch.setattr(db, "get_db_connection", lambda: Connection())
    monkeypatch.setattr(scoring_engine, "fetch_rules_for_indicator", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(scoring_engine, "score_indicator", lambda *_args, **_kwargs: {"score": None})
    assert technical_interpreter.interpret_technical_indicator_db("rsi", 58.33, 7)["score"] is None


def test_technical_readback_accepts_a_measured_indicator_without_score():
    row = TechnicalDataResponse(
        indicator="rsi", waarde=58.33, score=None, advies="onbekend",
        uitleg="Geen vastgelegde scoreregel voor deze indicator.",
        timestamp=datetime.now(timezone.utc),
    )
    assert row.score is None


def test_absolute_macro_level_without_dated_history_is_not_scored(monkeypatch):
    class ShortHistoryConnection(_Connection):
        def cursor(self):
            cursor = super().cursor()
            original = cursor.execute

            def execute(sql, params):
                original(sql, params)
                if "FROM macro_data" in sql and "source_observed_at::date" in sql:
                    cursor.rows = cursor.rows[:2]

            cursor.execute = execute
            return cursor

    monkeypatch.setattr(scoring_utils, "get_db_connection", ShortHistoryConnection)
    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="BTC")
    assert "dxy" not in result["scores"]
    assert result["scores"]["fear_greed_index"]["score"] == 25
    assert result["total_score"] is None
    assert result["source_status"] == "insufficient_indicator_history"


def test_market_change_keeps_direction_before_rule_bucket_selection():
    assert normalize_market_value("change_24h", -10) == 25
    assert normalize_market_value("change_24h", 0) == 50
    assert normalize_market_value("change_24h", 10) == 75


def test_missing_selected_indicator_does_not_reweight_category(monkeypatch):
    class MissingConnection(_Connection):
        def cursor(self):
            cursor = super().cursor()
            original = cursor.execute

            def execute(sql, params):
                original(sql, params)
                if ("FROM macro_data" in sql and "SELECT DISTINCT ON" in sql
                        and "source_observed_at::date" not in sql):
                    cursor.rows = cursor.rows[:1]

            cursor.execute = execute
            return cursor

    monkeypatch.setattr(scoring_utils, "get_db_connection", MissingConnection)

    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="BTC")

    assert result["source_status"] == "missing_or_stale_indicator"
    assert result["scores"]["dxy"]["score"] == 80
    assert result["total_score"] is None


def test_all_selected_indicator_readings_stale_report_source_status(monkeypatch):
    class StaleConnection(_Connection):
        def cursor(self):
            cursor = super().cursor()
            original = cursor.execute

            def execute(sql, params):
                original(sql, params)
                if ("FROM macro_data" in sql and "SELECT DISTINCT ON" in sql
                        and "source_observed_at::date" not in sql):
                    old = datetime.now(timezone.utc) - timedelta(days=30)
                    cursor.rows = [(name, value, old) for name, value, _ in cursor.rows]

            cursor.execute = execute
            return cursor

    monkeypatch.setattr(scoring_utils, "get_db_connection", StaleConnection)

    result = scoring_utils.generate_scores_db("macro", user_id=7, symbol="BTC")

    assert result["scores"] == {}
    assert result["total_score"] is None
    assert result["source_status"] == "missing_or_stale_indicator"


def test_absolute_market_price_and_volume_need_asset_history():
    class HistoryCursor:
        def __init__(self, rows):
            self.rows = rows

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, sql, params):
            assert params == ("BTC",)
            assert "FROM market_data" in sql

        def fetchall(self):
            return [(value,) for value in self.rows]

    class HistoryConnection:
        def __init__(self, rows):
            self.rows = rows

        def cursor(self):
            return HistoryCursor(self.rows)

    assert normalize_market_value_with_history(
        HistoryConnection([40_000, 50_000, 60_000, 70_000, 80_000]),
        "BTC", "price", 60_000,
    ) == 50
    assert normalize_market_value_with_history(
        HistoryConnection([100, 100, 100, 100, 100]), "BTC", "volume", 150,
    ) == 75
    assert normalize_market_value_with_history(
        HistoryConnection([60_000]), "BTC", "price", 60_000,
    ) is None


def test_snapshot_is_invalid_after_rule_or_source_changes():
    now = datetime.now(timezone.utc)
    observed = now - timedelta(minutes=5)
    saved = {"rsi": {"value": 48, "source_observed_at": observed.isoformat(),
                     "rule_origin": "system_template"}}
    readings = [("rsi", 48, observed)]

    assert scoring_utils.score_snapshot_is_current(
        "technical", "BTC", [("rsi", now - timedelta(minutes=2))],
        readings, saved, now,
    ) is True
    assert scoring_utils.score_snapshot_is_current(
        "technical", "BTC", [("rsi", now - timedelta(minutes=2))],
        readings, {"rsi": {"value": 48, "source_observed_at": observed.isoformat()}}, now,
    ) is False
    assert scoring_utils.score_snapshot_is_current(
        "technical", "BTC", [("rsi", now + timedelta(seconds=1))],
        readings, saved, now,
    ) is False
    assert scoring_utils.score_snapshot_is_current(
        "technical", "BTC", [("rsi", now - timedelta(minutes=2))],
        [("rsi", 49, observed)], saved, now,
    ) is False
    assert scoring_utils.score_snapshot_diagnosis(
        "technical", "BTC", [("rsi", now - timedelta(minutes=2))],
        [("rsi", 49, observed)], saved, now,
    ) == "score_rebuild_pending"
    assert scoring_utils.score_snapshot_diagnosis(
        "technical", "BTC", [("rsi", now - timedelta(minutes=2))],
        [("rsi", 48, now - timedelta(days=5))], saved, now,
    ) == "stale_source"
