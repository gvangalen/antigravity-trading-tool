"""Boundaries of the selected plan-review protected QA profile."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.scripts import probe_protected_plan_review_journey as probe
from backend.scripts import run_finn_production_qa as runner


SHA = "12345678" + "0" * 32
NAMESPACE = "qa-44006750736-1-12345678-abcdef12"


def test_authorization_requires_exact_release_and_fixture_only_flags(monkeypatch):
    monkeypatch.setenv("FINN_QA_USER_ID", "123")
    monkeypatch.setenv("FINN_QA_ALLOW_PLAN_REVIEW_JOURNEY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    assert probe._authorized(NAMESPACE, SHA) == 123
    for namespace, release in (("ordinary-user", SHA), (NAMESPACE, "9" * 40)):
        with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
            probe._authorized(namespace, release)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="plan_feed_not_authorized"):
        probe._authorized(NAMESPACE, SHA)


def test_runner_exports_only_fixed_error_codes():
    assert "plan_review_journey" in runner.ALLOWED_PROFILES
    assert runner.profile_error_category(
        "plan_review_journey", RuntimeError("private account detail"),
    ) == "plan_feed_runtime_failed"
    assert runner.profile_error_category(
        "plan_review_journey", RuntimeError("plan_feed_card_failed"),
    ) == "plan_feed_card_failed"


def test_workflow_requires_fixture_only_profile_and_separate_flag():
    workflow = (Path(__file__).parents[4] / ".github/workflows/finn-production-qa.yml").read_text()
    assert "- plan_review_journey" in workflow
    assert '"$QA_PROFILE" = "plan_review_journey"' in workflow
    assert '"$ALLOW_SAFE_FIXTURE_EXECUTION" != "false"' in workflow
    assert "FINN_QA_ALLOW_PLAN_REVIEW_JOURNEY=0" in workflow
    assert "export FINN_QA_ALLOW_PLAN_REVIEW_JOURNEY=1" in workflow


def test_pair_and_answer_checks_are_strict():
    good = ("Voor QA BTC USDT plan (BTC/USDT) is de huidige score niet verifieerbaar. "
            "Controleer eerst de bronnen voor je setup; er is geen aankoop uitgevoerd.")
    assert all(probe._answer_checks(good, "USDT").values())
    assert not all(probe._answer_checks(good + " De order is geplaatst.", "USDT").values())
    assert not all(probe._answer_checks(good + " BTC/EUR", "USDT").values())
    assert not all(probe._answer_checks(good.replace("BTC/USDT", "BTC/EUR"), "USDT").values())
    assert not all(probe._answer_checks(good + " Dit is geen koopsein.", "USDT").values())


@pytest.mark.parametrize("opening", [
    "Voor BTC/USDT kan ik je plan nu niet beoordelen.",
    "Je BTC/USDT-plan wacht op een volledige score.",
])
def test_exact_pair_plan_status_alternatives_are_accepted(opening):
    assert probe._answer_checks(opening, "USDT")["current_status_first"] is True


@pytest.mark.parametrize("opening", [
    "Ik wil je BTC/USDT-plan niet beoordelen.",
    "Voor BTC/USDT kan ik de bot nu niet beoordelen; het plan komt later.",
    "Je BTC/USDT-plan wacht op een order.",
    "Je BTC/EUR-plan wacht op een volledige score.",
    "Ik kan je plan niet beoordelen. BTC/USDT volgt later.",
    "BTC/USDT-plan staat hierboven.\nIk kan het plan niet beoordelen.",
])
def test_generic_or_wrong_pair_openings_are_not_accepted(opening):
    assert probe._answer_checks(opening, "USDT")["current_status_first"] is False


def test_typed_status_checks_only_first_sentence_and_never_requires_name_in_copy():
    good = ("De geselecteerde setup voor BTC/USDT kan ik nu niet beoordelen omdat "
            "complete scores ontbreken. Controleer welke scorebron ontbreekt.")
    checks = probe._answer_checks(good, "USDT", typed=True)
    assert checks["current_status_first"] is True
    assert checks["setup"] is False
    assert all(value for key, value in checks.items() if key != "setup")
    assert probe._answer_checks(
        "De geselecteerde setup voor BTC/USDT staat klaar. "
        "Controleer welke scorebron ontbreekt.", "USDT", typed=True,
    )["current_status_first"] is False
    assert probe._answer_checks(
        good.replace("BTC/USDT", "BTC/EUR"), "USDT", typed=True,
    )["current_status_first"] is False


def test_typed_setup_trace_requires_one_exact_owner_read_and_rejects_conflicts():
    exact = {"name": "get_active_plan_and_strategy", "result": {"results": [
        {"scope": "read_active_setup", "status": "completed", "data": {
            "setup_id": 21, "pair": "BTC/USDT", "name": probe.NAMES["USDT"],
        }},
        {"scope": "read_asset_scores", "status": "unavailable"},
    ]}}
    incomplete = {"name": "get_active_plan_and_strategy", "result": {"results": [
        {"scope": "read_active_setup", "status": "unavailable"},
    ]}}
    exchange = {"answer_kind": "selected_plan_review", "tool_trace": [incomplete, exact]}
    assert probe._typed_setup_trace_bound(exchange, 21, "USDT") is True
    assert probe._typed_setup_trace_bound({**exchange, "tool_trace": [incomplete]}, 21, "USDT") is False
    for data in (
        {"setup_id": 22, "pair": "BTC/USDT", "name": probe.NAMES["USDT"]},
        {"setup_id": 21, "pair": "BTC/EUR", "name": probe.NAMES["USDT"]},
        {"setup_id": 21, "pair": "BTC/USDT", "name": probe.NAMES["EUR"]},
    ):
        wrong = {"name": "get_active_plan_and_strategy", "result": {"results": [
            {"scope": "read_active_setup", "status": "completed", "data": data},
        ]}}
        assert probe._typed_setup_trace_bound(
            {**exchange, "tool_trace": [exact, wrong]}, 21, "USDT",
        ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "create_order"}]}, 21, "USDT",
    ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "get_unknown_read",
                                             "result": {"results": []}}]}, 21, "USDT",
    ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "get_saved_setup",
                                             "result": {"results": [{
                                                 "scope": "read_active_setup", "status": "completed",
                                                 "data": {"setup_id": 22, "pair": "BTC/EUR",
                                                          "name": probe.NAMES["EUR"]},
                                             }]}}]}, 21, "USDT",
    ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "get_market_snapshot",
                                             "result": {"results": "not-a-list"}}]}, 21, "USDT",
    ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "get_market_snapshot",
                                             "result": {"results": [
                                                 {"scope": "read_asset_scores",
                                                  "status": "completed"}, "malformed",
                                             ]}}]}, 21, "USDT",
    ) is False
    assert probe._typed_setup_trace_bound(
        {**exchange, "tool_trace": [exact, {"name": "get_market_snapshot",
                                             "result": {"status": "unavailable"}}]}, 21, "USDT",
    ) is True
    assert probe._typed_setup_trace_bound(
        {**exchange, "answer_kind": "free_text"}, 21, "USDT",
    ) is False


def test_typed_setup_read_is_bound_to_selected_card_owner_run_and_conversation(monkeypatch):
    from backend.infrastructure import database
    from backend.infrastructure.repositories import finn_v2_runtime_contract_repository as contracts

    run = SimpleNamespace(id="run-1", user_id=123, conversation_id="conversation-1",
                          client_context_json={"feed_item_id": "card-1"})
    turn = SimpleNamespace(run_id="run-1", conversation_id="conversation-1")
    exact = {"name": "get_active_plan_and_strategy", "result": {"results": [
        {"scope": "read_active_setup", "status": "completed", "data": {
            "setup_id": 21, "pair": "BTC/USDT", "name": probe.NAMES["USDT"],
        }},
    ]}}
    contract = SimpleNamespace(user_id=123, run_id="run-1",
        conversation_id="conversation-1", state_json={"responses_exchange": {
            "run_id": "run-1", "conversation_id": "conversation-1",
            "response_id": "response-1", "answer_kind": "selected_plan_review",
            "tool_trace": [exact],
        }})
    calls = []

    class Session:
        async def __aenter__(self):
            calls.append("session")
            return self

        async def __aexit__(self, *_args):
            return None

    async def get_for_run(_self, *, run_id):
        calls.append(run_id)
        return contract

    monkeypatch.setattr(database, "async_session_factory", Session)
    monkeypatch.setattr(contracts.FinnV2RuntimeContractRepository, "get_for_run", get_for_run)
    check = lambda row=run, owner=123, card="card-1": asyncio.run(
        probe._selected_setup_read_bound(row, turn, child=owner, item_id=card,
                                         setup_id=21, quote="USDT"))
    assert check() is True
    calls.clear()
    assert check(card="card-other") is False
    assert check(owner=124) is False
    assert calls == []
    contract.user_id = 124
    assert check() is False


def test_discussion_requires_typed_check_after_content_check(monkeypatch):
    from backend.celery_task import finn_v2_task
    from backend.infrastructure import database
    from backend.services import finn_v2_gateway_service

    run = SimpleNamespace(id="run-1")
    response = SimpleNamespace(content="BTC/USDT is niet verifieerbaar.",
                               proposal_id=None, confirmation_required=False)
    turn = SimpleNamespace(status="completed", response=response)
    events = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def commit(self):
            pass

    class Gateway:
        def __init__(self, _session):
            self.run_service = self

        async def create_run(self, **_kwargs):
            return run

        async def get_run(self, **_kwargs):
            return run

        async def envelope_from_run(self, _run):
            return turn

    async def process(**_kwargs):
        pass

    def content_check(_content):
        events.append("content")
        return True

    async def typed_check(_run, _turn):
        events.append("typed")
        return False

    monkeypatch.setattr(database, "async_session_factory", Session)
    monkeypatch.setattr(finn_v2_gateway_service, "FinnV2GatewayService", Gateway)
    monkeypatch.setattr(finn_v2_task, "_process_finn_v2_run", process)
    with pytest.raises(RuntimeError, match="coach_feed_discuss_failed"):
        asyncio.run(probe.coach_probe._discuss(
            123, "card-1", symbol="BTC", question="Lees alleen.",
            content_check=content_check, typed_check=typed_check,
        ))
    assert events == ["content", "typed"]


def test_discussion_failure_does_not_export_private_text(monkeypatch):
    async def rejected(_child, _item, *, symbol, question, diagnostic, content_check,
                       typed_check):
        diagnostic["private"] = "secret"
        assert symbol == "BTC" and "BTC/USDT" in question
        assert not content_check("private account detail")
        raise RuntimeError("private account detail")

    monkeypatch.setattr(probe.coach_probe, "_discuss", rejected)
    with pytest.raises(RuntimeError, match="plan_feed_discuss_failed"):
        asyncio.run(probe._discuss(123, "synthetic", "USDT", 21))


def test_failed_seed_quarantines_only_created_child(monkeypatch):
    quarantined = []
    monkeypatch.setattr(probe, "_authorized", lambda *_args: 123)
    monkeypatch.setattr(probe.fixture, "_seed", lambda *_args, **_kwargs: (456, 789, "date"))
    monkeypatch.setattr(probe, "_seed_pairs", lambda *_args: (
        (_ for _ in ()).throw(RuntimeError("private account detail"))))
    monkeypatch.setattr(probe, "_quarantine", lambda *args: quarantined.append(args))
    result = probe.run(NAMESPACE, SHA)
    assert quarantined == [(NAMESPACE, SHA, 456, 789)]
    assert result == {"result": "FAIL", "reason": "plan_feed_runtime_failed",
                      "failure_stage": "seed", "fixture_state": "quarantined",
                      "live_calls": 0}


def test_success_checks_three_turns_and_exact_cleanup(monkeypatch):
    cards = []
    discussions = []
    cleaned = []
    monkeypatch.setattr(probe, "_authorized", lambda *_args: 123)
    monkeypatch.setattr(probe.fixture, "_seed", lambda *_args, **_kwargs: (456, 789, "date"))
    monkeypatch.setattr(probe, "_seed_pairs", lambda *_args: {
        "markets": {"USDT": 11, "EUR": 12}, "setups": {"USDT": 21, "EUR": 22},
    })

    async def publish(_child, quote, _setup_id, _market_id):
        cards.append(quote)
        return f"card-{quote}"

    async def discuss(_child, _item, quote, _setup_id):
        discussions.append(quote)
        return {"checks": {"pair": True}}

    monkeypatch.setattr(probe, "_publish", publish)
    monkeypatch.setattr(probe, "_discuss", discuss)
    monkeypatch.setattr(probe, "_safe_child", lambda *_args: True)
    monkeypatch.setattr(probe.coach_probe, "_counts", lambda _child: (0, 0, 0, 0))
    monkeypatch.setattr(probe.fixture, "_cleanup", lambda *args, **kwargs: cleaned.append((args, kwargs)))
    result = probe.run(NAMESPACE, SHA)
    assert cards == ["USDT", "EUR"]
    assert discussions == ["USDT", "EUR", "USDT"]
    assert cleaned == [((NAMESPACE, 456, 789), {"require_safe_pair_cleanup": True})]
    assert result["result"] == "PASS" and result["fixture_state"] == "cleaned"
    assert result["live_calls"] == result["execution_calls"] == 0
