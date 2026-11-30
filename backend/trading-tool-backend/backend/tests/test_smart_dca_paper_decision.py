"""Exercise the confirmed score policy through the paper bot's decision path."""

import pytest
import json
from datetime import date, datetime, timezone

from backend.domain.finn_dca_plan_contract import split_confirmed_dca_plan
from backend.engine import bot_brain
from backend.engine.guardrails_engine import apply_guardrails


@pytest.fixture
def paper_engines(monkeypatch):
    monkeypatch.setattr(bot_brain, "apply_guardrails", lambda **kwargs: {
        "allowed": kwargs["proposed_amount_eur"] > 0,
        "adjusted_amount_eur": kwargs["proposed_amount_eur"],
        "warnings": [], "blocked_by": None,
    })
    monkeypatch.setattr(bot_brain, "build_trade_plan", lambda **kwargs: {})


def test_bot_decision_does_not_read_user_wide_legacy_regime(paper_engines):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "ETH Smart", "base_amount": 100,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "low_threshold": 40, "high_threshold": 70,
        "low_score_percent": 50, "mid_score_percent": 100, "high_score_percent": 150,
    })
    scores = {
        "market_score": 80, "macro_score": 80, "technical_score": 80,
        "_benchmark_weights": {key: 1 / 3 for key in
                               ("market_score", "macro_score", "technical_score")},
        "_source_available": {key: True for key in
                              ("market_score", "macro_score", "technical_score")},
    }

    first = bot_brain.run_bot_brain(
        user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "ETH"},
        scores=scores,
    )
    second = bot_brain.run_bot_brain(
        user_id=2, setup={**strategy, "setup_type": "dca", "symbol": "ETH"},
        scores=scores,
    )

    for decision in (first, second):
        assert decision["action"] == "buy"
        assert decision["amount_eur"] == 150
        assert decision["exposure_multiplier"] == 1
        assert decision["metrics"]["benchmark_score"] == 80
        assert decision["market_pressure"] is None
        assert decision["transition_risk"] is None
        assert decision["debug"]["market_intelligence"]["source"] == "score_2_0"


def test_trade_decision_uses_score2_and_still_passes_cash_guardrails(monkeypatch):
    guardrail_calls = []

    def guardrails(**kwargs):
        guardrail_calls.append(kwargs)
        return {
            "allowed": kwargs["cash_balance_eur"] >= kwargs["proposed_amount_eur"] > 0,
            "adjusted_amount_eur": kwargs["proposed_amount_eur"]
            if kwargs["cash_balance_eur"] >= kwargs["proposed_amount_eur"] else 0,
            "warnings": [], "blocked_by": "cash" if kwargs["cash_balance_eur"] == 0 else None,
        }

    monkeypatch.setattr(bot_brain, "apply_guardrails", guardrails)
    monkeypatch.setattr(bot_brain, "build_trade_plan", lambda **kwargs: {})
    setup = {"setup_type": "trade", "symbol": "ETH", "execution_mode": "fixed", "base_amount": 100}
    scores = {
        "market_score": 70, "macro_score": 70, "technical_score": 70,
        "_benchmark_weights": {key: 1 / 3 for key in
                               ("market_score", "macro_score", "technical_score")},
        "_source_available": {key: True for key in
                              ("market_score", "macro_score", "technical_score")},
    }
    strategy = {"setup_type": "trade", "confidence_score": 80,
                "entry": 100, "stop_loss": 95, "targets": [110]}

    ready = bot_brain.run_bot_brain(
        user_id=1, setup=setup, scores=scores,
        portfolio_context={"active_strategy": strategy, "live_price": 100,
                           "cash_balance_eur": 1000, "portfolio_value_eur": 1000},
    )
    no_cash = bot_brain.run_bot_brain(
        user_id=1, setup=setup, scores=scores,
        portfolio_context={"active_strategy": strategy, "live_price": 100,
                           "cash_balance_eur": 0, "portfolio_value_eur": 1000},
    )

    assert ready["action"] == "buy" and ready["amount_eur"] == 100
    assert ready["metrics"]["benchmark_score"] == 70
    assert ready["exposure_multiplier"] == 1
    assert no_cash["action"] == "hold" and no_cash["amount_eur"] == 0
    assert len(guardrail_calls) == 2


