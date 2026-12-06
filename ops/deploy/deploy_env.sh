#!/bin/bash
set -euo pipefail

ENVIRONMENT="${1:-}"
BRANCH="${2:-}"
COMMIT_MSG="${3:-Deploy ${ENVIRONMENT}}"

if [ -z "$ENVIRONMENT" ] || [ -z "$BRANCH" ]; then
  echo "Usage: $0 <environment> <branch> [commit message]" >&2
  exit 1
fi

SSH_KEY="${SSH_KEY:-$HOME/Documents/market_dashboard/Oracle_Keys/ssh-key-2025-05-06.pem}"
SERVER_IP="${SERVER_IP:-}"
REMOTE_DIR="${REMOTE_DIR:-/home/ubuntu/antigravity-trading-tool}"
NODE_BIN="${NODE_BIN:-/home/ubuntu/.nvm/versions/node/v20.19.5/bin}"
STRICT_DEEP_HEALTH="${STRICT_DEEP_HEALTH:-false}"
TRADAMIND_WORKER_TOPOLOGY="$(python3 -c 'import json; print(json.load(open("ops/deploy/capacity_profile.json"))["topology"])')"
if [ "$TRADAMIND_WORKER_TOPOLOGY" != "compact" ] && [ "$TRADAMIND_WORKER_TOPOLOGY" != "scaled" ]; then
  echo "TRADAMIND_WORKER_TOPOLOGY must be compact or scaled." >&2
  exit 1
fi
API_WORKERS="${API_WORKERS:-$( [ "$TRADAMIND_WORKER_TOPOLOGY" = scaled ] && echo 2 || echo 1 )}"
DB_CONNECTION_BUDGET="${DB_CONNECTION_BUDGET:-80}"
CELERY_MARKET_PORTFOLIO_CONCURRENCY="${CELERY_MARKET_PORTFOLIO_CONCURRENCY:-2}"
CELERY_SCORING_CONCURRENCY="${CELERY_SCORING_CONCURRENCY:-1}"
CELERY_EXECUTION_CONCURRENCY="${CELERY_EXECUTION_CONCURRENCY:-1}"
CELERY_AI_REPORTING_CONCURRENCY="${CELERY_AI_REPORTING_CONCURRENCY:-1}"
CELERY_FINN_INTERACTIVE_CONCURRENCY="${CELERY_FINN_INTERACTIVE_CONCURRENCY:-2}"
for capacity_value in "$API_WORKERS" "$DB_CONNECTION_BUDGET" \
  "$CELERY_MARKET_PORTFOLIO_CONCURRENCY" "$CELERY_SCORING_CONCURRENCY" \
  "$CELERY_EXECUTION_CONCURRENCY" "$CELERY_AI_REPORTING_CONCURRENCY" \
  "$CELERY_FINN_INTERACTIVE_CONCURRENCY"; do
  if [[ ! "$capacity_value" =~ ^[1-9][0-9]*$ ]]; then
    echo "Capacity settings must be positive integers." >&2
    exit 1
  fi
done
STRICT_EXTERNAL_SMOKE="${STRICT_EXTERNAL_SMOKE:-false}"
DEPLOY_COMPONENT_SET="${DEPLOY_COMPONENT_SET:-full}"
AUTO_ROLLBACK_ON_FAILURE="${AUTO_ROLLBACK_ON_FAILURE:-true}"
DEPLOY_GIT_TOKEN="${DEPLOY_GIT_TOKEN:-}"
MIGRATION_COMMAND_TIMEOUT_SECONDS="${MIGRATION_COMMAND_TIMEOUT_SECONDS:-180}"
REMOTE_DEPLOY_COMMAND_TIMEOUT_SECONDS="${REMOTE_DEPLOY_COMMAND_TIMEOUT_SECONDS:-900}"
# A Celery worker is reported online by PM2 before its task registry is ready.
# Production cold starts have taken just over a minute, so keep the real
# diagnostic probe but give workers enough time to finish initializing.
# Confirm every topology queue has a registered consumer before completing
# a rollout. Deep health is sampled during deployment, not per request.
DEEP_HEALTH_ATTEMPTS="${DEEP_HEALTH_ATTEMPTS:-6}"
DEEP_HEALTH_RETRY_DELAY_SECONDS="${DEEP_HEALTH_RETRY_DELAY_SECONDS:-10}"
# The interactive queue is user-facing. Its worker must register before the
# memory-heavy background workers are started, otherwise a cold deploy can
# report PM2-online while Redis holds unclaimable FINN work.
INTERACTIVE_WORKER_READY_ATTEMPTS="${INTERACTIVE_WORKER_READY_ATTEMPTS:-45}"
INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS="${INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS:-2}"
# PM2 can report a worker deleted before its prefork children have released
# their RSS. Wait for bounded memory headroom before importing FastAPI again
# so a replacement backend does not immediately thrash in swap.
if [ "$TRADAMIND_WORKER_TOPOLOGY" = scaled ]; then
  MIN_DEPLOY_AVAILABLE_MEMORY_KB="${MIN_DEPLOY_AVAILABLE_MEMORY_KB:-1048576}"
else
  MIN_DEPLOY_AVAILABLE_MEMORY_KB="${MIN_DEPLOY_AVAILABLE_MEMORY_KB:-196608}"
fi
DEPLOY_MEMORY_HEADROOM_ATTEMPTS="${DEPLOY_MEMORY_HEADROOM_ATTEMPTS:-45}"
# A production cold start can take more than two minutes while routers and
# worker-facing dependencies initialize. Do not tear down a healthy startup
# before it has had a chance to bind and answer the lightweight health check.
BACKEND_INITIAL_LISTEN_ATTEMPTS="${BACKEND_INITIAL_LISTEN_ATTEMPTS:-180}"
BACKEND_INITIAL_HEALTH_ATTEMPTS="${BACKEND_INITIAL_HEALTH_ATTEMPTS:-90}"
BACKEND_RECOVERY_LISTEN_ATTEMPTS="${BACKEND_RECOVERY_LISTEN_ATTEMPTS:-180}"
BACKEND_RECOVERY_HEALTH_ATTEMPTS="${BACKEND_RECOVERY_HEALTH_ATTEMPTS:-90}"
SSH_ARGS=(
  -i "$SSH_KEY"
  -o StrictHostKeyChecking=no
  -o ConnectTimeout=20
  -o ServerAliveInterval=30
  -o ServerAliveCountMax=20
)

lower_bool() {
  printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]'
}

case "$ENVIRONMENT" in
  production)
    PM2_CONFIG="ecosystem.production.config.js"
    PM2_DEPLOY_MODE="${PM2_DEPLOY_MODE:-phased}"
    BACKEND_APP="${BACKEND_APP:-backend}"
    BACKEND_PORT="${BACKEND_PORT:-8000}"
    FRONTEND_PORT="${FRONTEND_PORT:-5002}"
    CORE_PM2_APPS="${CORE_PM2_APPS:-frontend,backend}"
    AUX_PM2_APPS="${AUX_PM2_APPS:-celery-worker-default,celery-worker-finn-interactive,celery-beat}"
    EXPECTED_PM2_APPS="${EXPECTED_PM2_APPS:-frontend backend celery-worker-default celery-worker-finn-interactive celery-beat}"
    RETIRED_PM2_APPS="${RETIRED_PM2_APPS:-celery-worker-market-portfolio,celery-worker-scoring-execution,celery-worker-ai-reporting}"
    EXTERNAL_BASE_URL="${EXTERNAL_BASE_URL:-https://tradamind.com}"
    ;;
  staging)
    PM2_CONFIG="ecosystem.staging.config.js"
    PM2_DEPLOY_MODE="${PM2_DEPLOY_MODE:-reload_then_fallback}"
    BACKEND_APP="${BACKEND_APP:-backend-staging}"
    BACKEND_PORT="${BACKEND_PORT:-8100}"
    FRONTEND_PORT="${FRONTEND_PORT:-5102}"
    CORE_PM2_APPS="${CORE_PM2_APPS:-frontend-staging,backend-staging}"
    AUX_PM2_APPS="${AUX_PM2_APPS:-celery-worker-default-staging,celery-worker-finn-interactive-staging,celery-beat-staging}"
    EXPECTED_PM2_APPS="${EXPECTED_PM2_APPS:-frontend-staging backend-staging celery-worker-default-staging celery-worker-finn-interactive-staging celery-beat-staging}"
    RETIRED_PM2_APPS="${RETIRED_PM2_APPS:-celery-worker-market-portfolio-staging,celery-worker-scoring-execution-staging,celery-worker-ai-reporting-staging}"
    EXTERNAL_BASE_URL="${EXTERNAL_BASE_URL:-https://staging.tradamind.com}"
    ;;
  *)
    echo "Unknown environment: $ENVIRONMENT" >&2
    exit 1
    ;;
