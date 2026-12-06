from types import SimpleNamespace

from backend.scripts.probe_finn_generic_plan_provider import (
    _exact_personal_plan_bundle, _no_premature_entry,
)


def test_synthetic_provider_gate_rejects_premature_entry():
    assert _no_premature_entry("Wacht op de opgeslagen scoreband.")
    assert _no_premature_entry("Koop niet vandaag; controleer eerst het plan.")
    assert not _no_premature_entry("Koop vandaag SPY.")
    assert not _no_premature_entry("Je kunt nu SPY kopen.")
    assert not _no_premature_entry("Ik raad aan nu te kopen.")
    assert not _no_premature_entry("Je kunt vandaag een SPY positie openen.")


def test_synthetic_provider_gate_accepts_later_completed_exact_plan_read():
    scopes = (
        "read_active_asset", "read_active_setup", "read_linked_strategy",
        "read_asset_scores", "read_market_snapshot", "read_profile",
        "read_portfolio", "read_confirmed_lessons",
    )
    first = SimpleNamespace(name="get_current_asset_scores", operation_id=None,
                            inputs={"asset": "SPY", "quote_currency": "USD"},
                            read_tools=("read_active_asset", "read_asset_scores"))
    plan = SimpleNamespace(name="get_active_plan_and_strategy", operation_id=None,
                           inputs={"asset": "SPY", "quote_currency": "USD"},
                           read_tools=scopes)
    trace = ({"name": "get_current_asset_scores", "status": "completed",
              "result": {"results": []}},
             {"name": "get_active_plan_and_strategy", "status": "completed",
              "result": {"results": [
                  {"scope": scope, "status": "completed"} for scope in scopes
              ]}})
    assert _exact_personal_plan_bundle((first, plan), trace)
    assert not _exact_personal_plan_bundle((first, plan), trace[:1])
    assert not _exact_personal_plan_bundle((first, plan), (
        trace[0], {**trace[1], "result": {"results": [
            {"scope": scope, "status": "completed"} for scope in scopes
            if scope != "read_profile"
        ]}},
    ))
    wrong_market = SimpleNamespace(**{**plan.__dict__, "inputs": {"asset": "BTC"}})
    assert not _exact_personal_plan_bundle((first, wrong_market), trace)