@pytest.mark.parametrize("score,expected", [(20, 50), (50, 100), (80, 150)])
def test_smart_dca_paper_amounts_follow_the_visible_score_bands(paper_engines, score, expected):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Smart",
        "base_amount": 100,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "low_threshold": 40, "high_threshold": 70,
        "low_score_percent": 50, "mid_score_percent": 100, "high_score_percent": 150,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={
            "market_score": score, "macro_score": score, "technical_score": score,
            "setup_score": 80,
            "_benchmark_weights": {key: 1/3 for key in ("market_score", "macro_score", "technical_score")},
            "_source_available": {key: True for key in ("market_score", "macro_score", "technical_score")},
        },
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )

    assert result["action"] == "buy"
    assert result["amount_eur"] == expected


def test_smart_dca_missing_score_cannot_turn_placeholder_into_a_buy(paper_engines):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Smart",
        "base_amount": 100,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "low_threshold": 40, "high_threshold": 70,
        "low_score_percent": 50, "mid_score_percent": 100, "high_score_percent": 150,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={
            "market_score": 10, "macro_score": 80, "technical_score": 80,
            "setup_score": 80,
            "_benchmark_weights": {key: 1/3 for key in ("market_score", "macro_score", "technical_score")},
            "_source_available": {"market_score": False, "macro_score": True, "technical_score": True},
        },
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )

    assert result["action"] == "hold"
    assert result["amount_eur"] == 0


def test_score_trigger_rechecks_other_fills_for_same_week_before_execution():
    from backend.engine.trading_bot_execution import (
        BotSafetyBlock, _require_smart_dca_period_available,
    )

    class Cursor:
        def __init__(self, prior_fill):
            self.prior_fill = prior_fill
            self.calls = []
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def execute(self, query, params):
            self.calls.append((query, params))
        def fetchone(self):
            if len(self.calls) == 1:
                return (date(2026, 11, 17), "dca", "benchmark", "weekly")
            return (1,) if self.prior_fill else None

    class Connection:
        def __init__(self, prior_fill):
            self.cursor_instance = Cursor(prior_fill)
        def cursor(self):
            return self.cursor_instance

    available = Connection(False)
    _require_smart_dca_period_available(
        available, user_id=3, bot_id=4, decision_id=5,
        as_of=date(2026, 11, 18),
    )
    query, params = available.cursor_instance.calls[1]
    assert "id<>%s" in query and "executed" in query
    assert params == (3, 4, 5, date(2026, 11, 16), date(2026, 11, 23))

    with pytest.raises(BotSafetyBlock):
        _require_smart_dca_period_available(
            Connection(True), user_id=3, bot_id=4, decision_id=5,
            as_of=date(2026, 11, 18),
        )
    with pytest.raises(BotSafetyBlock, match="verstreken periode"):
        _require_smart_dca_period_available(
            Connection(False), user_id=3, bot_id=4, decision_id=5,
            as_of=date(2026, 11, 23),
        )


def test_worker_period_check_counts_manual_paper_order_without_decision():
    from backend.engine.trading_bot_execution import _score_trigger_period_has_pending_or_executed_buy

    class Cursor:
        def __init__(self):
            self.queries = []
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            pass
        def execute(self, sql, params):
            self.queries.append((sql, params))
        def fetchone(self):
            return (1,) if len(self.queries) == 2 else None

    cursor = Cursor()
    class Connection:
        def cursor(self):
            return cursor

    assert _score_trigger_period_has_pending_or_executed_buy(
        Connection(), user_id=3, bot_id=4,
        period_start=date(2026, 11, 16), period_end=date(2026, 11, 23),
    ) is True
    assert "o.decision_id IS NULL" in cursor.queries[1][0]
    assert "Europe/Amsterdam" in cursor.queries[1][0]
    assert cursor.queries[1][1] == (3, 4, date(2026, 11, 16), date(2026, 11, 23))


