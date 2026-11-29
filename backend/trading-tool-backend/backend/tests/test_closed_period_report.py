from datetime import date

import pytest

from backend.services import finn_unified_report_service as reports


def _snapshot(observed_at, score):
    return {
        "observed_at": observed_at,
        "content_locale": "nl",
        "report_v2": {
            "version": 2,
            "portfolio": {"paper": {"valuation_status": "available"},
                          "live": {"valuation_status": "unavailable"}},
            "automation": {"bots": [{"bot_id": 17, "bot_name": "Paper BTC",
                                      "trading_pair": "BTC/USDT", "symbol": "BTC",
                                      "is_active": True, "is_live": False}]},
            "plans": [{"symbol": "BTC", "pair": "BTC/USDT", "market_id": 2,
                       "setups": [{"id": 9, "name": "BTC-plan", "timeframe": "1D",
                                   "setup_type": "trade", "min_benchmark_score": 55}],
                       "strategies": [], "matches": []}],
        },
        "assets": [{"symbol": "BTC", "pair": "BTC/USDT", "market_id": 2,
                    "market_session_at_report": "not_applicable",
                    "score_report_date": "2026-11-29", "score_status": "available",
                    "component_source_status": {"market_score": "fresh", "macro_score": "fresh",
                                                "technical_score": "fresh"},
                    "reported_scores": {"market_score": 40, "macro_score": 50,
                                        "technical_score": 60},
                    "benchmark_score": score, "configured_indicators": {},
                    "verified_indicator_evidence": {}, "market_snapshot": {},
                    "matches": []}],
    }


def test_closed_week_uses_only_frozen_daily_evidence(monkeypatch):
    async def reject_live_context(*_args, **_kwargs):
        raise AssertionError("closed report must not load current owner state")

    monkeypatch.setattr(reports, "_load_context", reject_live_context)
    monkeypatch.setattr(reports, "ask_gpt_json", lambda **_kwargs: {})
    daily = [
        {"report_date": "2026-11-24", "snapshot": _snapshot("2026-11-24T17:00:00+00:00", 42)},
        {"report_date": "2026-11-29", "snapshot": _snapshot("2026-11-29T17:00:00+00:00", 47)},
    ]
    result = reports.generate_weekly_report_sections(
        7, as_of_date=date(2026, 11, 29), daily_snapshots=daily,
    )
    frozen = result["score_source_snapshot"]
    period = frozen["report_v2"]
    assert period["period_start"] == "2026-11-23"
    assert period["period_end"] == "2026-11-29"
    assert period["comparison"]["period_complete"] is True
    assert period["comparison"]["coverage_through"] == "2026-11-29"
    assert period["comparison"]["coverage_through_at"] == "2026-11-29T17:00:00+00:00"
    assert period["comparison"]["included_dates"] == ["2026-11-24", "2026-11-29"]
    assert frozen["assets"][0]["benchmark_score"] == 47
    assert period["plans"][0]["setups"][0]["name"] == "BTC-plan"
    assert period["automation"]["bots"][0]["bot_name"] == "Paper BTC"
    assert "actueel" not in result["executive_summary"].lower()


def test_closed_period_rejects_missing_frozen_daily_evidence():
    with pytest.raises(ValueError, match="closed_period_daily_evidence_missing"):
        reports.generate_monthly_report_sections(
            7, as_of_date=date(2026, 11, 30), daily_snapshots=[],
        )