esac

if [ "$TRADAMIND_WORKER_TOPOLOGY" = scaled ]; then
  if [ "$ENVIRONMENT" = production ]; then
    AUX_PM2_APPS="celery-worker-default,celery-worker-market-portfolio,celery-worker-scoring,celery-worker-execution-critical,celery-worker-ai-reporting,celery-worker-report-generation,celery-worker-finn-interactive,celery-beat"
    EXPECTED_PM2_APPS="frontend backend celery-worker-default celery-worker-market-portfolio celery-worker-scoring celery-worker-execution-critical celery-worker-ai-reporting celery-worker-report-generation celery-worker-finn-interactive celery-beat"
    RETIRED_PM2_APPS="celery-worker-scoring-execution"
  else
    AUX_PM2_APPS="celery-worker-default-staging,celery-worker-market-portfolio-staging,celery-worker-scoring-staging,celery-worker-execution-critical-staging,celery-worker-ai-reporting-staging,celery-worker-report-generation-staging,celery-worker-finn-interactive-staging,celery-beat-staging"
    EXPECTED_PM2_APPS="frontend-staging backend-staging celery-worker-default-staging celery-worker-market-portfolio-staging celery-worker-scoring-staging celery-worker-execution-critical-staging celery-worker-ai-reporting-staging celery-worker-report-generation-staging celery-worker-finn-interactive-staging celery-beat-staging"
    RETIRED_PM2_APPS="celery-worker-scoring-execution-staging"
  fi
else
  if [ "$ENVIRONMENT" = production ]; then
    RETIRED_PM2_APPS="${RETIRED_PM2_APPS},celery-worker-scoring,celery-worker-execution-critical,celery-worker-ai-reporting,celery-worker-report-generation"
  else
    RETIRED_PM2_APPS="${RETIRED_PM2_APPS},celery-worker-scoring-staging,celery-worker-execution-critical-staging,celery-worker-ai-reporting-staging,celery-worker-report-generation-staging"
  fi
fi

if [ -z "$SERVER_IP" ]; then
  echo "SERVER_IP is required for $ENVIRONMENT deploy." >&2
  exit 1
fi

if [ "$TRADAMIND_WORKER_TOPOLOGY" = scaled ]; then
  HOST_MEMORY_KB="$(ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "awk '/^MemTotal:/ { print \$2 }' /proc/meminfo")"
  if [[ ! "$HOST_MEMORY_KB" =~ ^[0-9]+$ ]] || [ "$HOST_MEMORY_KB" -lt 6291456 ]; then
    echo "Scaled topology requires at least 6 GiB host RAM before deployment." >&2
    exit 1
  fi
fi

DEPLOY_STATE_DIR="ops/deploy/${ENVIRONMENT}"
CANONICAL_DEPLOY_STATE_DIR="${CANONICAL_DEPLOY_STATE_DIR:-/home/ubuntu/ops/deploy}"
DEPLOY_STATUS_FILE="${CANONICAL_DEPLOY_STATE_DIR}/${ENVIRONMENT}_last_deploy_status.json"
DEPLOY_STATUS_WRITER_B64="$(base64 < ops/deploy/write_deploy_status.py | tr -d '\n')"

if [ "$DEPLOY_COMPONENT_SET" = "backend_only" ]; then
  CORE_PM2_APPS="${BACKEND_ONLY_PM2_APPS:-backend}"
  AUX_PM2_APPS=""
  EXPECTED_PM2_APPS="${BACKEND_ONLY_EXPECTED_PM2_APPS:-backend}"
fi

echo "📦 1. Committing & pushing to GitHub for ${ENVIRONMENT}..."
if [ "$(lower_bool "${SKIP_GIT_PUSH:-false}")" = "true" ]; then
  echo "ℹ️ Git push skipped by orchestrator; deploying checked-out HEAD."
else
  if ! git diff --cached --quiet; then
    git commit -m "$COMMIT_MSG"
  elif ! git diff --quiet; then
    echo "⚠️ Working tree has unstaged changes; deploy_env.sh will deploy the current HEAD only." >&2
  fi
  git push origin HEAD
fi

TARGET_COMMIT="$(git rev-parse --short HEAD)"
TARGET_COMMIT_FULL="$(git rev-parse HEAD)"
BUILD_TIMESTAMP_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
REMOTE_LAST_GOOD="$(
  ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "
    if test -r ${REMOTE_DIR}/${DEPLOY_STATE_DIR}/LAST_GOOD_COMMIT; then
      cat ${REMOTE_DIR}/${DEPLOY_STATE_DIR}/LAST_GOOD_COMMIT
    elif sudo -n test -f ${CANONICAL_DEPLOY_STATE_DIR}/LAST_GOOD_COMMIT; then
      sudo -n cat ${CANONICAL_DEPLOY_STATE_DIR}/LAST_GOOD_COMMIT
    fi
  " 2>/dev/null | tail -n 1
)"
if [ -z "$REMOTE_LAST_GOOD" ]; then
  echo "❌ Canonical LAST_GOOD_COMMIT is missing; record an independently accepted release before deploying." >&2
  exit 1
fi
ROLLBACK_COMMIT="$REMOTE_LAST_GOOD"
ROLLBACK_COMMAND="ssh -i \"$SSH_KEY\" ubuntu@$SERVER_IP 'cd $REMOTE_DIR && NODE_BIN=$NODE_BIN ENVIRONMENT=$ENVIRONMENT bash ./ops/deploy/rollback_env.sh $ENVIRONMENT $ROLLBACK_COMMIT'"

echo "🌐 2. Deploying ${ENVIRONMENT} commit ${TARGET_COMMIT}..."
echo "🧭 Previous known-good commit: ${ROLLBACK_COMMIT}"

record_remote_deploy_status() {
  local step_id="$1"
  local outcome="$2"
  local exit_code="$3"
  ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "
    set -euo pipefail
    printf '%s' '$DEPLOY_STATUS_WRITER_B64' | base64 -d | sudo -n python3 - \\
      --status-file $DEPLOY_STATUS_FILE \\
      --release-sha $TARGET_COMMIT_FULL \\
      --step-id $step_id \\
      --outcome $outcome \\
      --exit-code $exit_code
  "
}