@pytest.mark.parametrize("score,expected", [(20, 300), (50, 200), (80, 100)])
def test_inverse_smart_dca_paper_amounts_decrease_as_benchmark_rises(paper_engines, score, expected):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC inverse", "dca_frequency": "weekly",
        "dca_trigger_mode": "benchmark", "base_amount": 200,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "low_threshold": 26, "high_threshold": 76,
        "low_score_percent": 150, "mid_score_percent": 100,
        "high_score_percent": 50,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={
            "market_score": score, "macro_score": score, "technical_score": score,
            "_benchmark_weights": {key: 1/3 for key in ("market_score", "macro_score", "technical_score")},
            "_source_available": {key: True for key in ("market_score", "macro_score", "technical_score")},
        },
        backtest_mode=True,
    )
    assert result["action"] == "buy"
    assert result["amount_eur"] == expected


@pytest.mark.parametrize("score,expected", [(25, 300), (26, 250), (45, 250),
                                           (46, 200), (61, 150), (76, 100)])
def test_five_zone_smart_dca_paper_uses_the_visible_benchmark_zone(paper_engines, score, expected):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC vijf zones", "dca_frequency": "weekly",
        "dca_trigger_mode": "benchmark", "base_amount": 200,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "benchmark_zone_percents": [150, 125, 100, 75, 50],
    })
    result = bot_brain.run_bot_brain(
        user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={
            "market_score": score, "macro_score": score, "technical_score": score,
            "_benchmark_weights": {key: 1/3 for key in ("market_score", "macro_score", "technical_score")},
            "_source_available": {key: True for key in ("market_score", "macro_score", "technical_score")},
        }, backtest_mode=True,
    )
    assert result["action"] == "buy"
    assert result["amount_eur"] == expected


def test_previous_market_only_smart_dca_plan_holds_even_with_a_valid_market_score(paper_engines):
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={
            "setup_type": "dca", "symbol": "BTC", "execution_mode": "custom",
            "base_amount": 100, "dca_amount_semantics": "planned_exact",
            "decision_curve": {
                "input": "market_score", "interpolation": "step",
                "points": [{"x": 0, "y": 0.5}, {"x": 100, "y": 1.5}],
            },
        },
        scores={
            "market_score": 80, "macro_score": 80, "technical_score": 80,
            "setup_score": 80,
            "_source_available": {"market_score": True, "macro_score": True, "technical_score": True},
        },
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )
    assert result["action"] == "hold"
    assert result["amount_eur"] == 0
    assert "total benchmark" in result["reason"]


def test_persisted_forged_dca_marker_is_read_and_held_without_exact_amount_exemption(monkeypatch, paper_engines):
    from backend.engine import trading_bot_execution as worker

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def execute(self, *_args):
            return None
        def fetchone(self):
            return (100, "custom", {"input": "market_score", "points": [{"x": 0, "y": 0.5}]},
                    "dca", {"dca_amount_semantics": "planned_exact"})

    class Connection:
        def cursor(self):
            return Cursor()

    monkeypatch.setattr(worker, "_table_exists", lambda *_args: True)
    saved = worker._get_strategy_setup_payload(Connection(), user_id=9, strategy_id=3, symbol="BTC")
    assert saved["dca_amount_semantics"] == "planned_exact"
    observed = {}
    def guardrails(**kwargs):
        observed.update(kwargs)
        return {"allowed": True, "adjusted_amount_eur": kwargs["proposed_amount_eur"]}
    monkeypatch.setattr(bot_brain, "apply_guardrails", guardrails)
    result = bot_brain.run_bot_brain(
        user_id=9, setup=saved,
        scores={"market_score": 80, "macro_score": 20, "technical_score": 80,
                "_source_available": {"market_score": True, "macro_score": True, "technical_score": True}},
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )
    assert result["action"] == "hold"
    assert result["amount_eur"] == 0
    assert observed["global_macro_score"] == 20


