from __future__ import annotations

import pytest
import yaml
from pathlib import Path
import inspect

from backend.scripts import probe_protected_confirmed_lesson_pairs as probe
from backend.services.finn_v2_personal_asset_outlook_answer import render_personal_asset_outlook_answer


WORKFLOW_PATH = Path(__file__).resolve().parents[4] / ".github/workflows/finn-production-qa.yml"


SHA = "a" * 40
NAMESPACE = "qa-123456-1-aaaaaaaa-bbbbbbbb"


@pytest.mark.parametrize("action,flag,actions", [
    ("run", "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR", "1"),
    ("audit", "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "0"),
    ("cleanup", "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "1"),
])
def test_authorization_is_exact_and_execution_free(monkeypatch, action, flag, actions):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", actions)
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    assert probe._authorized(NAMESPACE, SHA, action=action) == 99
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._authorized(NAMESPACE, SHA, action=action)


@pytest.mark.parametrize("namespace,sha", [
    ("qa-123456-1-bbbbbbbb-aaaaaaaa", SHA),
    ("qa-123456-1-aaaaaaaa-bbbbbbbb-extra", SHA),
    (NAMESPACE, "b" * 40),
])
def test_authorization_rejects_other_run_or_sha(monkeypatch, namespace, sha):
    monkeypatch.setenv("FINN_QA_USER_ID", "99")
    monkeypatch.setenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY", "1")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_ACTIONS", "0")
    monkeypatch.setenv("FINN_QA_ALLOW_FIXTURE_EXECUTION", "0")
    with pytest.raises(RuntimeError, match="lesson_pair_not_authorized"):
        probe._authorized(namespace, sha, action="audit")


def test_workflow_gates_and_persists_all_lesson_pair_flags():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    choices = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]
    assert set(choices["options"]) >= {
        "confirmed_lesson_pair_journey",
        "confirmed_lesson_pair_fixture_audit",
        "confirmed_lesson_pair_fixture_cleanup",
    }
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    run_script = source.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    for flag in ("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR",
                 "FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY"):
        assert f"export {flag}=0" in source
        assert f"export {flag}=1" in source
        assert f'export {flag}=$(printf \'%q\' "${flag}")' in run_script


def test_fixture_shape_links_lesson_only_to_usdt_pair():
    inventory = {"scope": "read_saved_setup_inventory", "status": "completed",
                 "data": {"complete": True, "setups": [{"symbol": "BTC", "pair": "BTC/USDT",
                           "name": "QA setup", "linked_bots": [{"bot_id": 129}]}]}}
    lessons = {"scope": "read_confirmed_lessons", "status": "completed",
               "data": {"lessons": [{"symbol": "BTC", "bot_id": 129,
                        "confirmed_lesson": {"lesson_text": probe.LESSON,
                        "confirmed_at": "2026-12-03T12:00:00+00:00",
                        "source": "user_confirmed_reflection_not_trade_fact_or_original_plan"}}]}}
    for pair, should_show in (("BTC/USDT", True), ("BTC/EUR", False)):
        trace = ({"name": "get_personal_asset_outlook", "result": {
            "personal_asset_scope": {"asset": "BTC", "pair": pair, "market_scope": "exact"},
            "results": [inventory, lessons],
        }},)
        answer = render_personal_asset_outlook_answer(
            trace, asset="BTC", user_time_zone="Europe/Amsterdam",
            message=f"Zijn er bevestigde tradelessen over {pair}?",
        )
        assert answer is not None
        assert (probe.LESSON in answer) is should_show


def test_synthetic_review_supplies_required_base_currency():
    migration = (Path(__file__).resolve().parents[1] / "scripts/migrations"
                 / "2026_10_19_finn_exchange_attested_reviews.py")
    assert "ALTER COLUMN base_currency SET NOT NULL" in migration.read_text(encoding="utf-8")
    seed = inspect.getsource(probe._seed)
    review_insert = seed.split("INSERT INTO finn_trade_reviews", 1)[1].split("RETURNING id", 1)[0]
    assert "(user_id,bot_id,symbol,base_currency,execution_environment" in review_insert
    assert "'BTC','BTC','paper'" in review_insert