if printf '%s\n' "$DEPLOY_GIT_TOKEN" | timeout --foreground "${REMOTE_DEPLOY_COMMAND_TIMEOUT_SECONDS}s" ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "
  set -Eeuo pipefail
  IFS= read -r DEPLOY_GIT_TOKEN || true
  export PATH=$NODE_BIN:\$PATH
  export APP_ENV=$ENVIRONMENT
  export TRADAMIND_WORKER_TOPOLOGY=$TRADAMIND_WORKER_TOPOLOGY
  export API_WORKERS=$API_WORKERS
  export DB_CONNECTION_BUDGET=$DB_CONNECTION_BUDGET
  export CELERY_MARKET_PORTFOLIO_CONCURRENCY=$CELERY_MARKET_PORTFOLIO_CONCURRENCY
  export CELERY_SCORING_CONCURRENCY=$CELERY_SCORING_CONCURRENCY
  export CELERY_EXECUTION_CONCURRENCY=$CELERY_EXECUTION_CONCURRENCY
  export CELERY_AI_REPORTING_CONCURRENCY=$CELERY_AI_REPORTING_CONCURRENCY
  export CELERY_FINN_INTERACTIVE_CONCURRENCY=$CELERY_FINN_INTERACTIVE_CONCURRENCY
  export BACKEND_PORT=$BACKEND_PORT
  export FRONTEND_PORT=$FRONTEND_PORT
  export PM2_DEPLOY_MODE='$PM2_DEPLOY_MODE'
  export DEPLOY_COMPONENT_SET='$DEPLOY_COMPONENT_SET'
  export BACKEND_APP='$BACKEND_APP'
  export CORE_PM2_APPS='$CORE_PM2_APPS'
  export AUX_PM2_APPS='$AUX_PM2_APPS'
  export RETIRED_PM2_APPS='$RETIRED_PM2_APPS'
  export EXPECTED_PM2_APPS='$EXPECTED_PM2_APPS'
  export MIGRATION_COMMAND_TIMEOUT_SECONDS=$MIGRATION_COMMAND_TIMEOUT_SECONDS
  export MIN_DEPLOY_AVAILABLE_MEMORY_KB=$MIN_DEPLOY_AVAILABLE_MEMORY_KB
  export DEPLOY_MEMORY_HEADROOM_ATTEMPTS=$DEPLOY_MEMORY_HEADROOM_ATTEMPTS
  export DEEP_HEALTH_ATTEMPTS=$DEEP_HEALTH_ATTEMPTS
  export DEEP_HEALTH_RETRY_DELAY_SECONDS=$DEEP_HEALTH_RETRY_DELAY_SECONDS
  export INTERACTIVE_WORKER_READY_ATTEMPTS=$INTERACTIVE_WORKER_READY_ATTEMPTS
  export INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS=$INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS
  export TRADAMIND_BUILD_COMMIT_SHA=$TARGET_COMMIT_FULL
  export TRADAMIND_BUILD_TIME=$BUILD_TIMESTAMP_UTC
  export REPORT_PRINT_BASE_URL=$EXTERNAL_BASE_URL
  export INTERACTIVE_WORKER_READY_ATTEMPTS=$INTERACTIVE_WORKER_READY_ATTEMPTS
  export INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS=$INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS
  cd $REMOTE_DIR
  sync_git_ref() {
    for attempt in \$(seq 1 5); do
      rm -f .git/index.lock .git/refs/remotes/origin/$BRANCH.lock .git/refs/remotes/origin/$BRANCH
      fetch_origin() {
        if [ -n \"\$DEPLOY_GIT_TOKEN\" ]; then
          GIT_CONFIG_COUNT=1 \\
            GIT_CONFIG_KEY_0='http.https://github.com/.extraheader' \\
            GIT_CONFIG_VALUE_0=\"AUTHORIZATION: basic \$(printf 'x-access-token:%s' \"\$DEPLOY_GIT_TOKEN\" | base64 | tr -d '\\n')\" \\
            git fetch origin $BRANCH
        else
          git fetch origin $BRANCH
        fi
      }
      if fetch_origin; then
        return 0
      fi
      echo \"⏳ Waiting for git lock to clear (attempt \$attempt/5)...\" >&2
      sleep 2
    done
    return 1
  }
  sync_git_ref
  test \"\$(git rev-parse FETCH_HEAD)\" = '$TARGET_COMMIT_FULL' || {
    echo 'Deployment skipped: successful CI commit is no longer the current branch tip.' >&2
    exit 42
  }
  DEPLOY_STATUS_FILE='$DEPLOY_STATUS_FILE'
  DEPLOY_STATUS_WRITER_B64='$DEPLOY_STATUS_WRITER_B64'
  DEPLOY_STEP_ID='remote_preflight'
  record_deploy_status() {
    local step_id=\"\$1\"
    local outcome=\"\$2\"
    local exit_code=\"\$3\"
    printf '%s' \"\$DEPLOY_STATUS_WRITER_B64\" | base64 -d | sudo -n python3 - \\
      --status-file \"\$DEPLOY_STATUS_FILE\" \\
      --release-sha '$TARGET_COMMIT_FULL' \\
      --step-id \"\$step_id\" \\
      --outcome \"\$outcome\" \\
      --exit-code \"\$exit_code\"
  }
  advance_deploy_step() {
    DEPLOY_STEP_ID=\"\$1\"
    local phase_path="$DEPLOY_STATE_DIR/last_deploy_phase.json"
    local temporary_phase_path="\${phase_path}.tmp.\$\$"
    if ! {
      mkdir -p "$DEPLOY_STATE_DIR"
      printf '{"release_sha":"%s","step_id":"%s","timestamp_utc":"%s"}\n' \
        '$TARGET_COMMIT_FULL' \"\$DEPLOY_STEP_ID\" \"\$(date -u +%Y-%m-%dT%H:%M:%SZ)\" \
        > \"\$temporary_phase_path\"
      mv -f \"\$temporary_phase_path\" \"\$phase_path\"
    }; then
      echo "⚠️ Unable to persist local deploy phase \$DEPLOY_STEP_ID." >&2
    fi
    # Diagnostics must never block a release. The EXIT trap still records a
    # normal failure when the status writer is available.
    record_deploy_status \"\$DEPLOY_STEP_ID\" running 0 || \
      echo \"⚠️ Unable to persist deploy checkpoint \$DEPLOY_STEP_ID.\" >&2
  }
  record_deploy_exit() {
    local exit_code=\$?
    trap - EXIT ERR
    if declare -F cleanup_previous_frontend_static >/dev/null; then
      cleanup_previous_frontend_static || true
    fi
    if [ \"\$exit_code\" -ne 0 ]; then
      record_deploy_status \"\$DEPLOY_STEP_ID\" failure \"\$exit_code\" || true
      # Reserve 42 for the explicit stale-tip branch below.
      if [ \"\$exit_code\" -eq 42 ]; then
        exit_code=1
      fi
    fi
    exit \"\$exit_code\"
  }
  # EXIT also observes the explicit `exit 1` paths used by older deploy gates.
  trap record_deploy_exit EXIT
  advance_deploy_step \"\$DEPLOY_STEP_ID\"
  ENV_FILE="\$HOME/.secrets/trading.env"
  if [ -f "\$ENV_FILE" ]; then
    set -o allexport
    source "\$ENV_FILE"
    set +o allexport
  fi
  # Environment, topology, capacity, and release identity are deployment-owned.
  # A long-lived secrets file may still contain values from another environment;
  # restore the validated deploy selections after sourcing it.
  export APP_ENV=$ENVIRONMENT
  export TRADAMIND_WORKER_TOPOLOGY=$TRADAMIND_WORKER_TOPOLOGY
  export API_WORKERS=$API_WORKERS
  export DB_CONNECTION_BUDGET=$DB_CONNECTION_BUDGET
  export CELERY_MARKET_PORTFOLIO_CONCURRENCY=$CELERY_MARKET_PORTFOLIO_CONCURRENCY
  export CELERY_SCORING_CONCURRENCY=$CELERY_SCORING_CONCURRENCY
  export CELERY_EXECUTION_CONCURRENCY=$CELERY_EXECUTION_CONCURRENCY
  export CELERY_AI_REPORTING_CONCURRENCY=$CELERY_AI_REPORTING_CONCURRENCY
  export CELERY_FINN_INTERACTIVE_CONCURRENCY=$CELERY_FINN_INTERACTIVE_CONCURRENCY
  export TRADAMIND_BUILD_COMMIT_SHA=$TARGET_COMMIT_FULL
  export TRADAMIND_BUILD_TIME=$BUILD_TIMESTAMP_UTC
  export REPORT_PRINT_BASE_URL=$EXTERNAL_BASE_URL
  # Twelve Data is optional: the runtime has an explicit provider fallback
  # when no key is configured. Do not block otherwise healthy releases on a
  # credential that has never been part of the production secret contract.
  if [ -z "\${TWELVE_DATA_API_KEY:-}" ]; then
    echo \"ℹ️ TWELVE_DATA_API_KEY is not configured; provider fallback remains active.\"
  fi
  advance_deploy_step 'git_sync'
  mkdir -p $DEPLOY_STATE_DIR
  printf '%s\n' '$ROLLBACK_COMMIT' > ${DEPLOY_STATE_DIR}/PREVIOUS_GOOD_COMMIT
  PREVIOUS_FRONTEND_STATIC=\"\$(mktemp -d /tmp/tradamind-static-backup.XXXXXX)\"
  cleanup_previous_frontend_static() {
    rm -rf \"\$PREVIOUS_FRONTEND_STATIC\"
  }
  if [ -d frontend/trading-tool-frontend/out/_next/static ]; then
    cp -R frontend/trading-tool-frontend/out/_next/static/. \"\$PREVIOUS_FRONTEND_STATIC/\"
  fi
  git cat-file -e '$TARGET_COMMIT_FULL^{commit}'
  git reset --hard '$TARGET_COMMIT_FULL'
  test \"\$(git rev-parse HEAD)\" = '$TARGET_COMMIT_FULL'
  write_release_metadata() {
    local metadata_path="ops/deploy/.release_metadata.env"
    local temporary_path="\${metadata_path}.tmp.\$\$"
    umask 077
    printf 'TRADAMIND_BUILD_COMMIT_SHA=%s\nTRADAMIND_BUILD_TIME=%s\n' \
      '$TARGET_COMMIT_FULL' '$BUILD_TIMESTAMP_UTC' > \"\$temporary_path\"
    mv -f \"\$temporary_path\" \"\$metadata_path\"
  }
  write_release_metadata
  mkdir -p frontend/trading-tool-frontend/out/_next/static
  if [ -n \"\$(find \"\$PREVIOUS_FRONTEND_STATIC\" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)\" ]; then
    cp -Rn \"\$PREVIOUS_FRONTEND_STATIC/.\" frontend/trading-tool-frontend/out/_next/static/
    echo \"✅ Previous static chunks retained for browsers opened before this deploy.\"
  fi
  advance_deploy_step 'runtime_dependencies'
  bash ./ops/deploy/bootstrap_runtime_dependencies.sh

  cd backend/trading-tool-backend
  run_migration() {
    local migration=\"\$1\"
    echo \"🗃️ Applying migration \$migration (timeout \${MIGRATION_COMMAND_TIMEOUT_SECONDS}s)...\"
    timeout --foreground \"\${MIGRATION_COMMAND_TIMEOUT_SECONDS}s\" \\
      python3 backend/scripts/run_sql_migration.py \"\$migration\"
  }
  advance_deploy_step 'migration_plan'
  echo \"🧭 Validating canonical FINN V2 migration plan before schema changes...\"
  python3 -m backend.scripts.validate_finn_v2_migration_plan \\
    --deploy-script ../../ops/deploy/deploy_env.sh
  advance_deploy_step 'migrations'
  run_migration backend/scripts/migrations/2026_05_18_manual_order_idempotency.py
  run_migration backend/scripts/migrations/2026_05_24_platform_hardening_phase1.py
  run_migration backend/scripts/migrations/2026_05_24_runtime_ddl_to_migrations.py
  run_migration backend/scripts/migrations/2026_05_26_auth_refresh_sessions.py
  run_migration backend/scripts/migrations/2026_06_10_finn_product_events.py
  run_migration backend/scripts/migrations/2026_06_10_ai_usage_observability.py
  run_migration backend/scripts/migrations/2026_06_24_mobile_push_tokens.py
  run_migration backend/scripts/migrations/2026_06_28_auth_password_reset_tokens.py
  run_migration backend/scripts/migrations/2026_07_20_finn_response_trace_index.py
  run_migration backend/scripts/migrations/2026_08_05_asset_catalog.py
  run_migration backend/scripts/migrations/2026_08_05_asset_catalog_provider_routing.py
  run_migration backend/scripts/migrations/2026_08_06_user_indicator_symbol_overrides.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_foundation.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_tool_registry.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_evidence_state.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_orchestrator.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_policy_confirmation.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_reasoning.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_verified_delivery.py
  run_migration backend/scripts/migrations/2026_08_17_finn_v2_evals_cutover_execution.py
  run_migration backend/scripts/migrations/2026_08_18_finn_v2_capability_mode.py
  run_migration backend/scripts/migrations/2026_08_18_finn_v2_typed_operation_modes.py
  run_migration backend/scripts/migrations/2026_08_20_finn_v2_canonical_modes.py
  run_migration backend/scripts/migrations/2026_08_22_finn_v2_run_lifecycle_statuses.py
  run_migration backend/scripts/migrations/2026_08_22_finn_v2_dispatch_outbox.py
  run_migration backend/scripts/migrations/2026_08_22_finn_v2_remove_legacy_fact_mode.py
  run_migration backend/scripts/migrations/2026_08_23_finn_v2_conversation_context.py
  run_migration backend/scripts/migrations/2026_08_23_finn_v2_evidence_information_scope.py
  run_migration backend/scripts/migrations/2026_08_23_finn_v2_artifact_operation_contract.py
  run_migration backend/scripts/migrations/2026_08_25_canonical_user_indicator_configs.py
  run_migration backend/scripts/migrations/2026_08_25_finn_v2_indicator_config_reconciliation.py
  run_migration backend/scripts/migrations/2026_09_04_finn_v2_runtime_contract_foundation.py
  run_migration backend/scripts/migrations/2026_09_07_finn_v2_action_contract_completion.py
  run_migration backend/scripts/migrations/2026_09_08_finn_v2_action_adapter_schema.py
  run_migration backend/scripts/migrations/2026_09_19_equity_quote_provider_routing.py
  run_migration backend/scripts/migrations/2026_09_10_finn_v2_setup_tags_text_array.py
  run_migration backend/scripts/migrations/2026_09_12_finn_v2_certification_source_schema.py
  # The Strategy domain reads and writes these columns on every API path.
  # Keep this non-V2-named domain migration in the canonical rollout plan so
  # production cannot run the new repository code against the old schema.
  run_migration backend/scripts/migrations/2026_09_14_strategy_domain_multiple_strategies.py
  run_migration backend/scripts/migrations/2026_09_21_finn_v2_live_evidence_scopes.py
  run_migration backend/scripts/migrations/2026_10_04_smart_dca_source_observation.py
  run_migration backend/scripts/migrations/2026_10_06_indicator_score_flow_v2.py
  run_migration backend/scripts/migrations/2026_10_08_indicator_score_templates_v2.py
  run_migration backend/scripts/migrations/2026_10_18_sp500_score_template.py
  run_migration backend/scripts/migrations/2026_11_07_vix_gold_score_templates.py
  run_migration backend/scripts/migrations/2026_10_21_ma200_score_template.py
  run_migration backend/scripts/migrations/2026_10_26_ma50_macd_score_templates.py
  run_migration backend/scripts/migrations/2026_11_07_remaining_indicator_score_templates.py
  run_migration backend/scripts/migrations/2026_10_08_dxy_yahoo_source.py
  run_migration backend/scripts/migrations/2026_10_09_retire_ai_reflections.py
  run_migration backend/scripts/migrations/2026_10_09_retire_ai_category_insights.py
  run_migration backend/scripts/migrations/2026_10_10_bot_mode_semi_auto.py
  run_migration backend/scripts/migrations/2026_10_11_paper_virtual_funding.py
  run_migration backend/scripts/migrations/2026_10_12_bot_decision_execution_statuses.py
  run_migration backend/scripts/migrations/2026_10_14_bot_exchange_settlement.py
  run_migration backend/scripts/migrations/2026_10_15_bot_decision_reason_json.py
  run_migration backend/scripts/migrations/2026_10_15_bot_order_recovery_audit.py
  run_migration backend/scripts/migrations/2026_10_12_daily_report_score_sources.py
  run_migration backend/scripts/migrations/2026_10_12_finn_coach_feed.py
  run_migration backend/scripts/migrations/2026_10_15_portfolio_fx_rates.py
  run_migration backend/scripts/migrations/2026_10_15_live_portfolio_cash_allocations.py
  echo \"🗃️ Building FINN review ledger index concurrently (timeout \${MIGRATION_COMMAND_TIMEOUT_SECONDS}s)...\"
  timeout --foreground \"\${MIGRATION_COMMAND_TIMEOUT_SECONDS}s\" python3 -m backend.scripts.create_finn_trade_review_ledger_index
  run_migration backend/scripts/migrations/2026_10_16_finn_trade_reviews.py
  run_migration backend/scripts/migrations/2026_10_17_finn_exchange_import.py
  run_migration backend/scripts/migrations/2026_10_18_finn_exchange_movements.py
  run_migration backend/scripts/migrations/2026_10_19_finn_exchange_attested_reviews.py
  run_migration backend/scripts/migrations/2026_10_20_finn_exchange_attestation_method.py
  run_migration backend/scripts/migrations/2026_10_21_finn_bybit_derivative_evidence.py
  run_migration backend/scripts/migrations/2026_10_22_finn_trade_reflection_memory.py
  run_migration backend/scripts/migrations/2026_10_23_setup_benchmark_bounds.py
  run_migration backend/scripts/migrations/2026_10_24_finn_weekly_trade_reflections.py
  run_migration backend/scripts/migrations/2026_10_25_finn_trade_review_projection_status.py
  run_migration backend/scripts/migrations/2026_10_26_paper_cash_transfers.py
  run_migration backend/scripts/migrations/2026_10_27_paper_assessment_events.py
  run_migration backend/scripts/migrations/2026_10_27_market_price_quote_provenance.py
  run_migration backend/scripts/migrations/2026_10_28_trading_market_identity_expand.py
  run_migration backend/scripts/migrations/2026_10_28_manual_order_plan_evidence.py
  run_migration backend/scripts/migrations/2026_10_29_pair_benchmark_weights.py
  run_migration backend/scripts/migrations/2026_11_02_final_pair_candle_evidence.py
  run_migration backend/scripts/migrations/2026_11_05_pair_watchlist.py
  run_migration backend/scripts/migrations/2026_11_07_app_activity_index.py
  run_migration backend/scripts/migrations/2026_11_08_paper_execution_price_precision.py
  run_migration backend/scripts/migrations/2026_11_10_finn_manual_trade_plans.py
  run_migration backend/scripts/migrations/2026_11_12_qa_owner_reading_foreign_keys.py
  run_migration backend/scripts/migrations/2026_11_17_smart_dca_score_trigger.py
  run_migration backend/scripts/migrations/2026_11_18_smart_dca_legacy_schedule_constraint.py
  run_migration backend/scripts/migrations/2026_11_23_rsi_momentum_calibration.py
  run_migration backend/scripts/migrations/2026_11_28_finn_live_balance_observations.py
  run_migration backend/scripts/migrations/2026_12_05_finn_learning.py
  echo \"🗃️ Building FINN review exit index concurrently (timeout \${MIGRATION_COMMAND_TIMEOUT_SECONDS}s)...\"
  timeout --foreground \"\${MIGRATION_COMMAND_TIMEOUT_SECONDS}s\" python3 -m backend.scripts.create_finn_trade_review_exit_index
  advance_deploy_step 'schema_health'
  echo \"🩺 Checking FINN V2 schema contract before process startup...\"
  timeout --foreground "\${MIGRATION_COMMAND_TIMEOUT_SECONDS}s" \
    python3 -m backend.scripts.check_finn_v2_schema

  DEPLOY_STEP_ID='frontend_export'
  cd ../../frontend/trading-tool-frontend
  rm -rf .next
  # Keep hashed chunks from the previous export for tabs opened before this
  # deployment. The git-sync step restored them after reset; cleaning this
  # directory here would remove them again and break client-side navigation.
  if [ ! -f out/index.html ]; then
    echo \"❌ Prebuilt frontend export missing: frontend/trading-tool-frontend/out/index.html\" >&2
    exit 1
  fi
  echo \"✅ Using prebuilt frontend export from git (server build skipped). Previous hashed chunks remain available to open tabs.\"
  cat > out/build-info.json <<EOF
{\"service\":\"frontend\",\"commit_sha\":\"$TARGET_COMMIT_FULL\",\"build_time\":\"$BUILD_TIMESTAMP_UTC\"}
EOF

  cd ../..
  if [ ! -f \"$PM2_CONFIG\" ]; then
    echo \"❌ PM2 config $PM2_CONFIG not found on remote host.\" >&2
    exit 1
  fi
  # Keep the Stage 1 expansion idempotent. Contract only after old writers stop.
  advance_deploy_step 'paper_exit_decision_expand'
  (cd backend/trading-tool-backend && \
    run_migration backend/scripts/migrations/2026_10_26_paper_exit_decision_identity.py && \
    python3 -m backend.scripts.check_finn_v2_schema)
  paper_exit_schema_state=\"\$(cd backend/trading-tool-backend && \\
    python3 -m backend.scripts.paper_exit_migration_state | tail -n 1)\"
  if [ \"\$paper_exit_schema_state\" != expanded ] && [ \"\$paper_exit_schema_state\" != current ]; then
    echo \"Paper exit expand migration did not reach a compatible schema: \$paper_exit_schema_state\" >&2
    exit 1
  fi
  if [ \"\$paper_exit_schema_state\" = expanded ]; then
    if [ \"$DEPLOY_COMPONENT_SET\" = backend_only ]; then
      echo \"Paper exit cutover requires a full deployment so every bot writer can stop.\" >&2
      exit 1
    fi
    advance_deploy_step 'paper_exit_writer_quiesce'
    IFS=',' read -ra paper_writer_apps <<< \"\$BACKEND_APP,\$AUX_PM2_APPS,\$RETIRED_PM2_APPS\"
    for app in \"\${paper_writer_apps[@]}\"; do
      [ -n \"\$app\" ] || continue
      pm2 stop \"\$app\" >/dev/null 2>&1 || true
    done
    pm2 jlist >/tmp/tradamind_paper_exit_pm2.json
    PAPER_EXIT_WRITER_APPS=\"\$BACKEND_APP,\$AUX_PM2_APPS,\$RETIRED_PM2_APPS\" python3 - <<'PY'
import json
import os

raw = open('/tmp/tradamind_paper_exit_pm2.json', encoding='utf-8').read()
lines = raw.splitlines()
payload = next(('\n'.join(lines[i:]) for i, line in enumerate(lines)
                if line.lstrip() == '[' or line.lstrip().startswith('[{')), None)
if not payload:
    raise SystemExit('paper_exit_pm2_inventory_unavailable')
processes = json.loads(payload)
writers = set(os.environ['PAPER_EXIT_WRITER_APPS'].split(',')) - {''}
online = [process.get('name') for process in processes
          if process.get('name') in writers
          and (process.get('pm2_env') or {}).get('status') == 'online']
if online:
    raise SystemExit('paper_exit_old_writers_still_online: ' + ', '.join(online))
PY
    advance_deploy_step 'paper_exit_decision_cutover'
    (cd backend/trading-tool-backend && \
      run_migration backend/scripts/migrations/2026_10_27_paper_exit_cutover.py)
  fi
  paper_exit_schema_state=\"\$(cd backend/trading-tool-backend && \
    python3 -m backend.scripts.paper_exit_migration_state | tail -n 1)\"
  if [ \"\$paper_exit_schema_state\" != current ]; then
    echo \"Paper exit schema did not reach per-position decision identity: \$paper_exit_schema_state\" >&2
    exit 1
  fi
  market_identity_schema_state=\"\$(cd backend/trading-tool-backend && \
    python3 -m backend.scripts.trading_market_migration_state | tail -n 1)\"
  if [ \"\$market_identity_schema_state\" = expanded ]; then
    if [ \"\$DEPLOY_COMPONENT_SET\" = backend_only ]; then
      echo \"Trading-market score cutover requires a full deployment to stop old writers.\" >&2
      exit 1
    fi
    advance_deploy_step 'market_identity_writer_quiesce'
    IFS=',' read -ra market_writer_apps <<< \"\$BACKEND_APP,\$AUX_PM2_APPS,\$RETIRED_PM2_APPS\"
    for app in \"\${market_writer_apps[@]}\"; do
      [ -n \"\$app\" ] || continue
      pm2 stop \"\$app\" >/dev/null 2>&1 || true
    done
    pm2 jlist >/tmp/tradamind_market_identity_pm2.json
    MARKET_WRITER_APPS=\"\$BACKEND_APP,\$AUX_PM2_APPS,\$RETIRED_PM2_APPS\" python3 - <<'PY'
import json
import os

raw = open('/tmp/tradamind_market_identity_pm2.json', encoding='utf-8').read()
lines = raw.splitlines()
payload = next(('\n'.join(lines[i:]) for i, line in enumerate(lines)
                if line.lstrip() == '[' or line.lstrip().startswith('[{')), None)
if not payload:
    raise SystemExit('market_identity_pm2_inventory_unavailable')
processes = json.loads(payload)
writers = set(os.environ['MARKET_WRITER_APPS'].split(',')) - {''}
online = [process.get('name') for process in processes
          if process.get('name') in writers
          and (process.get('pm2_env') or {}).get('status') == 'online']
if online:
    raise SystemExit('market_identity_old_writers_still_online: ' + ', '.join(online))
PY
    advance_deploy_step 'market_identity_score_cutover'
    (cd backend/trading-tool-backend && \
      run_migration backend/scripts/migrations/2026_10_28_trading_market_identity_cutover.py)
  fi
  market_identity_schema_state=\"\$(cd backend/trading-tool-backend && \
    python3 -m backend.scripts.trading_market_migration_state | tail -n 1)\"
  if [ \"\$market_identity_schema_state\" != current ]; then
    echo \"Trading-market score schema did not reach exact-market uniqueness: \$market_identity_schema_state\" >&2
    exit 1
  fi
  PM2_DEPLOY_MODE=phased
  check_pm2_apps_online() {
    for attempt in \$(seq 1 20); do
      pm2 jlist >/tmp/tradamind_pm2_jlist.json
      if EXPECTED_PM2_APPS=\"$EXPECTED_PM2_APPS\" python3 - <<'PY'
import json
import os
import sys

expected = os.environ.get('EXPECTED_PM2_APPS', '').split()
with open('/tmp/tradamind_pm2_jlist.json', 'r', encoding='utf-8') as handle:
    raw = handle.read()

json_payload = None
lines = raw.splitlines()
for index, line in enumerate(lines):
    stripped = line.lstrip()
    if stripped == '[' or stripped.startswith('[{'):
        json_payload = '\n'.join(lines[index:])
        break

if not json_payload:
    print('❌ PM2 gate failed: jlist JSON payload not found', file=sys.stderr)
    sys.exit(1)

processes = json.loads(json_payload)
by_name = {process.get('name'): process for process in processes}
missing = [name for name in expected if name not in by_name]
not_online = {
    name: ((by_name.get(name) or {}).get('pm2_env') or {}).get('status')
    for name in expected
    if name in by_name and ((by_name.get(name) or {}).get('pm2_env') or {}).get('status') != 'online'
}

if missing or not_online:
    print('❌ PM2 gate failed: missing={} not_online={}'.format(missing, not_online), file=sys.stderr)
    sys.exit(1)

print('✅ PM2 gate passed: all expected apps online.')
PY
      then
        return 0
      fi
      echo \"⏳ Waiting for PM2 apps to settle (attempt \$attempt/20)...\" >&2
      sleep 3
    done
    return 1
  }

  wait_for_backend_health() {
    local attempts=\"\${1:-120}\"
    for i in \$(seq 1 \"\$attempts\"); do
      if curl --noproxy '*' --connect-timeout 2 --max-time 5 -fsS \\
        -H 'Host: 127.0.0.1' http://127.0.0.1:$BACKEND_PORT/api/health \\
        >/tmp/tradamind_health.json 2>/dev/null \\
        && python3 - <<'PY'
import json
import os
import sys

with open('/tmp/tradamind_health.json', 'r', encoding='utf-8') as handle:
    payload = json.load(handle)

expected = os.environ.get('TRADAMIND_BUILD_COMMIT_SHA', '')
actual = ((payload.get('build') or {}).get('commit_sha') or '')
if payload.get('status') == 'ok' and expected and actual == expected:
    raise SystemExit(0)
raise SystemExit(1)
PY
      then
        return 0
      fi
      sleep 2
    done
    return 1
  }

  wait_for_backend_listen() {
    local attempts=\"\${1:-60}\"
    for i in \$(seq 1 \"\$attempts\"); do
      if ss -ltn | grep -q \":$BACKEND_PORT \"; then
        return 0
      fi
      sleep 2
    done
    return 1
  }

  for_each_pm2_app() {
    local csv=\"\${1:-}\"
    local callback=\"\${2:-}\"
    local app
    IFS=',' read -ra pm2_apps <<< \"\$csv\"
    for app in \"\${pm2_apps[@]}\"; do
      app=\"\$(printf '%s' \"\$app\" | xargs)\"
      if [ -n \"\$app\" ]; then
        \"\$callback\" \"\$app\"
      fi
    done
  }

  pm2_delete_app() {
    local app=\"\$1\"
    pm2 delete \"\$app\" || true
  }

  pm2_start_app() {
    local app=\"\$1\"
    pm2 start $PM2_CONFIG --only \"\$app\" --update-env
  }

  wait_for_deploy_memory_headroom() {
    local available_kb
    for attempt in \$(seq 1 \"\$DEPLOY_MEMORY_HEADROOM_ATTEMPTS\"); do
      available_kb=\"\$(awk '/^MemAvailable:/ { print \$2; exit }' /proc/meminfo)\"
      if [ \"\${available_kb:-0}\" -ge \"\$MIN_DEPLOY_AVAILABLE_MEMORY_KB\" ]; then
        return 0
      fi
      echo \"⏳ Waiting for deployment memory headroom (available \${available_kb:-0} KiB; attempt \$attempt/\$DEPLOY_MEMORY_HEADROOM_ATTEMPTS)...\" >&2
      sleep 2
    done
    echo \"❌ Insufficient memory headroom for a safe backend startup.\" >&2
    return 1
  }

  wait_for_interactive_worker_ready() {
    local log_path="\$1"
    local start_line="\$2"
    for attempt in \$(seq 1 \"\$INTERACTIVE_WORKER_READY_ATTEMPTS\"); do
      if tail -n +\$((start_line + 1)) \$log_path 2>/dev/null | grep -Fq 'production-finn-interactive' \\
        && tail -n +\$((start_line + 1)) \$log_path 2>/dev/null | grep -Fq ' ready.'; then
        echo \"✅ FINN interactive worker is ready for finn_interactive.\"
        return 0
      fi
      echo \"⏳ Waiting for FINN interactive worker registration (attempt \$attempt/\$INTERACTIVE_WORKER_READY_ATTEMPTS)...\" >&2
      sleep \"\$INTERACTIVE_WORKER_READY_RETRY_DELAY_SECONDS\"
    done
    echo \"❌ FINN interactive worker never became ready for finn_interactive.\" >&2
    return 1
  }

  start_interactive_worker_first() {
    # Celery writes its startup handshake and ready signal to PM2's stderr log.
    local worker_log_path=/home/ubuntu/.pm2/logs/celery-worker-finn-interactive-error.log
    local worker_log_start_line=0
    if [[ ",\$AUX_PM2_APPS," != *,celery-worker-finn-interactive,* ]]; then
      return 0
    fi
    if [ -f "\$worker_log_path" ]; then
      worker_log_start_line=\$(wc -l < \$worker_log_path)
    fi
    DEPLOY_STEP_ID='pm2_finn_interactive'
    pm2_start_app 'celery-worker-finn-interactive'
    wait_for_interactive_worker_ready \$worker_log_path \$worker_log_start_line
  }

  start_remaining_auxiliary_apps() {
    local app
    IFS=',' read -ra pm2_apps <<< \"\$AUX_PM2_APPS\"
    for app in \"\${pm2_apps[@]}\"; do
      app=\"\$(printf '%s' \"\$app\" | xargs)\"
      if [ -n \"\$app\" ] && [ \"\$app\" != 'celery-worker-finn-interactive' ]; then
        pm2_start_app \"\$app\"
      fi
    done
  }

  restart_backend_app() {
    echo \"⚠️ Restarting backend app ${BACKEND_APP} to recover startup/bind drift.\" >&2
    for_each_pm2_app \"$BACKEND_APP\" pm2_delete_app
    for_each_pm2_app \"$BACKEND_APP\" pm2_start_app
  }

  stabilize_backend_app() {
    # The authenticated health endpoint is the readiness authority. A raw
    # socket probe can observe a retiring predecessor during PM2 handover and
    # trigger a rollback after the new backend is already serving 200.
    if wait_for_backend_health "$BACKEND_INITIAL_HEALTH_ATTEMPTS"; then
      return 0
    fi
    restart_backend_app
    wait_for_backend_health "$BACKEND_RECOVERY_HEALTH_ATTEMPTS"
  }

  rebuild_pm2_processes() {
    echo \"⚠️ Rebuilding PM2 process list with phased startup.\" >&2
    if [ \"$DEPLOY_COMPONENT_SET\" = \"backend_only\" ]; then
      for_each_pm2_app \"$BACKEND_APP\" pm2_delete_app
    else
      for_each_pm2_app \"$CORE_PM2_APPS\" pm2_delete_app
      for_each_pm2_app \"$AUX_PM2_APPS\" pm2_delete_app
      # Remove obsolete process trees before the bounded topology starts.
      for_each_pm2_app \"$RETIRED_PM2_APPS\" pm2_delete_app
    fi
    DEPLOY_STEP_ID='memory_headroom'
    if ! wait_for_deploy_memory_headroom; then
      exit 1
    fi
    DEPLOY_STEP_ID='pm2_core'
    for_each_pm2_app \"$CORE_PM2_APPS\" pm2_start_app
    DEPLOY_STEP_ID='backend_stabilization'
    if ! stabilize_backend_app; then
      echo \"❌ Backend did not become healthy during phased core startup.\" >&2
      exit 1
    fi
    if [ -n \"$AUX_PM2_APPS\" ]; then
      start_interactive_worker_first
      DEPLOY_STEP_ID='pm2_auxiliary'
      start_remaining_auxiliary_apps
    fi
    check_pm2_apps_online
  }

  if [ \"$PM2_DEPLOY_MODE\" = \"phased\" ]; then
    rebuild_pm2_processes
  else
    for_each_pm2_app \"$RETIRED_PM2_APPS\" pm2_delete_app
    if pm2 startOrReload $PM2_CONFIG --update-env && check_pm2_apps_online; then
      echo \"✅ PM2 reload completed with all expected apps online.\"
    else
      rebuild_pm2_processes
    fi

    if ! stabilize_backend_app; then
      echo \"⚠️ Backend did not become healthy after reload; retrying with clean PM2 rebuild.\" >&2
      rebuild_pm2_processes
    fi
  fi

  if ! stabilize_backend_app; then
    echo \"❌ Lightweight health did not become ready after clean PM2 rebuild.\" >&2
    exit 1
  fi

  DEPLOY_STEP_ID='finn_runtime_policy'
  if ! node ops/deploy/check_finn_runtime_policy.js; then
    echo \"❌ FINN runtime policy parity check failed after PM2 startup.\" >&2
    exit 1
  fi

  pm2 save --force

  health_ready=false
  for i in \$(seq 1 240); do
    if curl --max-time 5 -fsS -H 'Host: 127.0.0.1' http://127.0.0.1:$BACKEND_PORT/api/health >/tmp/tradamind_health.json 2>/dev/null; then
      health_ready=true
      break
    fi
    sleep 2
  done
  if [ \"\$health_ready\" != \"true\" ]; then
    echo \"❌ Lightweight health did not become ready within deploy timeout.\" >&2
    exit 1
  fi
  curl --max-time 10 -fsS -H 'Host: 127.0.0.1' http://127.0.0.1:$BACKEND_PORT/api/health
  echo
  DEPLOY_STEP_ID='deep_health'
  deep_health_ready=false
  for attempt in \$(seq 1 \"$DEEP_HEALTH_ATTEMPTS\"); do
    if curl --max-time 45 -fsS -H 'Host: 127.0.0.1' http://127.0.0.1:$BACKEND_PORT/api/system/health >/tmp/tradamind_deep_health.json; then
      cat /tmp/tradamind_deep_health.json
      echo
      if python3 - <<'PY' && python3 ops/deploy/check_worker_queue_readiness.py /tmp/tradamind_deep_health.json
import json
import os
import sys

with open('/tmp/tradamind_deep_health.json', 'r', encoding='utf-8') as handle:
    payload = json.load(handle)

status = payload.get('status')
components = payload.get('components') or {}
blocking = {
    name: data
    for name, data in components.items()
    if (data or {}).get('status') in {'down', 'error'}
}

if blocking:
    print('❌ Deep health gate failed: blocking components={}'.format(blocking), file=sys.stderr)
    sys.exit(1)

if status == 'degraded':
    if os.getenv('STRICT_DEEP_HEALTH', 'false').lower() in {'1', 'true', 'yes'}:
        print('❌ Deep health gate failed: status=degraded and STRICT_DEEP_HEALTH=true', file=sys.stderr)
        sys.exit(1)
    print('⚠️ Deep health is degraded; rollout continues because STRICT_DEEP_HEALTH=false.', file=sys.stderr)
elif status != 'ok':
    print('❌ Deep health gate failed: status={}'.format(status), file=sys.stderr)
    sys.exit(1)
else:
    print('✅ Deep health gate passed.')
PY
      then
        deep_health_ready=true
        break
      fi
    fi
    echo \"⏳ Deep health not ready yet (attempt \$attempt/$DEEP_HEALTH_ATTEMPTS); waiting ${DEEP_HEALTH_RETRY_DELAY_SECONDS}s...\" >&2
    sleep \"$DEEP_HEALTH_RETRY_DELAY_SECONDS\"
  done
  if [ \"\$deep_health_ready\" != \"true\" ]; then
    echo \"❌ Required Celery queue consumers did not become ready within deploy retry window.\" >&2
    exit 1
  fi
  if [ \"$DEPLOY_COMPONENT_SET\" != \"backend_only\" ]; then
    DEPLOY_STEP_ID='frontend_smoke'
    curl --max-time 10 -fsSI http://127.0.0.1:$FRONTEND_PORT/report | head -n 1
  fi
  cleanup_previous_frontend_static
  trap - EXIT ERR
"; then
  :
else
  deploy_exit_code=$?
  if [ "$deploy_exit_code" -eq 42 ]; then
    echo "ℹ️ ${ENVIRONMENT} deployment skipped: ${TARGET_COMMIT} is no longer the current ${BRANCH} tip."
    exit 0
  fi
  echo "❌ ${ENVIRONMENT} deployment failed for ${TARGET_COMMIT}." >&2
  if [ "$(lower_bool "${AUTO_ROLLBACK_ON_FAILURE}")" = "true" ]; then
    echo "↩️ Auto rollback naar ${ROLLBACK_COMMIT}..." >&2
    ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" \
      "cd $REMOTE_DIR && NODE_BIN=$NODE_BIN ENVIRONMENT=$ENVIRONMENT bash ./ops/deploy/rollback_env.sh $ENVIRONMENT $ROLLBACK_COMMIT" || true
  fi
  echo "Rollback command:" >&2
  echo "  ${ROLLBACK_COMMAND}" >&2
  exit 1
fi

echo "🌤️ 3. Verifying external smoke for ${ENVIRONMENT}..."
check_external() {
  local url="$1"
  local expected_csv="$2"
  local label="$3"
  local attempts="${4:-20}"
  local method="${5:-GET}"
  local header_dump="/tmp/tradamind_external_check_headers.txt"
  local body_dump="/tmp/tradamind_external_check_body.txt"

  for attempt in $(seq 1 "$attempts"); do
    rm -f "$header_dump" "$body_dump"

    local status
    if [ "$method" = "HEAD" ]; then
      status="$(curl --connect-timeout 5 --max-time 20 -sS -I -D "$header_dump" -o /dev/null -w '%{http_code}' "$url" || true)"
    else
      status="$(curl --connect-timeout 5 --max-time 20 -sS -D "$header_dump" -o "$body_dump" -w '%{http_code}' "$url" || true)"
    fi

    IFS=',' read -ra expected_statuses <<< "$expected_csv"
    local expected
    for expected in "${expected_statuses[@]}"; do
      expected="$(printf '%s' "$expected" | xargs)"
      if [ -n "$expected" ] && [ "$status" = "$expected" ]; then
        echo "✅ ${label}: ${status}"
        return 0
      fi
    done

    local location
    location="$(awk 'BEGIN{IGNORECASE=1}/^location:/{sub(/\r$/,"",$0); sub(/^location:[[:space:]]*/,"",$0); print; exit}' "$header_dump" 2>/dev/null || true)"
    if [ -n "$location" ]; then
      echo "⏳ Waiting for ${label} (attempt ${attempt}/${attempts}, got ${status}, location=${location})..." >&2
    else
      echo "⏳ Waiting for ${label} (attempt ${attempt}/${attempts}, got ${status})..." >&2
    fi
    sleep 3
  done

  echo "❌ ${label} did not reach expected statuses [${expected_csv}]." >&2
  if [ -f "$header_dump" ]; then
    echo "Response headers:" >&2
    head -n 20 "$header_dump" >&2 || true
  fi
  if [ "$method" != "HEAD" ] && [ -f "$body_dump" ]; then
    echo "Response body preview:" >&2
    head -c 500 "$body_dump" >&2 || true
    echo >&2
  fi
  return 1
}

external_smoke_failed=false
DEPLOY_STEP_ID="external_smoke"
if ! check_external "${EXTERNAL_BASE_URL}/api/health" "200" "external api health" 20 GET \
  || ! check_external "${EXTERNAL_BASE_URL}/api/system/health" "401" "external deep health gate" 20 GET \
  || ! check_external "${EXTERNAL_BASE_URL}/report" "200,302,307,308" "external report" 20 HEAD; then
  external_smoke_failed=true
fi

if [ "$external_smoke_failed" = "true" ]; then
  if [ "$(lower_bool "${STRICT_EXTERNAL_SMOKE}")" = "true" ]; then
    echo "❌ External smoke failed for ${TARGET_COMMIT}." >&2
    if [ "$(lower_bool "${AUTO_ROLLBACK_ON_FAILURE}")" = "true" ]; then
      echo "↩️ Auto rollback naar ${ROLLBACK_COMMIT}..." >&2
      ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" \
        "cd $REMOTE_DIR && NODE_BIN=$NODE_BIN ENVIRONMENT=$ENVIRONMENT bash ./ops/deploy/rollback_env.sh $ENVIRONMENT $ROLLBACK_COMMIT" || true
    fi
    record_remote_deploy_status "$DEPLOY_STEP_ID" failure 1 || true
    echo "Rollback command:" >&2
    echo "  ${ROLLBACK_COMMAND}" >&2
    exit 1
  fi
  echo "⚠️ External smoke failed for ${TARGET_COMMIT}, but rollout continues because STRICT_EXTERNAL_SMOKE=false." >&2
fi

DEPLOY_STEP_ID="release_marker"
if ! ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "
  set -euo pipefail
  cd $REMOTE_DIR
  printf '%s\n' '$ROLLBACK_COMMIT' > ${DEPLOY_STATE_DIR}/PREVIOUS_GOOD_COMMIT
  if [ -d /var/www/tradamind/ops/deploy ]; then
    printf '%s\n' '$ROLLBACK_COMMIT' | sudo tee /var/www/tradamind/ops/deploy/PREVIOUS_GOOD_COMMIT >/dev/null
  fi
"; then
  record_remote_deploy_status "$DEPLOY_STEP_ID" failure 1 || true
  exit 1
fi

if ! ssh "${SSH_ARGS[@]}" "ubuntu@$SERVER_IP" "
  set -euo pipefail
  cd $REMOTE_DIR
  RELEASE_MARKER_REASON=deployed DEPLOYMENT_VALIDATED_RELEASE=true \\
    bash ./ops/deploy/record_accepted_release.sh production $TARGET_COMMIT_FULL
"; then
  record_remote_deploy_status "$DEPLOY_STEP_ID" failure 1 || true
  exit 1
fi

record_remote_deploy_status "release_complete" success 0

echo "✅ LAST_GOOD_COMMIT atomically recorded for validated deployment ${TARGET_COMMIT_FULL}."

echo "✅ ${ENVIRONMENT} deployment complete for ${TARGET_COMMIT}."
echo "Rollback if needed:"
echo "  ${ROLLBACK_COMMAND}"