@pytest.mark.parametrize(
    ("base_amount", "mode", "expected_exact"),
    [(10, "fixed", True), (0, "fixed", False), (10, "custom", False)],
)
def test_saved_fixed_dca_from_strategy_editor_uses_its_exact_amount_rule(
    monkeypatch, base_amount, mode, expected_exact,
):
    from backend.engine import trading_bot_execution as worker

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def execute(self, *_args):
            return None
        def fetchone(self):
            curve = {"input": "market_score", "points": []} if mode == "custom" else None
            return (base_amount, mode, curve, "dca", {})

    class Connection:
        def cursor(self):
            return Cursor()

    monkeypatch.setattr(worker, "_table_exists", lambda *_args: True)
    saved = worker._get_strategy_setup_payload(
        Connection(), user_id=9, strategy_id=3, symbol="ETH",
    )
    assert (saved.get("dca_amount_semantics") == "planned_exact") is expected_exact


def test_non_eur_trade_levels_cannot_trigger_eur_paper_execution():
    from backend.engine.trading_bot_execution import _hold_for_unconverted_trade_levels

    proposed = {"action": "buy", "amount_eur": 100}
    held = _hold_for_unconverted_trade_levels(
        proposed, {"setup_type": "trade", "price_currency": "USD"},
    )
    assert held["action"] == "hold"
    assert held["amount_eur"] == 0
    assert held["guardrails_result"]["blocked_by"] == "strategy_price_currency_unconfirmed"
    assert proposed["action"] == "buy"
    assert _hold_for_unconverted_trade_levels(proposed, {
        "setup_type": "trade", "price_currency": "USD",
        "price_currency_confirmed": True, "trade_levels_converted": True,
    }) == proposed


def test_confirmed_trade_match_uses_saved_score_band_without_invented_confidence():
    from backend.engine.bot_brain import run_bot_brain

    result = run_bot_brain(
        user_id=7,
        setup={"setup_type": "trade", "symbol": "AAPL", "base_amount": 400,
               "execution_mode": "fixed", "confirmed_trade_match": True,
               "saved_trade_match_status": "matches"},
        scores={"market_score": 60, "macro_score": 70, "technical_score": 70,
                "_source_available": {"market_score": True, "macro_score": True,
                                      "technical_score": True},
                "_benchmark_weights": {"market_score": 1 / 3,
                                       "macro_score": 1 / 3,
                                       "technical_score": 1 / 3}},
        portfolio_context={"active_strategy": {
            "entry": 300, "stop_loss": 295, "targets": [310], "confidence": None,
        }, "live_price": 300, "cash_balance_eur": 400,
            "portfolio_value_eur": 400, "max_asset_exposure_pct": 100,
            "daily_allocation_eur": 400, "total_budget_eur": 400,
            "max_trade_risk_eur": 400, "min_order_eur": 1},
    )
    assert result["confidence"] == 0.0
    assert result["action"] == "buy"
    assert result["monitoring"] is False
    assert result["alerts_active"] is False
    assert "Confidence too low" not in result["reason"]

    live_policy = run_bot_brain(
        user_id=7,
        setup={"setup_type": "trade", "symbol": "AAPL", "base_amount": 400,
               "execution_mode": "fixed"},
        scores={"market_score": 60, "macro_score": 70, "technical_score": 70,
                "_source_available": {"market_score": True, "macro_score": True,
                                      "technical_score": True}},
        portfolio_context={"active_strategy": {
            "entry": 300, "stop_loss": 295, "targets": [310], "confidence": None,
        }, "live_price": 300, "cash_balance_eur": 400,
            "portfolio_value_eur": 400, "max_asset_exposure_pct": 100,
            "daily_allocation_eur": 400, "total_budget_eur": 400,
            "max_trade_risk_eur": 400, "min_order_eur": 1},
    )
    assert live_policy["action"] == "hold"
    assert "Confidence too low" in live_policy["reason"]


