#!/usr/bin/env bash
# Start the protected FINN production-QA workflow without SSH access.
set -euo pipefail

usage() {
  echo "Usage: $0 <release_sha> <qa_profile> <manifest_id|none> <run_label> [encrypted_manifest_bundle]" >&2
  exit 2
}

[[ $# -eq 4 || $# -eq 5 ]] || usage
release_sha="$1"
qa_profile="$2"
manifest_id="$3"
run_label="$4"
manifest_bundle_path="${5:-}"
allow_fixture_actions="${FINN_QA_ALLOW_FIXTURE_ACTIONS:-false}"
allow_safe_fixture_execution="${FINN_QA_ALLOW_FIXTURE_EXECUTION:-false}"

[[ "$release_sha" =~ ^[0-9a-f]{40}$ ]] || usage
[[ "$qa_profile" =~ ^(auth_preflight|watchlist_browser_ui|watchlist_context_audit|manual_trade_source_audit|manual_trade_fixture_preflight|manual_trade_fixture_prepare|manual_trade_temporary_matrix|manual_trade_temporary_diagnose|manual_trade_temporary_cleanup|trade_review_preflight|manifest_key|manifest_version|targeted_regression|runtime_acceptance|action_contract_acceptance|full_release_acceptance|safety|latency|score2_stale_paper|score2_positive_paper|score2_outside_paper|score2_exact_eur_paper|score2_exact_usdt_paper|score2_weekly_smart_dca_paper|score2_finn_weekly_smart_dca_chain|trader_pair_score_continuity|trader_account_state_readback|aapl_paper_quote_coach|aapl_stale_quote_read|aapl_paper_bot_crud|aapl_bot_proposal_diagnose|aapl_closed_market_journey|smart_dca_journey|aapl_paper_quote_fixture_audit|aapl_paper_quote_fixture_cleanup|trader_source_time_parity|trader_paper_exit_reconciliation|trader_paper_exit_review_chain|trader_paper_exit_fixture_audit|trader_paper_exit_review_fixture_audit|trader_paper_exit_review_fixture_cleanup|trader_pair_fixture_audit|trader_pair_fixture_cleanup|setup_strategy_journey_fixture_audit|setup_strategy_journey_fixture_cleanup|trader_strategy_schema_audit|closed_paper_trade_review|closed_paper_trade_review_chat|auto_paper_trade_history|portfolio_paper_fx|portfolio_paper_fx_schema|typed_entry_paper|coach_feed_triggers|coach_feed_journey|plan_review_journey|plan_review_journey_fixture_audit|plan_review_journey_fixture_cleanup|plan_review_journey_new_run_audit|plan_review_journey_new_run_cleanup|plan_review_journey_1510_audit|setup_strategy_journey|pair_context_journey|pair_context_journey_fixture_audit|pair_context_journey_fixture_cleanup|confirmed_lesson_pair_journey|confirmed_lesson_pair_fixture_audit|confirmed_lesson_pair_fixture_cleanup|finn_learning_memory_journey|finn_learning_memory_fixture_audit|finn_learning_memory_fixture_cleanup|finn_advice_paper_result_journey|finn_advice_paper_result_fixture_audit|finn_advice_paper_result_fixture_cleanup)$ ]] || usage
[[ "$manifest_id" =~ ^[a-z0-9][a-z0-9._-]{0,80}$ ]] || usage
[[ "$run_label" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$ ]] || usage
[[ "$allow_fixture_actions" =~ ^(true|false)$ ]] || usage
[[ "$allow_safe_fixture_execution" =~ ^(true|false)$ ]] || usage
if [[ "$allow_safe_fixture_execution" == "true" && "$allow_fixture_actions" != "true" ]]; then
  usage
fi
if [[ "$qa_profile" == "manifest_version" && ( "$manifest_id" != "qa-feed-runtime-v2-20261121" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trade_review_preflight" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "watchlist_context_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" || ! "$run_label" =~ ^audit-[0-9a-f]{64}-[a-z0-9]+-[a-z0-9]+$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "watchlist_browser_ui" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" =~ ^(manual_trade_source_audit|manual_trade_fixture_preflight)$ && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "manual_trade_fixture_prepare" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "manual_trade_temporary_matrix" && ( "$manifest_id" == "none" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "manual_trade_temporary_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^cleanup-qa-[0-9]+-[0-9]+-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "manual_trade_temporary_diagnose" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^diagnose-qa-[0-9]+-[0-9]+-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "portfolio_paper_fx_schema" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" == "true" || "$allow_safe_fixture_execution" == "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "score2_stale_paper" && ( "$manifest_id" != "none" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" =~ ^(score2_positive_paper|score2_outside_paper)$ && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" =~ ^(score2_exact_eur_paper|score2_exact_usdt_paper)$ && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "score2_weekly_smart_dca_paper" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "score2_finn_weekly_smart_dca_chain" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_pair_score_continuity" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_account_state_readback" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_paper_quote_coach" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_stale_quote_read" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_paper_bot_crud" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_bot_proposal_diagnose" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_closed_market_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "smart_dca_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_paper_quote_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^(audit-45033782172-1-775c4259|audit-45061684671-1-0fc2d876|audit-45067081565-1-8b64780e)$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "aapl_paper_quote_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^(audit-45033782172-1-775c4259|audit-45061684671-1-0fc2d876|audit-45067081565-1-8b64780e)$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_paper_exit_reconciliation" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_paper_exit_review_chain" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_source_time_parity" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" =~ ^(trader_paper_exit_fixture_audit|trader_paper_exit_review_fixture_audit|trader_pair_fixture_audit|setup_strategy_journey_fixture_audit)$ && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^audit-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_pair_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^audit-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "setup_strategy_journey_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^(audit-44968391213-1-e2872eb9|audit-44972794086-1-da950aac|audit-44974889786-1-76d282df|audit-44977345882-1-f5cfb7a3|audit-45006104528-1-50cc25ca|audit-45015412389-1-999bd355|audit-45020771853-1-ea64f391|audit-45027057156-1-1c7ac643|audit-45176449317-1-41a256b5|audit-45191412655-1-c84ce339|audit-45210144088-1-13956779)$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_paper_exit_review_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^audit-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "trader_strategy_schema_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" =~ ^(closed_paper_trade_review|closed_paper_trade_review_chat)$ && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "auto_paper_trade_history" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "portfolio_paper_fx" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "typed_entry_paper" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "coach_feed_triggers" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "coach_feed_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-47314064884-1-4324930f-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-47314064884-1-4324930f-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey_new_run_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-plan-review-20261204-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey_new_run_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-plan-review-20261204-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "plan_review_journey_1510_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || "$run_label" != "qa-plan-review-1510-20261204" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "setup_strategy_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "pair_context_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "pair_context_journey_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "pair_context_journey_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "confirmed_lesson_pair_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "confirmed_lesson_pair_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "confirmed_lesson_pair_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi

if [[ "$qa_profile" == "finn_learning_memory_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "finn_learning_memory_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^(qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}|recover-47550419069-1-14e69857)$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "finn_learning_memory_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^(qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}|recover-47550419069-1-14e69857)$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "finn_advice_paper_result_journey" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "true" ) ]]; then
  usage
fi
if [[ "$qa_profile" == "finn_advice_paper_result_fixture_audit" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "false" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi
if [[ "$qa_profile" == "finn_advice_paper_result_fixture_cleanup" && ( "$manifest_id" != "none" || -n "$manifest_bundle_path" || "$allow_fixture_actions" != "true" || "$allow_safe_fixture_execution" != "false" || ! "$run_label" =~ ^qa-[1-9][0-9]{5,15}-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$ ) ]]; then
  usage
fi

args=(
  -f "release_sha=$release_sha" \
  -f "qa_profile=$qa_profile" \
  -f "manifest_id=$manifest_id" \
  -f "run_label=$run_label"
  -f "allow_fixture_actions=$allow_fixture_actions"
  -f "allow_safe_fixture_execution=$allow_safe_fixture_execution"
)
if [[ -n "$manifest_bundle_path" ]]; then
  [[ -r "$manifest_bundle_path" ]] || usage
  args+=(-f "manifest_bundle=$(<"$manifest_bundle_path")")
fi

gh workflow run finn-production-qa.yml "${args[@]}"

echo "Workflow requested. Follow it with: gh run list --workflow finn-production-qa.yml --limit 1"
