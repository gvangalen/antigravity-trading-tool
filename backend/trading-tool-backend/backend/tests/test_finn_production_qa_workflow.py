from __future__ import annotations

from pathlib import Path

import yaml


REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW_PATH = REPOSITORY_ROOT / ".github" / "workflows" / "finn-production-qa.yml"


def test_production_qa_is_manual_only_and_yaml_parseable():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))

    # PyYAML 1.1 converts the unquoted YAML key `on` to True.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert "push" not in triggers
    assert "pull_request" not in triggers
    assert set(triggers["workflow_dispatch"]["inputs"]) >= {
        "release_sha",
        "qa_profile",
        "manifest_id",
        "run_label",
    }


def test_secret_using_manual_jobs_require_the_reviewed_main_ref():
    for name, job in (
        ("finn-production-qa.yml", "production-qa"),
        ("finn-qa-fixture-ops.yml", "diagnose"),
        ("configure-twelve-data-production.yml", "configure"),
    ):
        workflow = yaml.safe_load((WORKFLOW_PATH.parent / name).read_text(encoding="utf-8"))
        guarded = workflow["jobs"][job]
        condition = guarded["if"]
        assert "github.ref == 'refs/heads/main'" in condition
        assert "github.event_name == 'workflow_dispatch'" in condition
        assert guarded["environment"] == "production"

    ci = yaml.safe_load((WORKFLOW_PATH.parent / "ci.yml").read_text(encoding="utf-8"))
    provider_probe = next(
        step for step in ci["jobs"]["backend-tests"]["steps"]
        if "OPENAI_API_KEY" in step.get("env", {})
    )
    assert "github.event_name == 'workflow_dispatch'" in provider_probe["if"]
    assert "github.ref == 'refs/heads/main'" in provider_probe["if"]


def test_privileged_deploy_accepts_only_push_ci_from_this_repository():
    workflow = yaml.safe_load((WORKFLOW_PATH.parent / "deploy.yml").read_text(encoding="utf-8"))
    condition = workflow["jobs"]["deploy"]["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in condition
    assert "github.event.workflow_run.event == 'push'" in condition
    assert "github.event.workflow_run.head_branch == 'main'" in condition
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in condition


def test_account_fixture_authorization_survives_runner_reconnect():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "export FINN_QA_ALLOW_TRADER_ACCOUNT_FIXTURE=0" in text
    assert "export FINN_QA_ALLOW_TRADER_ACCOUNT_FIXTURE=1" in text
    run_script = text.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    assert 'export FINN_QA_ALLOW_TRADER_ACCOUNT_FIXTURE=$(printf \'%q\' "$FINN_QA_ALLOW_TRADER_ACCOUNT_FIXTURE")' in run_script


def test_pair_context_fixture_requires_explicit_flag_after_runner_reconnect():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    choices = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]
    assert "pair_context_journey" in choices["options"]
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "export FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY=0" in source
    assert "export FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY=1" in source
    run_script = source.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    assert 'export FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY=$(printf \'%q\' "$FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY")' in run_script
    assert "pair_context_journey_fixture_audit" in choices["options"]
    assert "pair_context_journey_fixture_cleanup" in choices["options"]
    assert "export FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY=0" in source
    assert "export FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY=1" in source
    assert 'export FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY=$(printf \'%q\' "$FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY")' in run_script


def test_plan_review_new_run_audit_remains_read_only_after_reconnect():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    choices = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]
    assert "plan_review_journey_new_run_audit" in choices["options"]
    assert "plan_review_journey_1510_audit" in choices["options"]
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "export FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT=0" in source
    assert 'if [ "$qa_profile" = "plan_review_journey_new_run_audit" ] && [ "$allow_fixture_actions" = "false" ] && [ "$allow_safe_fixture_execution" = "false" ]' in source
    assert 'if [ "$qa_profile" = "plan_review_journey_1510_audit" ] && [ "$allow_fixture_actions" = "false" ] && [ "$allow_safe_fixture_execution" = "false" ]' in source
    run_script = source.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    assert 'export FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT=$(printf \'%q\' "$FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT")' in run_script


def test_plan_review_new_run_cleanup_has_separate_fixture_only_gate():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    choices = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["qa_profile"]
    assert "plan_review_journey_new_run_cleanup" in choices["options"]
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "export FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP=0" in source
    assert ('if [ "$qa_profile" = "plan_review_journey_new_run_cleanup" ] && '
            '[ "$allow_fixture_actions" = "true" ] && '
            '[ "$allow_safe_fixture_execution" = "false" ]') in source
    run_script = source.split('cat > "$state_dir/run.sh" <<RUNNER', 1)[1].split('\n          RUNNER', 1)[0]
    assert 'export FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP=$(printf \'%q\' "$FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP")' in run_script