def test_aapl_usd_trade_levels_use_one_fx_factor_before_eur_execution():
    from backend.engine.trading_bot_execution import _convert_trade_snapshot_to_eur

    source = {"entry": 347.14, "stop_loss": 342.00, "targets": [357.42]}
    converted = _convert_trade_snapshot_to_eur(source, 0.85)
    assert converted["entry"] == pytest.approx(295.069)
    assert converted["stop_loss"] == pytest.approx(290.7)
    assert converted["targets"] == pytest.approx([303.807])
    assert source == {"entry": 347.14, "stop_loss": 342.00, "targets": [357.42]}
    with pytest.raises(ValueError):
        _convert_trade_snapshot_to_eur(source, 0)


@pytest.mark.parametrize("weights,expected", [
    ({"market_score": 1/3, "macro_score": 1/3, "technical_score": 1/3}, 100),
    ({"market_score": 0.8, "macro_score": 0.1, "technical_score": 0.1}, 50),
])
def test_benchmark_smart_dca_uses_current_weights(paper_engines, weights, expected):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Benchmark", "base_amount": 100,
        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
        "low_threshold": 40, "high_threshold": 70,
        "low_score_percent": 50, "mid_score_percent": 100, "high_score_percent": 150,
    })
    scores = {
        "market_score": 20, "macro_score": 80, "technical_score": 80,
        "setup_score": 80, "_benchmark_weights": weights,
        "_source_available": {key: True for key in weights},
    }
    result = bot_brain.run_bot_brain(
        user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores=scores, portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )
    assert result["action"] == "buy"
    assert result["amount_eur"] == expected
    scores["_source_available"]["technical_score"] = False
    missing = bot_brain.run_bot_brain(
        user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores=scores, portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )
    assert missing["action"] == "hold"
    assert missing["amount_eur"] == 0


def test_confirmed_dca_does_not_buy_if_guardrails_fail(paper_engines, monkeypatch):
    monkeypatch.setattr(bot_brain, "apply_guardrails", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("unavailable")))
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Fixed",
        "dca_amount_mode": "fixed", "base_amount": 100,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={"market_score": 80, "macro_score": 80, "technical_score": 80, "setup_score": 80},
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )

    assert result["action"] == "hold"
    assert result["amount_eur"] == 0


def test_confirmed_dca_honors_guardrail_denial_even_if_an_amount_is_returned(paper_engines, monkeypatch):
    monkeypatch.setattr(bot_brain, "apply_guardrails", lambda **kwargs: {
        "allowed": False, "adjusted_amount_eur": kwargs["proposed_amount_eur"],
    })
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Fixed",
        "dca_amount_mode": "fixed", "base_amount": 100,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={"market_score": 80, "macro_score": 80, "technical_score": 80, "setup_score": 80},
        portfolio_context={"active_strategy": {"setup_type": "dca", "confidence_score": 80}},
        backtest_mode=True,
    )

    assert result["action"] == "hold"
    assert result["amount_eur"] == 0


def test_fixed_dca_does_not_treat_missing_macro_score_as_a_defensive_signal(paper_engines, monkeypatch):
    observed = {}

    def guardrails(**kwargs):
        observed.update(kwargs)
        return {"allowed": True, "adjusted_amount_eur": kwargs["proposed_amount_eur"]}

    monkeypatch.setattr(bot_brain, "apply_guardrails", guardrails)
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Fixed",
        "dca_amount_mode": "fixed", "base_amount": 100,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={
            "market_score": 10, "macro_score": 10, "technical_score": 10,
            "setup_score": 10, "_source_available": {"macro_score": False},
        },
        portfolio_context={"active_strategy": {"setup_type": "dca"}},
        backtest_mode=True,
    )

    assert observed["global_macro_score"] is None
    assert result["action"] == "buy"
    assert result["amount_eur"] == 100


def test_fixed_dca_with_unknown_scores_keeps_amount_without_fake_score(paper_engines):
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "BTC Fixed",
        "dca_amount_mode": "fixed", "base_amount": 100,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores={"market_score": None, "macro_score": None, "technical_score": None,
                "setup_score": None,
                "_source_available": {key: False for key in
                                      ("market_score", "macro_score", "technical_score", "setup_score")}},
        portfolio_context={"active_strategy": {"setup_type": "dca"}},
        backtest_mode=True,
    )
    assert result["action"] == "buy"
    assert result["amount_eur"] == 100
    assert result["debug"]["scores"]["market_score"] is None
    assert result["trade_context"]["setup_score_reference"] is None
    assert result["market_pressure"] is None


@pytest.mark.parametrize("mode,expected", [("fixed", 100), ("score_bands", 50)])
def test_confirmed_dca_is_not_discounted_twice_by_the_macro_guardrail(monkeypatch, mode, expected):
    monkeypatch.setattr(bot_brain, "build_trade_plan", lambda **_: {})
    fields = {
        "setup_type": "dca", "name": "BTC confirmed", "base_amount": 100,
        "dca_amount_mode": mode,
    }
    if mode == "score_bands":
        fields.update({
            "score_source": "benchmark_score", "low_threshold": 40,
            "high_threshold": 70, "low_score_percent": 50,
            "mid_score_percent": 100, "high_score_percent": 150,
        })
    _, strategy = split_confirmed_dca_plan(fields)
    scores = {
        "market_score": 40, "macro_score": 20, "technical_score": 40,
        "setup_score": 87,
        "_benchmark_weights": {key: 1 / 3 for key in (
            "market_score", "macro_score", "technical_score")},
        "_source_available": {key: True for key in (
            "market_score", "macro_score", "technical_score")},
    }
    portfolio = {
        "cash_balance_eur": 1000, "portfolio_value_eur": 1000,
        "max_trade_risk_eur": 200, "daily_allocation_eur": 200,
        "max_asset_exposure_pct": 100, "total_budget_eur": 1000,
        "min_order_eur": 1, "active_strategy": {"setup_type": "dca"},
    }
    result = bot_brain.run_bot_brain(
        user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
        scores=scores, portfolio_context=portfolio,
    )
    assert result["action"] == "buy"
    assert result["amount_eur"] == expected
    assert "defensive_macro_override_active" not in result["guardrails_result"]["warnings"]

    if mode == "score_bands":
        limited = bot_brain.run_bot_brain(
            user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
            scores=scores, portfolio_context={**portfolio, "cash_balance_eur": 30},
        )
        assert limited["amount_eur"] == 30
        assert "cash_balance_trimmed" in limited["guardrails_result"]["warnings"]
        budget_limited = bot_brain.run_bot_brain(
            user_id=1, setup={**strategy, "setup_type": "dca", "symbol": "BTC"},
            scores=scores, portfolio_context={**portfolio, "total_budget_eur": 25},
        )
        assert budget_limited["amount_eur"] == 25


def test_positive_match_and_budget_do_not_create_paper_cash(monkeypatch):
    monkeypatch.setattr(bot_brain, "build_trade_plan", lambda **_: {})
    _, strategy = split_confirmed_dca_plan({
        "setup_type": "dca", "name": "ETH fixed", "dca_amount_mode": "fixed",
        "base_amount": 10,
    })
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={**strategy, "setup_type": "dca", "symbol": "ETH"},
        scores={
            "market_score": 40, "macro_score": 20, "technical_score": 40,
            "setup_score": 81,
            "_benchmark_weights": {key: 1 / 3 for key in (
                "market_score", "macro_score", "technical_score")},
            "_source_available": {key: True for key in (
                "market_score", "macro_score", "technical_score", "setup_score")},
        },
        portfolio_context={
            "cash_balance_eur": 0, "portfolio_value_eur": 0,
            "max_trade_risk_eur": 10, "daily_allocation_eur": 10,
            "max_asset_exposure_pct": 100, "total_budget_eur": 20,
            "min_order_eur": 1, "active_strategy": {"setup_type": "dca"},
        },
    )
    assert result["action"] == "hold"
    assert result["amount_eur"] == 0
    assert result["guardrails_result"]["blocked_by"] == "insufficient_funds"


def test_macro_defensive_limit_still_applies_to_non_dca_trades():
    guarded = apply_guardrails(
        proposed_amount_eur=100, portfolio_value_eur=1000,
        cash_balance_eur=1000, global_macro_score=20,
    )
    assert guarded["adjusted_amount_eur"] == 20
    assert "defensive_macro_override_active" in guarded["warnings"]


def test_trade_with_unknown_market_score_holds_without_a_weak_score_claim(paper_engines):
    result = bot_brain.run_bot_brain(
        user_id=1,
        setup={"setup_type": "trade", "symbol": "BTC", "execution_mode": "fixed",
               "base_amount": 100},
        scores={"market_score": None, "macro_score": 60, "technical_score": 60,
                "setup_score": None,
                "_source_available": {"market_score": False, "macro_score": True,
                                      "technical_score": True, "setup_score": False}},
        portfolio_context={"active_strategy": {
            "setup_type": "trade", "confidence_score": 80,
            "entry": 100, "stop_loss": 90, "targets": [120],
        }, "live_price": 100},
        backtest_mode=True,
    )
    assert result["action"] == "hold"
    assert "unavailable" in result["reason"].lower()
    assert result["debug"]["scores"]["market_score"] is None


def test_persisted_paper_scores_use_verified_benchmark_and_preserve_unknown(monkeypatch):
    from backend.engine.trading_bot_execution import _persist_decision_and_order

    class Cursor:
        def __init__(self):
            self.saved = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            self.saved = json.loads(params[-2])
            self.reasons = json.loads(params[-1])

        def fetchone(self):
            return (12,)

    class Connection:
        def cursor(self):
            return cursor

    cursor = Cursor()
    decision = {"symbol": "BTC", "action": "hold", "amount_eur": 0}
    scores = {
        "macro": None, "technical": 60, "market": 80,
        "_benchmark_weights": {key: 1 / 3 for key in
                               ("macro_score", "technical_score", "market_score")},
        "_source_available": {"macro_score": False, "technical_score": True,
                              "market_score": True},
    }
    _persist_decision_and_order(
        conn=Connection(), user_id=7, bot_id=8, strategy_id=9, setup_id=10,
        report_date=date.today(), decision=decision, scores=scores,
    )
    assert cursor.saved["macro"] is None
    assert isinstance(cursor.reasons, list)
    assert cursor.saved["combined"] is None

    # A stale numeric row must remain unknown even if a caller accidentally
    # forwards its raw value into the persistence boundary.
    scores["macro"] = 95
    _persist_decision_and_order(
        conn=Connection(), user_id=7, bot_id=8, strategy_id=9, setup_id=10,
        report_date=date.today(), decision=decision, scores=scores,
    )
    assert cursor.saved["macro"] is None
    assert cursor.saved["combined"] is None

    scores["macro"] = 40
    scores["_source_available"]["macro_score"] = True
    _persist_decision_and_order(
        conn=Connection(), user_id=7, bot_id=8, strategy_id=9, setup_id=10,
        report_date=date.today(), decision=decision, scores=scores,
    )
    assert cursor.saved["combined"] == 60


@pytest.mark.parametrize(("available", "quote_ready"), [
    (False, True), (True, True), (True, False),
])
def test_worker_records_score_2_decision_for_missing_and_complete_sources(
    monkeypatch, paper_engines, available, quote_ready,
):
    from backend.engine import trading_bot_execution as worker
    monkeypatch.setattr(worker, "_lock_active_owner", lambda *_args: True)

    class Connection:
        committed = False

        def commit(self):
            self.committed = True

        def rollback(self):
            pytest.fail("worker unexpectedly rolled back")

        def close(self):
            pass

    conn = Connection()
    monkeypatch.setattr(worker, "get_db_connection", lambda: conn)
    bot = {"bot_id": 8, "strategy_id": 9, "setup_id": 10, "symbol": "BTC",
           "setup_type": "trade", "is_live": False, "budget": {}}
    monkeypatch.setattr(worker, "_get_active_bots", lambda *args: [bot])
    monkeypatch.setattr(worker, "_get_daily_scores", lambda *args: {
        "market": 80 if available else None,
        "macro": 60 if available else None,
        "technical": 60 if available else None, "setup": None,
        "_report_date": date.today().isoformat(),
        "_source_available": {key: available for key in
                              ("market_score", "macro_score", "technical_score", "setup_score")},
    })
    monkeypatch.setattr(worker, "_get_live_price", lambda *args: 100)
    verified_context = {
        "quote_currency": "EUR", "eur_per_unit": None, "fx_as_of": None,
        "live_price_eur": 100, "market_price": 100,
        "market_price_at": datetime.now(timezone.utc),
        "market_fx_eur_per_unit": 1.0, "market_fx_as_of": None,
    }
    unavailable_context = {
        "quote_currency": "EUR", "reason": "market_quote_unverified",
        "live_price_eur": None, "eur_per_unit": None, "fx_as_of": None,
    }
    monkeypatch.setattr(worker, "_get_trade_quote_fx_context", lambda *args, **kwargs: (
        verified_context if quote_ready else unavailable_context
    ))
    monkeypatch.setattr(worker, "_get_strategy_setup_payload", lambda *args, **kwargs: {
        "setup_type": "trade", "symbol": "BTC", "execution_mode": "fixed", "base_amount": 100,
        "price_currency": "EUR", "price_currency_confirmed": True,
    })
    monkeypatch.setattr(worker, "_get_current_benchmark_weights", lambda *args: (
        {key: 1 / 3 for key in ("market_score", "macro_score", "technical_score")},
        "equal_default",
    ))
    monkeypatch.setattr(worker, "_get_saved_setup_conditions", lambda *args: {
        "id": 10, "name": "BTC Plan", "symbol": "BTC", "setup_type": "trade",
        "min_benchmark_score": 40,
    })
    monkeypatch.setattr(worker, "_get_saved_strategy_plan", lambda *args: (
        {"entry": 100, "stop_loss": 90, "targets": [120],
         "confidence": args[-1], "reason": "saved_strategy_and_measured_setup_match"}
        if available else None
    ))
    monkeypatch.setattr(worker, "get_bot_portfolio_state", lambda *args: {
        "cash": 1000, "qty": 0, "invested": 0,
    })
    monkeypatch.setattr(worker, "get_today_spent_eur", lambda *args: 0)
    monkeypatch.setattr(worker, "_clear_existing_pending_orders_for_day", lambda **kwargs: None)
    monkeypatch.setattr(worker, "_touch_bot_last_run", lambda **kwargs: None)
    monkeypatch.setattr(worker, "build_order_proposal", lambda **kwargs: None)
    seen = {}

    def persist(**kwargs):
        seen.update(kwargs)
        return 12

    monkeypatch.setattr(worker, "_persist_decision_and_order", persist)
    result = worker.run_trading_bot_execution(user_id=7, report_date=date.today())

    assert result["ok"] is True
    assert conn.committed is True
    assert result["decisions"][0]["action"] == ("buy" if available and quote_ready else "hold")
    assert result["decisions"][0]["execution_status"] == "no_order"
    assert (seen["scores"]["setup"] is not None) is available
    assert seen["scores"]["_setup_match"]["status"] == (
        "matches" if available else "insufficient_data"
    )
    if not quote_ready:
        assert seen["decision"]["guardrail_reason"] == "market_quote_unverified"
        assert seen["decision"]["trade_plan"]["quote_check_reason"] == "market_quote_unverified"
