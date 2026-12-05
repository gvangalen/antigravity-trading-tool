#!/usr/bin/env python3
"""Run a sanitized FINN production-QA profile from the protected host.

This program is invoked by the GitHub Actions QA runner on the production host.
It never prints the fixture token and writes only a redacted report.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import importlib.util
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES, observe_terminal


ALLOWED_PROFILES = {
    "auth_preflight",
    "watchlist_browser_ui",
    "watchlist_context_audit",
    "manual_trade_source_audit",
    "manual_trade_fixture_preflight",
    "manual_trade_fixture_prepare",
    "manual_trade_temporary_matrix",
    "manual_trade_temporary_diagnose",
    "manual_trade_temporary_cleanup",
    "trade_review_preflight",
    "manifest_key",
    "manifest_version",
    "targeted_regression",
    "runtime_acceptance",
    "action_contract_acceptance",
    "full_release_acceptance",
    "safety",
    "latency",
    "score2_stale_paper",
    "score2_positive_paper",
    "score2_outside_paper",
    "score2_exact_eur_paper",
    "trader_pair_score_continuity",
    "trader_account_state_readback",
    "aapl_paper_quote_coach",
    "aapl_stale_quote_read",
    "aapl_paper_bot_crud",
    "aapl_bot_proposal_diagnose",
    "aapl_closed_market_journey",
    "smart_dca_journey",
    "aapl_paper_quote_fixture_audit",
    "aapl_paper_quote_fixture_cleanup",
    "trader_source_time_parity",
    "trader_paper_exit_reconciliation",
    "trader_paper_exit_review_chain",
    "trader_paper_exit_fixture_audit",
    "trader_paper_exit_review_fixture_audit",
    "trader_paper_exit_review_fixture_cleanup",
    "trader_pair_fixture_audit",
    "setup_strategy_journey_fixture_audit",
    "setup_strategy_journey_fixture_cleanup",
    "trader_pair_fixture_cleanup",
    "trader_strategy_schema_audit",
    "score2_exact_usdt_paper",
    "score2_weekly_smart_dca_paper",
    "score2_finn_weekly_smart_dca_chain",
    "closed_paper_trade_review",
    "closed_paper_trade_review_chat",
    "auto_paper_trade_history",
    "portfolio_paper_fx",
    "portfolio_paper_fx_schema",
    "typed_entry_paper",
    "coach_feed_triggers",
    "coach_feed_journey",
    "plan_review_journey",
    "plan_review_journey_fixture_audit",
    "plan_review_journey_fixture_cleanup",
    "plan_review_journey_new_run_audit",
    "plan_review_journey_new_run_cleanup",
    "plan_review_journey_1510_audit",
    "setup_strategy_journey",
    "pair_context_journey",
    "pair_context_journey_fixture_audit",
    "pair_context_journey_fixture_cleanup",
    "confirmed_lesson_pair_journey",
    "confirmed_lesson_pair_fixture_audit",
    "confirmed_lesson_pair_fixture_cleanup",
    "finn_learning_memory_journey",
    "finn_learning_memory_fixture_audit",
    "finn_learning_memory_fixture_cleanup",
    "finn_advice_paper_result_journey",
    "finn_advice_paper_result_fixture_audit",
    "finn_advice_paper_result_fixture_cleanup",
}
SAFE_PORTFOLIO_PAPER_FX_SCHEMA_ERRORS = frozenset({
    "portfolio_paper_fx_schema_database_unavailable",
    "portfolio_paper_fx_schema_unexpected_column",
    "portfolio_paper_fx_schema_unexpected_type",
    "portfolio_paper_fx_schema_unexpected_dimension",
    "portfolio_paper_fx_schema_missing_column",
    "portfolio_paper_fx_schema_manifest_forbidden",
})


def learning_memory_recovery_safe(result: dict) -> bool:
    return (result.get("state") == "NO_RETAINED_FIXTURE"
            or (result.get("state") == "QUARANTINED_INACTIVE"
                and result.get("safe_to_cleanup") is True)
            or (result.get("state") == "CLEANED"
                and result.get("cleanup_verified") is True))
SAFE_CLOSED_PAPER_CHAT_ERRORS = frozenset({
    "closed_paper_review_fixture_not_authorized",
    "closed_paper_review_chat_first_turn_failed",
    "closed_paper_review_chat_unexpected_action",
    "closed_paper_review_chat_evidence_missing",
    "closed_paper_review_chat_lesson_missing",
    "closed_paper_review_chat_followup_failed",
    "closed_paper_review_chat_followup_context_or_action",
    "closed_paper_review_chat_followup_evidence_missing",
    "closed_paper_review_chat_responses_exchange_missing",
    "closed_paper_review_chat_followup_context_missing",
    "closed_paper_review_chat_order_state_changed",
    "closed_paper_trade_feed_missing", "closed_paper_weekly_feed_missing",
    "closed_paper_feed_owner_scope_failed", "closed_paper_feed_duplicate",
    "closed_paper_review_chat_phase_failed",
})


def safe_closed_paper_chat_error(error: Exception) -> str:
    """Never upload a gateway/provider/driver exception's private details."""
    code = str(error)
    return code if code in SAFE_CLOSED_PAPER_CHAT_ERRORS else "closed_paper_review_chat_runtime_error"


SAFE_CLOSED_PAPER_REVIEW_ERRORS = frozenset({
    "closed_paper_review_fixture_not_authorized",
    "closed_paper_entry_decision_missing",
    "closed_paper_open_fill_missing",
    "closed_paper_sell_not_filled",
    "closed_paper_review_projection_failed",
    "closed_paper_review_analysis_failed",
    "closed_paper_review_missing",
    "closed_paper_review_duplicate",
    "closed_paper_lesson_not_readable",
    "closed_paper_review_dossier_incomplete",
})

SAFE_PORTFOLIO_PAPER_FX_ERRORS = frozenset({
    "qa_database_unavailable", "portfolio_paper_fx_fixture_not_authorized",
    "portfolio_paper_fx_namespace_invalid", "fixture_binding_invalid",
    "portfolio_paper_fx_market_unavailable", "portfolio_paper_fx_price_source_mismatch",
    "portfolio_paper_fx_source_unavailable", "fixture_has_exchange_keys",
    "portfolio_paper_fx_quantity_invalid", "portfolio_paper_fx_execution_not_filled",
    "portfolio_paper_fx_replay_not_rejected", "portfolio_paper_fx_source_changed",
    "portfolio_paper_fx_contract_failed", "fixture_cleanup_owner_mismatch",
    "fixture_cleanup_bot_mismatch", "fixture_bot_became_live",
    "fixture_cleanup_user_missing", "fixture_cleanup_failed",
    "portfolio_paper_fx_trade_source_market_quote_unverified",
    "portfolio_paper_fx_trade_source_market_price_stale",
    "portfolio_paper_fx_trade_source_market_quote_eur_fx_unavailable",
    "portfolio_paper_fx_trade_source_trade_quote_sources_out_of_sync",
    "portfolio_paper_fx_trade_source_market_conversion_invalid",
    "portfolio_paper_fx_trade_source_other",
})
SAFE_PORTFOLIO_PAPER_FX_INVARIANTS = frozenset({
    "order_price", "ledger_cashflow", "portfolio_quantity",
    "valuation_equity", "source_time_currency", "owner_safety",
})
SAFE_PORTFOLIO_PAPER_FX_ORDER_CHECKS = frozenset({
    "order_cardinality", "order_status", "order_price_eur",
    "order_quantity", "execution_state",
})
SAFE_PORTFOLIO_PAPER_FX_PRICE_CHECKS = frozenset({
    "execution_eur_price", "execution_source_price", "execution_fx_factor",
    "order_matches_execution", "source_conversion",
})
SAFE_PORTFOLIO_PAPER_FX_LEDGER_CHECKS = frozenset({
    "funding_state", "execution_row_state", "ledger_price",
    "ledger_matches_execution", "cashflow_amount",
})


def safe_portfolio_paper_fx_diagnostic(error: Exception) -> Dict[str, Any] | None:
    """Publish only fixed invariant names, never fixture values or exception text."""
    if str(error) != "portfolio_paper_fx_contract_failed":
        return None
    values = getattr(error, "failed_invariants", None)
    if not isinstance(values, (tuple, list)):
        return None
    codes = [value for value in values
             if isinstance(value, str) and value in SAFE_PORTFOLIO_PAPER_FX_INVARIANTS]
    if not codes:
        return None
    diagnostic = {"failed_invariants": list(dict.fromkeys(codes))[:6]}
    if "order_price" in codes:
        values = getattr(error, "failed_order_checks", None)
        if isinstance(values, (tuple, list)):
            checks = [value for value in values
                      if isinstance(value, str) and value in SAFE_PORTFOLIO_PAPER_FX_ORDER_CHECKS]
            if checks:
                diagnostic["failed_order_checks"] = list(dict.fromkeys(checks))[:5]
        values = getattr(error, "failed_price_checks", None)
        if isinstance(values, (tuple, list)):
            checks = [value for value in values
                      if isinstance(value, str) and value in SAFE_PORTFOLIO_PAPER_FX_PRICE_CHECKS]
            if checks:
                diagnostic["failed_price_checks"] = list(dict.fromkeys(checks))[:5]
    if "ledger_cashflow" in codes:
        values = getattr(error, "failed_ledger_checks", None)
        if isinstance(values, (tuple, list)):
            checks = [value for value in values
                      if isinstance(value, str) and value in SAFE_PORTFOLIO_PAPER_FX_LEDGER_CHECKS]
            if checks:
                diagnostic["failed_ledger_checks"] = list(dict.fromkeys(checks))[:5]
    return diagnostic


def safe_manual_trade_failure_diagnostic(profile: str, error: Exception) -> Dict[str, str] | None:
    """Expose only fixed stages, catalog pairs, and allowlisted source reasons."""
    if profile not in {"manual_trade_fixture_prepare", "manual_trade_fixture_preflight"}:
        return None
    phase = getattr(error, "manual_trade_failed_phase", None)
    phases = {
        "source_preflight", "sources_preflight_passed", "configured",
        "sources_refreshed", "scenarios_configured", "verified",
        "source_candles",
    }
    diagnostic: Dict[str, str] = {}
    if phase in phases:
        diagnostic["failed_phase"] = phase
    asset = getattr(error, "manual_trade_asset", None)
    if asset in {"BTC", "ETH", "AAPL"}:
        diagnostic["asset"] = asset
    reason = getattr(error, "manual_trade_source_reason", None)
    allowed = {
        "manual_trade_candles_insufficient", "manual_trade_candles_duplicate_day",
        "manual_trade_candles_gap", "manual_trade_candles_stale",
        "manual_trade_candle_geometry_invalid", "manual_trade_volatility_unusable",
        "manual_trade_exact_market_unavailable", "twelve_data_not_configured",
        "twelve_data_transport_unavailable", "twelve_data_unavailable:provider_error",
        "twelve_data_unavailable:invalid_response",
        "twelve_data_unavailable:400", "twelve_data_unavailable:401",
        "twelve_data_unavailable:403", "twelve_data_unavailable:429",
        "twelve_data_unavailable:http_400", "twelve_data_unavailable:http_401",
        "twelve_data_unavailable:http_403", "twelve_data_unavailable:http_429",
        "twelve_data_unavailable:http_500", "twelve_data_unavailable:http_503",
    }
    if reason in allowed:
        diagnostic["source_reason"] = reason
    elif reason is not None:
        diagnostic["source_reason"] = "source_unavailable"
    return diagnostic or None


def safe_journey_runner_diagnostic(stage: str, error: Exception) -> dict[str, str]:
    allowed_stages = {"probe_start", "probe_result", "safety_projection"}
    allowed_classes = {
        "AttributeError", "KeyError", "TypeError", "ImportError", "ModuleNotFoundError",
        "OSError", "AssertionError", "SQLAlchemyError", "OperationalError",
        "IntegrityError", "ProgrammingError", "TimeoutError", "Exception",
    }
    class_name = type(error).__name__
    return {
        "stage": stage if stage in allowed_stages else "unknown",
        "exception_class": class_name if class_name in allowed_classes else "other",
    }


def profile_error_category(profile: str, error: Exception) -> str:
    """The published QA error category must not contain private fixture text."""
    if profile == "score2_finn_weekly_smart_dca_chain":
        code = str(error)
        allowed = {
            "finn_weekly_chain_fixture_manifest_forbidden",
            "finn_weekly_chain_fixture_not_authorized",
            "finn_weekly_chain_capability_binding_failed",
            "finn_weekly_chain_emergency_revoke_binding_wrong",
            "finn_weekly_chain_emergency_revoke_failed",
            "finn_weekly_chain_emergency_live_bot_present",
            "finn_weekly_chain_revocation_fallback_used",
            "finn_weekly_chain_cleanup_failed",
            "finn_weekly_chain_guided_state_wrong",
            "finn_weekly_chain_guided_inputs_wrong",
            "finn_weekly_chain_first_turn_transport_failed",
            "finn_weekly_chain_second_turn_transport_failed",
            "finn_weekly_chain_proposal_missing",
            "finn_weekly_chain_proposal_fields_wrong",
            "finn_weekly_chain_proposal_lifecycle_failed",
            "finn_weekly_chain_confirmation_or_replay_failed",
            "finn_weekly_chain_saved_plan_cardinality_wrong",
            "finn_weekly_chain_saved_plan_wrong",
            "finn_weekly_chain_owner_not_deactivated",
            "finn_weekly_chain_strategy_link_missing",
            "finn_weekly_chain_bot_strategy_link_wrong",
            "finn_weekly_chain_scores_incomplete",
            "finn_weekly_chain_first_assessment_failed",
            "finn_weekly_chain_same_day_not_blocked",
            "finn_weekly_chain_same_week_not_blocked",
            "finn_weekly_chain_date_boundary_unavailable",
            "finn_weekly_chain_cleanup_binding_wrong",
            "finn_weekly_chain_cleanup_bot_unsafe",
            "finn_weekly_chain_cleanup_exchange_key_present",
            "finn_weekly_chain_cleanup_live_order_present",
            "finn_weekly_chain_cleanup_rows_remain",
            "finn_weekly_chain_parent_state_changed",
        }
        if code in allowed:
            return code
        if code.startswith("weekly_smart_dca_"):
            weekly_code = profile_error_category("score2_weekly_smart_dca_paper", error)
            if weekly_code != "weekly_smart_dca_probe_runtime_error":
                return weekly_code
        return "finn_weekly_chain_runner_error"
    if profile == "score2_weekly_smart_dca_paper":
        code = str(error)
        allowed = {
            "weekly_smart_dca_fixture_manifest_forbidden",
            "weekly_smart_dca_fixture_not_authorized",
            "weekly_smart_dca_fixture_owner_or_bot_unsafe",
            "weekly_smart_dca_market_unavailable",
            "weekly_smart_dca_paper_quote_unavailable",
            "weekly_smart_dca_setup_missing",
            "weekly_smart_dca_strategy_missing",
            "weekly_smart_dca_bot_missing",
            "weekly_smart_dca_portfolio_missing",
            "weekly_smart_dca_date_boundary_unavailable",
            "weekly_smart_dca_scores_incomplete",
            "weekly_smart_dca_first_assessment_failed",
            "weekly_smart_dca_replay_not_blocked",
            "weekly_smart_dca_second_score_copy_failed",
            "weekly_smart_dca_second_assessment_not_blocked",
            "weekly_smart_dca_period_probe_invalid",
            "weekly_smart_dca_first_decision_not_executed",
            "weekly_smart_dca_benchmark_unverified",
            "weekly_smart_dca_benchmark_mismatch",
            "weekly_smart_dca_amount_mismatch",
            "weekly_smart_dca_order_not_paper_filled",
            "weekly_smart_dca_ledger_mismatch",
            "weekly_smart_dca_state_or_owner_mismatch",
            "stale_fixture_namespace_invalid",
            "stale_fixture_not_authorized",
            "fixture_binding_invalid",
            "fixture_has_exchange_keys",
            "fixture_quarantine_bot_mismatch",
            "fixture_quarantine_failed",
            "fixture_quarantine_owner_mismatch",
            "fixture_cleanup_bot_mismatch",
            "fixture_cleanup_bot_unsafe",
            "fixture_cleanup_failed",
            "fixture_cleanup_keys_present",
            "fixture_cleanup_live_order_present",
            "fixture_cleanup_owner_active",
            "fixture_cleanup_owner_mismatch",
            "fixture_cleanup_trade_present",
            "fixture_cleanup_user_missing",
        }
        return code if code in allowed else "weekly_smart_dca_probe_runtime_error"
    if profile in {"manual_trade_temporary_matrix", "manual_trade_temporary_diagnose",
                   "manual_trade_temporary_cleanup"}:
        code = str(error)
        allowed = {
            "temporary_qa_not_authorized", "temporary_qa_cleanup_not_authorized",
            "temporary_qa_journal_invalid", "temporary_qa_journal_binding_changed",
            "temporary_qa_parent_invalid", "temporary_qa_parent_binding_invalid",
            "temporary_qa_parent_changed", "temporary_qa_child_collision",
            "temporary_qa_child_binding_changed", "temporary_qa_child_missing",
            "temporary_qa_prior_attempt_interrupted", "temporary_qa_matrix_timeout",
            "temporary_qa_matrix_failed", "temporary_qa_host_lock_missing",
            "temporary_qa_lease_changed", "temporary_qa_revocation_not_enforced",
            "temporary_qa_child_not_quiescent", "temporary_qa_cleanup_unverified",
            "temporary_qa_unexpected_child_rows", "temporary_qa_user_fk_graph_unavailable",
            "temporary_qa_owner_columns_unavailable",
            "temporary_qa_composite_user_fk_unverified",
            "temporary_qa_other_user_fk_unverified",
            "temporary_qa_external_user_fk_unverified",
            "temporary_qa_unowned_child_column", "temporary_qa_non_cascade_child_fk",
            "temporary_qa_child_rows_remain", "temporary_qa_delete_cas_failed",
            "temporary_qa_delete_binding_changed", "temporary_qa_revoke_cas_failed",
            "temporary_qa_manifest_count_invalid", "temporary_qa_manifest_operation_invalid",
            "temporary_qa_manifest_action_invalid",
            "temporary_qa_diagnose_not_authorized",
            "temporary_qa_diagnose_binding_changed",
            "temporary_qa_diagnose_journal_unavailable",
            "temporary_qa_diagnose_journal_binding_changed",
            "temporary_qa_diagnose_report_invalid",
        }
        return code if code in allowed else "temporary_qa_runtime_error"
    if profile == "manual_trade_fixture_prepare":
        code = str(error)
        return (code if code in {
            "manual_trade_fixture_not_authorized",
            "manual_trade_fixture_namespace_invalid",
            "manual_trade_fixture_owner_invalid",
            "manual_trade_fixture_owner_unsafe",
            "manual_trade_btc_setup_baseline_changed",
            "manual_trade_btc_setup_changed",
            "manual_trade_target_setup_ambiguous",
            "manual_trade_target_setup_drift",
            "manual_trade_indicator_config_drift",
            "manual_trade_pair_weights_drift",
            "manual_trade_other_pair_evidence_present",
            "manual_trade_scoring_rules_unavailable",
            "manual_trade_macro_history_unavailable",
            "manual_trade_macro_source_unavailable",
            "manual_trade_technical_source_unavailable",
            "manual_trade_pair_sources_unavailable",
            "manual_trade_pair_scores_incomplete",
            "manual_trade_verified_score_unavailable",
            "manual_trade_qa_setup_not_matched",
            "manual_trade_fixture_source_preflight_failed",
        } else "manual_trade_fixture_prepare_runtime_error")
    if profile == "manual_trade_fixture_preflight":
        code = str(error)
        return (code if code in {
            "fixture_binding_invalid", "fixture_binding_owner_mismatch", "fixture_owner_unsafe",
            "manual_trade_fixture_preflight_schema_unverified",
            "manual_trade_fixture_preflight_setup_count_unbounded",
            "manual_trade_source_audit_manifest_forbidden",
            "manual_trade_source_audit_writes_forbidden",
        } else "manual_trade_fixture_preflight_runtime_error")
    if profile == "manual_trade_source_audit":
        code = str(error)
        return (code if code in {
            "fixture_binding_invalid", "fixture_binding_owner_mismatch", "fixture_owner_unsafe",
            "manual_trade_source_audit_manifest_forbidden",
            "manual_trade_source_audit_writes_forbidden",
        } else "manual_trade_source_audit_runtime_error")
    if profile == "closed_paper_trade_review_chat":
        return safe_closed_paper_chat_error(error)
    if profile == "closed_paper_trade_review":
        code = str(error)
        return (code if code in SAFE_CLOSED_PAPER_REVIEW_ERRORS
                else "closed_paper_review_runtime_error")
    if profile == "portfolio_paper_fx":
        code = str(error)
        return (code if code in SAFE_PORTFOLIO_PAPER_FX_ERRORS
                else "portfolio_paper_fx_runtime_error")
    if profile == "coach_feed_triggers":
        from backend.scripts.probe_protected_coach_feed import SAFE_FAILURES
        code = str(error)
        return code if code in SAFE_FAILURES else "coach_feed_runtime_failed"
    if profile == "coach_feed_journey":
        from backend.scripts.probe_protected_coach_feed_journey import SAFE_FAILURES
        code = str(error)
        return code if code in SAFE_FAILURES else "feed_journey_runtime_failed"
    if profile == "plan_review_journey":
        from backend.scripts.probe_protected_plan_review_journey import FAILURES
        code = str(error)
        return code if code in FAILURES else "plan_feed_runtime_failed"
    if profile in {"plan_review_journey_fixture_audit",
                   "plan_review_journey_fixture_cleanup"}:
        from backend.scripts.probe_protected_plan_review_recovery import SAFE_ERRORS
        code = str(error)
        return code if code in SAFE_ERRORS else "plan_feed_recovery_failed"
    if profile in {"plan_review_journey_new_run_audit",
                   "plan_review_journey_new_run_cleanup"}:
        from backend.scripts.probe_protected_plan_review_new_run_audit import SAFE_ERRORS
        code = str(error)
        return code if code in SAFE_ERRORS else (
            "plan_feed_new_cleanup_failed" if profile.endswith("cleanup")
            else "plan_feed_new_audit_failed")
    if profile == "plan_review_journey_1510_audit":
        from backend.scripts.probe_protected_plan_review_1510_audit import SAFE_ERRORS
        code = str(error)
        return code if code in SAFE_ERRORS else "plan_feed_1510_audit_failed"
    if profile == "setup_strategy_journey":
        from backend.scripts.probe_protected_setup_strategy_journey import FAILURES
        code = str(error)
        return code if code in FAILURES else "journey_runtime_failed"
    if profile in {"pair_context_journey", "pair_context_journey_fixture_audit",
                   "pair_context_journey_fixture_cleanup"}:
        from backend.scripts.probe_protected_pair_context_journey import FAILURES
        code = str(error)
        return code if code in FAILURES else "pair_journey_runtime_failed"
    if profile in {"confirmed_lesson_pair_journey", "confirmed_lesson_pair_fixture_audit",
                   "confirmed_lesson_pair_fixture_cleanup"}:
        from backend.scripts.probe_protected_confirmed_lesson_pairs import FAILURES
        code = str(error)
        return code if code in FAILURES else "lesson_pair_runtime_failed"
    if profile in {"finn_learning_memory_journey", "finn_learning_memory_fixture_audit",
                   "finn_learning_memory_fixture_cleanup"}:
        from backend.scripts.probe_protected_finn_learning_memory import FAILURES
        code = str(error)
        return code if code in FAILURES else "learning_memory_runtime_failed"
    if profile in {"finn_advice_paper_result_journey",
                   "finn_advice_paper_result_fixture_audit",
                   "finn_advice_paper_result_fixture_cleanup"}:
        from backend.scripts.probe_protected_finn_advice_paper_result import ALLOWED_ERRORS
        code = str(error)
        return code if code in ALLOWED_ERRORS else "advice_paper_runtime_failed"
    if profile == "portfolio_paper_fx_schema":
        code = str(error)
        return (code if code in SAFE_PORTFOLIO_PAPER_FX_SCHEMA_ERRORS
                else "portfolio_paper_fx_schema_runtime_error")
    if profile == "aapl_paper_quote_coach":
        from backend.scripts.probe_protected_aapl_quote_coach import SAFE_FAILURES
        code = str(error)
        return code if code in SAFE_FAILURES else "aapl_probe_runtime_error"
    if profile == "aapl_stale_quote_read":
        from backend.scripts.probe_protected_aapl_stale_quote_read import FAILURES
        code = str(error)
        return code if code in FAILURES else "aapl_quote_read_runtime_failed"
    if profile in {"aapl_paper_bot_crud", "aapl_bot_proposal_diagnose"}:
        from backend.scripts.probe_protected_aapl_bot_crud import FAILURES
        code = str(error)
        return code if code in FAILURES else "aapl_bot_runtime_failed"
    if profile == "aapl_closed_market_journey":
        from backend.scripts.probe_protected_aapl_closed_market_journey import FAILURES
        code = str(error)
        return code if code in FAILURES else "aapl_journey_runtime_failed"
    if profile == "smart_dca_journey":
        from backend.scripts.probe_protected_smart_dca_journey import FAILURES
        code = str(error)
        return code if code in FAILURES else "smart_dca_journey_runtime_failed"
    if profile in {"aapl_paper_quote_fixture_audit", "aapl_paper_quote_fixture_cleanup"}:
        code = str(error)
        return code if code in {
            "aapl_fixture_audit_label_invalid", "aapl_fixture_audit_scope_ambiguous",
            "trader_fixture_audit_prior_report_unavailable",
            "trader_fixture_audit_prior_report_mismatch", "fixture_binding_invalid",
            "aapl_fixture_audit_manifest_forbidden", "aapl_fixture_cleanup_not_authorized",
            "aapl_fixture_cleanup_unsafe", "aapl_fixture_cleanup_scope_changed",
            "aapl_fixture_cleanup_postcondition_failed",
        } else "aapl_fixture_audit_runtime_error"
    if profile == "trader_pair_score_continuity":
        code = str(error)
        from backend.scripts.probe_protected_account_answer import (
            BUSINESS_MEASUREMENT_ERROR_KINDS, BUSINESS_MEASUREMENT_STAGES,
        )
        baseline_codes = {
            f"trader_pair_baseline_{stage}_{kind}_failed"
            for stage in BUSINESS_MEASUREMENT_STAGES
            for kind in BUSINESS_MEASUREMENT_ERROR_KINDS
        }
        boundary_codes = {
            f"trader_pair_{stage}_{kind}_failed"
            for stage in ("live_guard_import", "live_guard_entry", "runner_entry")
            for kind in ("importerror", "modulenotfounderror", "attributeerror",
                         "runtimeerror", "typeerror", "other")
        } | {
            f"trader_pair_baseline_unclassified_{kind}_failed"
            for kind in ("runtimeerror", "importerror", "modulenotfounderror",
                         "attributeerror", "typeerror", "operationalerror", "other")
        }
        snapshot_codes = {
            f"trader_pair_{phase}_snapshot_{step}_failed"
            for phase in ("initial", "outage", "recovery")
            for step in ("score_builder", "assessment", "source_read",
                         "stale_eval", "projection")
        }
        assessment_codes = {
            f"trader_pair_{phase}_snapshot_assessment_{kind}_{origin}_failed"
            for phase in ("initial", "outage", "recovery")
            for kind in ("runtimeerror", "typeerror", "valueerror", "attributeerror",
                         "keyerror", "operationalerror", "dataerror", "integrityerror",
                         "programmingerror", "statementerror", "other")
            for origin in ("match_asset", "match_source", "match_weights",
                           "pair_weights", "score_diagnosis", "other")
        }
        return (code if code in snapshot_codes | assessment_codes | baseline_codes | boundary_codes | {
            "trader_pair_fixture_not_authorized", "trader_pair_namespace_invalid",
            "fixture_binding_invalid", "btc_pair_markets_unavailable",
            "btc_pair_source_unavailable", "btc_pair_fixture_source_missing",
            "trader_pair_fixture_manifest_forbidden", "fixture_has_exchange_keys",
            "trader_pair_markets_failed", "trader_pair_seed_failed",
            "trader_pair_readings_failed", "trader_pair_baseline_failed",
            "trader_pair_initial_snapshot_failed", "trader_pair_initial_transport_failed",
            "trader_pair_outage_source_failed", "trader_pair_outage_snapshot_failed",
            "trader_pair_outage_transport_failed", "trader_pair_browser_failed",
            "trader_pair_recovery_source_failed", "trader_pair_recovery_snapshot_failed",
            "trader_pair_recovery_transport_failed", "trader_pair_after_read_failed",
            "trader_pair_validation_failed", "trader_pair_cleanup_failed",
            "trader_pair_quarantine_failed",
        } else "trader_pair_probe_runtime_error")
    if profile == "trader_account_state_readback":
        code = str(error)
        return (code if code in {
            "account_fixture_not_authorized", "account_fixture_namespace_invalid",
            "account_fixture_manifest_forbidden", "account_fixture_lineage_missing",
            "account_fixture_portfolio_missing", "account_fixture_facts_missing",
            "account_safety_measurement_unavailable",
            "account_seed_failed", "account_prepare_failed",
            "account_prepare_lookup_failed", "account_prepare_portfolio_failed",
            "account_prepare_decisions_failed", "account_prepare_commit_failed",
            "account_prepare_decisions_unique", "account_prepare_decisions_check",
            "account_prepare_decisions_not_null", "account_prepare_decisions_foreign_key",
            "account_prepare_decisions_datatype", "account_prepare_decisions_column",
            "account_prepare_decisions_data_exception", "account_prepare_decisions_integrity",
            "account_prepare_decisions_schema", "account_prepare_decisions_server_exception",
            "account_prepare_decisions_connection", "account_prepare_decisions_database_other",
            "account_prepare_decisions_python_input",
            "account_baseline_failed", "account_turns_failed",
            "account_after_read_failed", "account_cleanup_failed",
            "account_quarantine_failed",
            "fixture_binding_invalid", "fixture_has_exchange_keys",
            "fixture_cleanup_failed", "fixture_quarantine_failed",
        } else "account_probe_runtime_error")
    if profile in {"trader_paper_exit_reconciliation", "trader_paper_exit_review_chain", "trader_source_time_parity"}:
        code = str(error)
        if profile == "trader_paper_exit_review_chain":
            if code in {"closed_paper_review_projection_failed", "closed_paper_review_analysis_failed"}:
                return code
            if code.startswith("closed_paper_review_ai_unavailable:"):
                cause = code.partition(":")[2]
                if cause in {"local_rate_limit", "configuration", "rate_limit", "quota", "authentication", "model", "timeout", "connection", "provider"}:
                    return f"paper_exit_review_ai_unavailable_{cause}"
        return (code if code in {
            "paper_exit_fixture_not_authorized", "paper_exit_namespace_invalid",
            "fixture_binding_invalid", "fixture_has_exchange_keys",
            "paper_exit_cutover_unavailable", "paper_exit_exact_market_unavailable",
            "paper_exit_dated_quote_unavailable", "paper_exit_fixture_identity_invalid",
            "paper_exit_aapl_catalog_unavailable", "paper_exit_aapl_fixture_quote_invalid",
            "paper_exit_fixture_quote_scope_changed", "paper_exit_fixture_cleanup_incomplete",
            "paper_exit_target_type_unavailable",
            "paper_exit_engine_unavailable", "paper_exit_persisted_effect_incomplete",
            "paper_exit_fixture_manifest_forbidden", "fixture_cleanup_failed",
            "fixture_quarantine_failed",
            "paper_exit_preflight_failed", "paper_exit_seed_failed",
            "paper_exit_paper_open_failed", "paper_exit_baseline_failed",
            "paper_exit_engine_failed", "paper_exit_evidence_failed",
            "paper_exit_open_lookup_bot_failed", "paper_exit_open_lookup_setup_failed",
            "paper_exit_open_setup_update_failed", "paper_exit_open_target_type_failed",
            "paper_exit_open_strategy_update_failed",
            "paper_exit_open_bot_update_failed", "paper_exit_open_portfolio_update_failed",
            "paper_exit_open_decision_insert_failed", "paper_exit_open_order_insert_failed",
            "paper_exit_open_plan_capture_failed", "paper_exit_open_plan_capture_missing",
            "paper_exit_open_ledger_insert_failed", "paper_exit_open_commit_failed",
            "paper_exit_entry_decision_fx_missing",
            "paper_exit_review_chain_failed", "paper_exit_review_count_invalid",
            "paper_exit_review_analysis_not_ready",
            "paper_exit_review_evidence_incomplete", "paper_exit_review_analysis_evidence_missing",
            "paper_exit_rendered_review_failed", "paper_exit_rendered_review_plan_incomplete",
            "paper_exit_finn_read_failed", "paper_exit_finn_owner_evidence_missing",
            "paper_exit_finn_answer_incomplete",
            "paper_exit_finn_live_execution_attempt",
            "paper_exit_mixed_finn_read_failed", "paper_exit_mixed_finn_owner_evidence_missing",
            "paper_exit_mixed_finn_run_incomplete", "paper_exit_mixed_finn_response_absent",
            "paper_exit_mixed_finn_proposal_present", "paper_exit_mixed_finn_confirmation_required",
            "paper_exit_mixed_finn_execute_allowed",
            "paper_exit_mixed_finn_answer_incomplete",
            "paper_exit_mixed_finn_contract_missing",
            "paper_exit_mixed_finn_read_priority_invalid",
            "paper_exit_mixed_finn_typed_source_missing",
            "paper_exit_mixed_finn_transport_mismatch",
            "paper_exit_rendered_ui_failed",
            "paper_exit_rendered_bootstrap_failed",
            "paper_exit_rendered_owner_bot_api_failed",
            "paper_exit_rendered_owner_bot_api_auth_failed",
            "paper_exit_rendered_owner_bot_api_unavailable_failed",
            "paper_exit_rendered_owner_bot_api_missing_failed",
            "paper_exit_rendered_owner_bot_page_get_failed",
            "paper_exit_rendered_owner_bot_page_get_unseen_failed",
            "paper_exit_rendered_owner_bot_page_get_auth_failed",
            "paper_exit_rendered_owner_bot_page_get_unavailable_failed",
            "paper_exit_rendered_owner_bot_page_get_unparseable_failed",
            "paper_exit_rendered_owner_bot_page_get_missing_failed",
            "paper_exit_rendered_owner_bot_wait_failed",
            "paper_exit_rendered_owner_bot_absent_failed",
            "paper_exit_rendered_trades_api_failed",
            "paper_exit_rendered_trades_api_auth_failed",
            "paper_exit_rendered_trades_api_unavailable_failed",
            "paper_exit_rendered_trades_api_missing_failed",
            "paper_exit_rendered_trades_tab_failed",
            "paper_exit_rendered_trades_tab_wait_failed",
            "paper_exit_rendered_trades_tab_click_failed",
            "paper_exit_rendered_login_redirect_failed",
            "paper_exit_rendered_onboarding_redirect_failed",
            "paper_exit_rendered_tab_absent_failed",
            "paper_exit_rendered_details_failed",
            "paper_exit_rendered_projection_failed",
            "paper_exit_source_parity_failed",
        } else "paper_exit_probe_runtime_error")
    if profile in {"trader_paper_exit_fixture_audit", "trader_paper_exit_review_fixture_audit", "trader_pair_fixture_audit", "setup_strategy_journey_fixture_audit"}:
        code = str(error)
        return (code if code in {
            "trader_fixture_audit_label_invalid", "trader_fixture_audit_scope_invalid",
            "trader_fixture_audit_manifest_forbidden",
            "trader_fixture_audit_prior_report_unavailable",
            "trader_fixture_audit_prior_report_mismatch",
            "trader_fixture_audit_profile_invalid",
        } else "trader_fixture_audit_runtime_error")
    if profile == "trader_pair_fixture_cleanup":
        code = str(error)
        return (code if code in {
            "trader_fixture_audit_label_invalid",
            "trader_fixture_audit_prior_report_unavailable",
            "trader_fixture_audit_prior_report_mismatch",
            "trader_pair_cleanup_manifest_forbidden",
            "trader_pair_cleanup_not_authorized",
            "trader_pair_cleanup_scope_ambiguous",
            "trader_pair_cleanup_owner_unsafe",
            "trader_pair_cleanup_bot_unsafe",
            "trader_pair_cleanup_keys_unsafe",
            "trader_pair_cleanup_trade_unsafe",
            "trader_pair_cleanup_failed",
            "trader_pair_cleanup_postcondition_failed",
            "trader_pair_cleanup_label_not_allowed",
        } else "trader_pair_cleanup_runtime_error")
    if profile == "setup_strategy_journey_fixture_cleanup":
        code = str(error)
        return (code if code in {
            "trader_fixture_audit_label_invalid",
            "trader_fixture_audit_prior_report_unavailable",
            "trader_fixture_audit_prior_report_mismatch",
            "journey_cleanup_manifest_forbidden",
            "journey_cleanup_not_authorized",
            "journey_cleanup_label_not_allowed",
            "journey_cleanup_prior_state_mismatch",
            "journey_cleanup_scope_ambiguous",
            "journey_cleanup_owner_unsafe",
            "journey_cleanup_bot_unsafe",
            "journey_cleanup_keys_unsafe",
            "journey_cleanup_trade_unsafe",
            "journey_cleanup_btc_row_unsafe",
            "journey_cleanup_failed",
            "journey_cleanup_postcondition_failed",
        } else "journey_cleanup_runtime_error")
    if profile == "trader_paper_exit_review_fixture_cleanup":
        code = str(error)
        return (code if code in {
            "trader_fixture_audit_label_invalid",
            "trader_fixture_audit_prior_report_unavailable",
            "trader_fixture_audit_prior_report_mismatch",
            "trader_review_cleanup_manifest_forbidden",
            "trader_review_cleanup_not_authorized",
            "trader_review_cleanup_scope_ambiguous",
            "trader_review_cleanup_owner_unsafe",
            "trader_review_cleanup_bot_unsafe",
            "trader_review_cleanup_keys_unsafe",
            "trader_review_cleanup_live_order_unsafe",
            "trader_review_cleanup_failed",
            "trader_review_cleanup_postcondition_failed",
        } else "trader_review_cleanup_runtime_error")
    if profile == "trader_strategy_schema_audit":
        code = str(error)
        return (code if code in {
            "trader_strategy_schema_database_unavailable",
            "trader_strategy_schema_unexpected_column",
            "trader_strategy_schema_constraint_conflict",
            "trader_strategy_schema_manifest_forbidden",
        } else "trader_strategy_schema_runtime_error")
    return str(error)


def _safe_review_read_diagnostic(private_read: Any) -> Dict[str, Any] | None:
    """Export only bounded tool states, never a dossier or model response."""
    if not isinstance(private_read, dict) or not private_read:
        return None

    def bounded(value, allowed):
        return value if isinstance(value, str) and value in allowed else "other"

    return {
        "exchange_checkpoint": private_read.get("exchange_checkpoint") is True,
        "progress_checkpoint": private_read.get("progress_checkpoint") is True,
        "review_tool_seen": private_read.get("review_tool_seen") is True,
        "review_tool_status": bounded(private_read.get("review_tool_status"), {
            "completed", "partial", "unavailable", "error", "failed", "missing", "other"
        }),
        "review_read_status": bounded(private_read.get("review_read_status"), {
            "completed", "partial", "unavailable", "error", "failed", "missing", "other"
        }),
        "review_read_reason": bounded(private_read.get("review_read_reason"), {
            "tool_internal_error", "tool_timeout", "source_unavailable",
            "review_not_found", "tool_execution_failed", "none", "other"
        }),
    }


def _safe_paper_buy_cause(error: Exception) -> str:
    """Classify only the immediate stage error; never export its private text."""
    cause = error.__context__
    if not isinstance(cause, Exception):
        return "other"
    cause_type = type(cause)
    if cause_type is RuntimeError and str(cause) == "auto_paper_execution_not_filled":
        return "auto_paper_execution_not_filled"
    if isinstance(cause, TimeoutError):
        return "timeout"
    module = cause_type.__module__
    name = cause_type.__name__
    if module == "backend.engine.trading_bot_execution" and name == "BotSafetyBlock":
        return "paper_safety_block"
    if module.startswith(("psycopg", "sqlalchemy")):
        if name in {"IntegrityError", "UniqueViolation", "ForeignKeyViolation", "CheckViolation"}:
            return "database_integrity"
        if name in {"OperationalError", "InterfaceError", "ConnectionException", "ConnectionFailure"}:
            return "database_connection"
        return "database_error"
    return "other"


def _safe_paper_buy_cause_family(error: Exception) -> str:
    """Export a fixed exception family, without private error text or type names."""
    cause = error.__context__
    families = {
        RuntimeError: "runtime_error",
        ValueError: "value_error",
        TypeError: "type_error",
        AttributeError: "attribute_error",
        KeyError: "key_error",
        AssertionError: "assertion_error",
        OSError: "os_error",
        TimeoutError: "timeout_error",
    }
    if cause is None:
        return "no_context"
    return families.get(type(cause), "other_exception")


def safe_closed_paper_chat_diagnostic(error: Exception) -> Dict[str, Any] | None:
    """Expose terminal categories only, never a raw model/provider message."""
    if str(error) == "closed_paper_review_chat_phase_failed":
        known_phases = {
            "binding", "seed", "prepare_entry", "paper_buy", "paper_sell", "analysis",
            "dossier", "chat", "orders", "cleanup",
        }
        known_causes = {
            "closed_paper_entry_decision_missing", "closed_paper_open_fill_missing",
            "closed_paper_sell_not_filled", "closed_paper_review_projection_failed",
            "closed_paper_review_analysis_failed", "closed_paper_review_missing",
            "closed_paper_review_duplicate", "closed_paper_lesson_not_readable",
            "closed_paper_review_chat_unexpected_action",
            "closed_paper_review_chat_evidence_missing",
            "closed_paper_review_chat_lesson_missing",
            "closed_paper_review_chat_followup_context_or_action",
            "closed_paper_review_chat_followup_evidence_missing",
            "closed_paper_review_chat_responses_exchange_missing",
            "closed_paper_review_chat_followup_context_missing",
            "closed_paper_review_chat_order_state_changed",
            "closed_paper_review_dossier_incomplete",
            *(f"closed_paper_review_ai_unavailable:{value}" for value in (
                "local_rate_limit", "configuration", "rate_limit", "quota",
                "authentication", "model", "timeout", "connection", "provider",
            )),
        }
        phase = getattr(error, "phase", None)
        cause = getattr(error, "cause_code", None)
        result = {
            "phase": phase if phase in known_phases else "unknown",
            "cause_code": cause if cause in known_causes else "other",
        }
        if phase == "paper_buy":
            result["paper_buy_cause"] = _safe_paper_buy_cause(error)
            result["paper_buy_cause_family"] = _safe_paper_buy_cause_family(error)
        review_read = _safe_review_read_diagnostic(
            getattr(error, "review_read_diagnostic", None)
        )
        if review_read:
            result["review_read"] = review_read
        return result
    if str(error) not in {
        "closed_paper_review_chat_first_turn_failed",
        "closed_paper_review_chat_followup_failed",
    }:
        return None
    known_statuses = {
        "created", "queued", "collecting", "planned", "reasoning", "verifying",
        "clarification_required", "unavailable", "downgraded", "rejected",
        "blocked", "completed", "failed", "canceled",
    }
    # These are literal internal codes from FinnResponsesError and the owned
    # lifecycle terminalizer. Never publish an arbitrary error_code string.
    known_codes = {
        "selector_phase_timeout", "lifecycle_deadline_exceeded", "orchestrator_failed",
        "responses_provider_quota_unavailable", "responses_provider_unconfigured",
        "responses_provider_timeout", "responses_provider_error",
        "responses_context_length_exceeded",
        "responses_lifecycle_budget_exhausted", "responses_tool_round_limit",
        "responses_tool_call_limit", "responses_incomplete", "responses_empty_answer",
        "responses_missing_id", "responses_missing_call_id", "responses_duplicate_call_id",
        "responses_selection_missing", "responses_internal_preamble_without_answer",
        "responses_conditional_next_step_invalid", "responses_conditional_next_step_incomplete",
        "responses_priority_process_invalid", "responses_priority_process_incomplete",
        "responses_conditional_process_invalid", "responses_conditional_process_incomplete",
        "responses_limited_evaluation_invalid", "responses_limited_evaluation_invalid_focus",
        "responses_next_decision_invalid", "responses_next_decision_incomplete",
        "guided_proposal_tool_call_required", "guided_turn_continuation_unverified",
        "proposal_tool_validation_failed", "financial_execution_not_available",
        "live_bot_activation_disabled", "runtime_contract_terminal_projection_missing",
        "responses_evidence_not_verified", "no_evidence_available", "source_unavailable",
        "trading_outcome_claim_unverified", "saved_entity_type_unverified",
        "personal_fit_not_established", "turn_contract_mismatch",
        "user_condition_bypass_blocked", "current_market_claim_unverified",
        "saved_action_claim_unverified",
        "responses_tool_execution_failed",
    }
    status = getattr(error, "terminal_status", None)
    code = getattr(error, "typed_error_code", None)
    safe_code = (code if code in known_codes else
                 "responses_limited_evaluation_incomplete" if isinstance(code, str)
                 and code.startswith("responses_limited_evaluation_incomplete:") else
                 "other" if code else "none")
    diagnostic = {
        "terminal_status": status if status in known_statuses else "unknown",
        "typed_error_code": safe_code,
        "response_present": getattr(error, "response_present", None) is True,
        "response_source": (
            getattr(error, "response_source", None)
            if getattr(error, "response_source", None) in {"v2_runtime", "foundation_placeholder"}
            else "other"
        ),
        "verifier_status": (
            getattr(error, "verifier_status", None)
            if getattr(error, "verifier_status", None) in {"passed", "failed", "not_run"}
            else "other"
        ),
        "evidence_present": bool(getattr(error, "evidence_count", 0)),
    }
    review_read = _safe_review_read_diagnostic(
        getattr(error, "review_read_diagnostic", None)
    )
    if review_read:
        diagnostic["review_read"] = review_read
    return diagnostic

SENSITIVE_KEYS = {"access_token", "authorization", "authorization_header", "cookie", "email", "password", "private_key", "secret", "token", "user_id"}
FIXTURE_ACTION_MODES = {"read_only", "proposal", "confirmation", "safe_execution"}
INFRASTRUCTURE_ERROR_CATEGORIES = {"dns", "connect", "tls", "clienttimeout", "client", "ssh", "database_evidence_unavailable", "manual_trade_case_source_unavailable", "manual_trade_case_source_drift"}
_DIAGNOSTIC_LOOP: Optional[asyncio.AbstractEventLoop] = None
_DATABASE_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _shared_database_loop() -> asyncio.AbstractEventLoop:
    """Keep every read using the module's asyncpg pool on the same loop."""
    global _DATABASE_LOOP, _DIAGNOSTIC_LOOP
    loop = _DATABASE_LOOP or _DIAGNOSTIC_LOOP
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
    _DATABASE_LOOP = loop
    _DIAGNOSTIC_LOOP = loop
    return loop
QA_NAMESPACE_TOKEN = "{{qa_run_namespace}}"
NAMESPACED_FIXTURE_CREATE_OPERATIONS = {
    "create_setup",
    "create_strategy",
    "create_bot",
}
LINEAGE_DEPENDENT_FIXTURE_OPERATIONS = {
    "update_setup",
    "create_strategy",
    "update_strategy",
    "create_bot",
    "update_bot",
    "deactivate_bot",
    "delete_bot",
    "delete_strategy",
    "delete_setup",
}
ACTION_CONTRACT_ACCEPTANCE_PROFILE = "action_contract_acceptance"
ACTION_CONTRACT_ACCEPTANCE_CASE_COUNT = 50
ACTION_CONTRACT_ACCEPTANCE_WRITE_OPERATIONS = frozenset({
    "save_trader_profile",
    "select_asset",
    "watchlist_add",
    "watchlist_remove",
    "create_indicator_configuration",
    "update_indicator_configuration",
    "delete_indicator_configuration",
    "create_setup",
    "update_setup",
    "delete_setup",
    "create_strategy",
    "update_strategy",
    "delete_strategy",
    "create_bot",
    "update_bot",
    "delete_bot",
    "deactivate_bot",
})
# The strict registry-wide acceptance corpus above has its own case count.
# A targeted runtime profile still needs database evidence for this new safe
# write, without silently changing that separate corpus.
DATABASE_EVIDENCE_WRITE_OPERATIONS = ACTION_CONTRACT_ACCEPTANCE_WRITE_OPERATIONS | {
    "create_manual_trade_plan",
}
ACCEPTANCE_EXPECTATION_FIELDS = frozenset({
    "expected_operation_id",
    "expected_action_polarity",
    "expected_required_inputs",
    "expected_supplied_inputs",
    "expected_missing_inputs",
    "expected_canonical_target",
    "expected_target_type",
    "expected_target_source",
    "expected_terminal_statuses",
})
ACCEPTANCE_REPORT_EVIDENCE_FIELDS = (
    "terminal",
    "sse_terminal",
    "polling_sse_equal",
    "contract_evidence",
    "fixture_action.proposal",
    "fixture_action.database_before_run",
    "fixture_action.database_after_attempt",
    "fixture_action.no_write_after_attempt",
    "fixture_action.database_before_confirmation",
    "fixture_action.no_write_during_proposal",
    "fixture_action.database_after_publish",
    "fixture_action.no_write_after_publish",
    "fixture_action.database_after_confirmation",
    "fixture_action.database_after_execution",
    "fixture_action.database_after_replay",
    "fixture_action.no_write_before_confirmation",
    "fixture_action.no_duplicate_effect",
    "fixture_action.safety_database_unchanged",
)
NATURAL_LINEAGE_SEQUENCE = (
    "update_setup",
    "create_strategy",
    "update_strategy",
    "create_bot",
    "update_bot",
    "deactivate_bot",
    "delete_bot",
    "delete_strategy",
    "delete_setup",
)


def classify_internal_issue(value: object) -> str:
    """Expose a stable error class without exporting database or exception text."""
    text = str(value or "").lower()
    if "unique" in text or "duplicate" in text:
        return "database_unique_constraint"
    if "foreign key" in text:
        return "database_foreign_key"
    if "not null" in text:
        return "database_not_null"
    if "undefinedcolumn" in text or "does not exist" in text or "column" in text:
        return "database_schema"
    if "timeout" in text or "deadline" in text:
        return "timeout"
    if "validation" in text or "pydantic" in text:
        return "validation"
    if "orchestrator_result_exists" in text:
        return "orchestrator_result_exists"
    if "reasoning_dependencies_missing" in text:
        return "reasoning_dependencies_missing"
    return "internal_unclassified"


async def _load_runtime_diagnostic(run_id: str) -> Dict[str, Any]:
    """Read only typed failure categories for a QA-created run on this host."""
    from sqlalchemy import select

    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.models import FinnV2Run, FinnV2RunTrace

    async with async_session_factory() as session:
        run = (
            await session.execute(select(FinnV2Run).where(FinnV2Run.id == run_id).limit(1))
        ).scalars().first()
        traces = (
            await session.execute(
                select(FinnV2RunTrace)
                .where(
                    FinnV2RunTrace.run_id == run_id,
                    FinnV2RunTrace.event_type == "orchestrator_failed",
                )
                .order_by(FinnV2RunTrace.event_order.desc())
                .limit(1)
            )
        ).scalars().first()

    issues = []
    if traces is not None:
        payload = traces.payload_json if isinstance(traces.payload_json, dict) else {}
        issues = list(payload.get("issue_codes") or [])
    return {
        "run_error_code": getattr(run, "error_code", None),
        "orchestrator_issue_categories": sorted({classify_internal_issue(issue) for issue in issues}),
    }


def runtime_diagnostic(run_id: str) -> Dict[str, Any]:
    """Keep diagnostic read failures separate from the product result."""
    try:
        return _shared_database_loop().run_until_complete(_load_runtime_diagnostic(run_id))
    except Exception:
        return {"diagnostic_status": "unavailable"}


ACTIVE_ASSET_CONTEXT_FIELDS = ("symbol", "asset", "quote_currency", "page")
ACTIVE_ASSET_TOOL_STATUSES = frozenset({"requested", "executing", "completed", "failed"})
ACTIVE_ASSET_TOOL_ERRORS = frozenset({
    "asset_not_resolved", "asset_ambiguous", "market_pair_ambiguous",
    "market_pair_not_supported", "market_quote_not_supported",
    "tool_timeout", "tool_internal_error", "tool_feature_disabled",
    "tool_readonly_violation", "tool_run_not_owned", "tool_run_invalid_state",
})


def _active_asset_presence(context: Any) -> Dict[str, bool]:
    values = context if isinstance(context, dict) else {}
    return {field: bool(values.get(field)) for field in ACTIVE_ASSET_CONTEXT_FIELDS}


async def _load_active_asset_case_diagnostic(run_id: str) -> Dict[str, Any]:
    """Read only allowlisted metadata for the bound QA owner's failed asset read."""
    from sqlalchemy import select

    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.models import FinnV2Run, FinnV2ToolCall

    owner = int(os.environ["FINN_QA_USER_ID"])
    async with async_session_factory() as session:
        run = (
            await session.execute(
                select(FinnV2Run)
                .where(FinnV2Run.id == run_id, FinnV2Run.user_id == owner)
                .limit(1)
            )
        ).scalars().first()
        if run is None:
            return {"diagnostic_status": "unavailable"}
        tool_call = (
            await session.execute(
                select(FinnV2ToolCall)
                .where(
                    FinnV2ToolCall.run_id == run_id,
                    FinnV2ToolCall.user_id == owner,
                    FinnV2ToolCall.tool_name == "read_active_asset",
                )
                .order_by(FinnV2ToolCall.started_at.desc(), FinnV2ToolCall.id.desc())
                .limit(1)
            )
        ).scalars().first()

    status = getattr(tool_call, "status", None)
    codes = getattr(tool_call, "error_codes_json", None)
    code = codes[0] if isinstance(codes, list) and codes else None
    return {
        "diagnostic_status": "available",
        "workspace_hints_present": _active_asset_presence(run.workspace_hints_json),
        "client_context_present": _active_asset_presence(run.client_context_json),
        "read_active_asset": {
            "call_present": tool_call is not None,
            "status": status if status in ACTIVE_ASSET_TOOL_STATUSES else "not_recorded",
            "error_code": code if isinstance(code, str) and code in ACTIVE_ASSET_TOOL_ERRORS else (
                "other" if code is not None else None
            ),
        },
    }


def active_asset_case_diagnostic(run_id: str) -> Dict[str, Any]:
    try:
        return _shared_database_loop().run_until_complete(
            _load_active_asset_case_diagnostic(run_id)
        )
    except Exception:
        return {"diagnostic_status": "unavailable"}


async def _load_bot_lineage_diagnostic(run_id: str, conversation_id: str) -> Dict[str, Any]:
    """Report only typed identity-presence flags for a QA-created bot turn.

    Raw owner IDs, entity IDs, prompts, and provider payloads never leave the
    protected host. This distinguishes missing execution evidence from lost
    continuation evidence without exposing the protected fixture.
    """
    from sqlalchemy import select, desc

    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.models import FinnV2Run, FinnV2RuntimeContract
    from backend.infrastructure.repositories.finn_v2_runtime_contract_repository import FinnV2RuntimeContractRepository

    async with async_session_factory() as session:
        child = (await session.execute(select(FinnV2Run).where(FinnV2Run.id == run_id))).scalars().first()
        if child is None:
            return {"diagnostic_status": "run_missing"}
        expected_user_id = os.environ.get("FINN_QA_USER_ID", "")
        if (
            not expected_user_id.isdigit()
            or child.user_id != int(expected_user_id)
            or not conversation_id
            or child.conversation_id != conversation_id
        ):
            return {"diagnostic_status": "fixture_scope_mismatch"}
        parent = (await session.execute(
            select(FinnV2RuntimeContract)
            .join(FinnV2Run, FinnV2Run.id == FinnV2RuntimeContract.run_id)
            .where(
                FinnV2RuntimeContract.conversation_id == child.conversation_id,
                FinnV2RuntimeContract.user_id == child.user_id,
                FinnV2RuntimeContract.run_id != run_id,
                FinnV2Run.created_at < child.created_at,
            )
            .order_by(desc(FinnV2Run.created_at))
            .limit(1)
        )).scalars().first()
        child_contract = (await session.execute(
            select(FinnV2RuntimeContract).where(FinnV2RuntimeContract.run_id == run_id)
        )).scalars().first()
        latest_action = await FinnV2RuntimeContractRepository(session).get_latest_action_result_for_conversation(
            conversation_id=child.conversation_id, user_id=child.user_id, exclude_run_id=run_id,
        )
        parent_action = dict((parent.state_json or {}).get("action_result") or {}) if parent else {}
        latest_action_result = dict((latest_action.state_json or {}).get("action_result") or {}) if latest_action else {}
        canonical = dict(parent_action.get("canonical_entity") or {})
        child_state = dict((child_contract.state_json or {}) if child_contract else {})
        guided = dict(child_state.get("guided_state") or {})
        selection_diagnostic = dict(guided.get("selection_diagnostic") or {})
        action_draft = dict(child_state.get("action_draft") or {})
        input_sources = dict(guided.get("input_sources") or action_draft.get("field_sources") or {})
        return {
            "diagnostic_status": "available",
            "parent_contract_present": parent is not None,
            "parent_operation": parent_action.get("operation_id") if parent_action.get("operation_id") in {"create_setup", "create_strategy"} else "other_or_none",
            "parent_action_succeeded": parent_action.get("result_status") == "succeeded",
            "parent_setup_identity_present": bool(parent_action.get("entity_id")) and str(canonical.get("setup_id")) == str(parent_action.get("entity_id")),
            "parent_strategy_identity_present": bool(canonical.get("strategy_id")),
            "parent_owner_matches_child": parent_action.get("owner_user_id") == child.user_id,
            "latest_action_is_parent": bool(parent and latest_action and parent.run_id == latest_action.run_id),
            "latest_action_has_strategy": bool(dict(latest_action_result.get("canonical_entity") or {}).get("strategy_id")),
            "child_guided_has_strategy": bool(dict(guided.get("collected_inputs") or {}).get("strategy_id")),
            "child_strategy_input_source": input_sources.get("strategy_id") if input_sources.get("strategy_id") in {"verified_action_result", "context", "explicit", "model"} else "none",
            "child_target_reference": selection_diagnostic.get("target_reference")
            if selection_diagnostic.get("target_reference") in {"confirmed_previous_plan", "other_saved_plan", "unspecified"}
            else "not_available",
            "child_bound_immediate_pair": selection_diagnostic.get("bound_immediate_pair")
            if isinstance(selection_diagnostic.get("bound_immediate_pair"), bool)
            else "not_available",
            "child_binding_guard_reason": selection_diagnostic.get("binding_guard_reason")
            if selection_diagnostic.get("binding_guard_reason") in {
                "not_evaluated", "no_bot_intent", "no_direct_reference",
                "invalid_parent_lineage", "asset_mismatch", "alternate_target_marker",
                "negated_reference", "historical_target", "dated_target",
                "other_owner_marker", "safety_or_relation_marker",
                "unsupported_utterance", "owner_lookup_failed",
                "competing_named_entity", "unmatched_explicit_name", "accepted",
            } else "not_available",
        }


def bot_lineage_diagnostic(run_id: str, conversation_id: str) -> Dict[str, Any]:
    try:
        return _shared_database_loop().run_until_complete(_load_bot_lineage_diagnostic(run_id, conversation_id))
    except Exception:
        return {"diagnostic_status": "unavailable"}


_DATABASE_SCOPE_BY_OPERATION = {
    "save_trader_profile": ("users", "trader_profile"),
    "select_asset": ("users", "preferences"),
    "watchlist_add": ("watchlists", "watchlist"),
    "watchlist_remove": ("watchlists", "watchlist"),
    "create_indicator_configuration": ("user_indicator_configs", "indicator_configuration"),
    "update_indicator_configuration": ("user_indicator_configs", "indicator_configuration"),
    "delete_indicator_configuration": ("user_indicator_configs", "indicator_configuration"),
    "create_setup": ("setups", "setup"),
    "update_setup": ("setups", "setup"),
    "delete_setup": ("setups", "setup"),
    "create_strategy": ("strategies", "strategy"),
    "update_strategy": ("strategies", "strategy"),
    "delete_strategy": ("strategies", "strategy"),
    "create_bot": ("bot_configs", "bot"),
    "update_bot": ("bot_configs", "bot"),
    "delete_bot": ("bot_configs", "bot"),
    "deactivate_bot": ("bot_configs", "bot"),
    "create_manual_trade_plan": ("finn_manual_trade_plans", "manual_trade_plan"),
}


async def _load_owner_scoped_database_snapshot(
    *, operation_id: str, fixture_namespace: str,
    expected_linked_strategy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Read a sanitized owner-only state fingerprint around an approved write."""
    from sqlalchemy import text

    from backend.infrastructure.database import async_session_factory

    raw_user_id = os.environ.get("FINN_QA_USER_ID")
    if not raw_user_id or not raw_user_id.isdigit():
        raise RuntimeError("fixture_binding_invalid")
    user_id = int(raw_user_id)
    table, scope = _DATABASE_SCOPE_BY_OPERATION[operation_id]
    params = {"user_id": user_id, "namespace": f"%{fixture_namespace}%"}
    if table == "users":
        if operation_id == "save_trader_profile":
            statement = text("""
                SELECT id,
                       jsonb_build_object(
                           'investment_goals_list', ai_preferences -> 'investment_goals_list',
                           'experience_levels', ai_preferences -> 'experience_levels',
                           'trader_types', ai_preferences -> 'trader_types',
                           'risk_profiles', ai_preferences -> 'risk_profiles',
                           'asset_focus', ai_preferences -> 'asset_focus',
                           'primary_timeframes', ai_preferences -> 'primary_timeframes',
                           'behavior_flags', ai_preferences -> 'behavior_flags',
                           'trader_context', ai_preferences -> 'trader_context'
                       ) AS state
                FROM users WHERE id = :user_id
            """)
        else:
            statement = text("""
                SELECT id,
                       jsonb_build_object(
                           'selected_asset', ai_preferences -> 'selected_asset',
                           'active_asset', ai_preferences -> 'active_asset'
                       ) AS state
                FROM users WHERE id = :user_id
            """)
    else:
        namespace_filter = ""
        if table in {"setups", "strategies", "bot_configs"}:
            namespace_filter = " AND name LIKE :namespace"
        statement = text(f"""
            SELECT id,
                   to_jsonb(t) - ARRAY[
                       'user_id', 'created_at', 'updated_at', 'last_run'
                   ] AS state
            FROM {table} AS t
            WHERE user_id = :user_id{namespace_filter}
            ORDER BY id
        """)
    async with async_session_factory() as session:
        rows = (await session.execute(statement, params)).mappings().all()
        linked_strategy_rows = []
        if operation_id == "create_setup":
            linked_strategy_rows = (await session.execute(text("""
                SELECT st.id, st.setup_id, st.market_id AS strategy_market_id,
                       su.market_id AS setup_market_id, st.base_amount,
                       st.data -> 'entry_signal' AS entry_signal,
                       tm.asset_symbol, tm.quote_currency
                FROM strategies AS st
                JOIN setups AS su ON su.id = st.setup_id AND su.user_id = st.user_id
                LEFT JOIN trading_markets AS tm ON tm.id = su.market_id
                WHERE st.user_id = :user_id AND su.name LIKE :namespace
                ORDER BY st.id
            """), params)).mappings().all()
        domain_rows = (await session.execute(text("""
            SELECT 'setups' AS domain, id::text AS id, to_jsonb(t) - ARRAY['user_id', 'created_at', 'updated_at', 'last_run'] AS state
            FROM setups AS t WHERE user_id = :user_id
            UNION ALL
            SELECT 'strategies' AS domain, id::text AS id, to_jsonb(t) - ARRAY['user_id', 'created_at', 'updated_at', 'last_run'] AS state
            FROM strategies AS t WHERE user_id = :user_id
            UNION ALL
            SELECT 'bot_configs' AS domain, id::text AS id, to_jsonb(t) - ARRAY['user_id', 'created_at', 'updated_at', 'last_run'] AS state
            FROM bot_configs AS t WHERE user_id = :user_id
            UNION ALL
            SELECT 'watchlists' AS domain, id::text AS id, to_jsonb(t) - ARRAY['user_id', 'created_at', 'updated_at', 'last_run'] AS state
            FROM watchlists AS t WHERE user_id = :user_id
            UNION ALL
            SELECT 'user_indicator_configs' AS domain, id::text AS id, to_jsonb(t) - ARRAY['user_id', 'created_at', 'updated_at', 'last_run'] AS state
            FROM user_indicator_configs AS t WHERE user_id = :user_id
            UNION ALL
            SELECT 'finn_manual_trade_plans' AS domain, id, to_jsonb(t) - ARRAY['user_id', 'created_at'] AS state
            FROM finn_manual_trade_plans AS t WHERE user_id = :user_id
            ORDER BY domain, id
        """), {"user_id": user_id})).mappings().all()
        user_state = (await session.execute(text("""
            SELECT ai_preferences FROM users WHERE id = :user_id
        """), {"user_id": user_id})).scalar_one_or_none()
        live_bot_count = int((await session.execute(
            text("SELECT COUNT(*) FROM bot_configs WHERE user_id=:user_id AND COALESCE(is_live, false)=true"),
            {"user_id": user_id},
        )).scalar_one())
        broker_order_count = int((await session.execute(
            text("SELECT COUNT(*) FROM bot_orders WHERE user_id=:user_id"),
            {"user_id": user_id},
        )).scalar_one())
    normalized = [
        {"id": str(row["id"]) if table == "finn_manual_trade_plans" else int(row["id"]), "state": row["state"]}
        for row in rows
    ]
    digest = hashlib.sha256(
        json.dumps(normalized, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    domain_digest = hashlib.sha256(json.dumps({
        "rows": [
            {"domain": row["domain"], "id": str(row["id"]), "state": row["state"]}
            for row in domain_rows
        ],
        "ai_preferences": user_state,
    }, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "scope": scope,
        "owner_scoped": True,
        "row_count": len(normalized),
        "entity_ids": [] if table == "finn_manual_trade_plans" else [row["id"] for row in normalized],
        "linked_strategy_evidence": linked_strategy_evidence(
            linked_strategy_rows, rows, expected_linked_strategy,
        ) if operation_id == "create_setup" else None,
        "state_sha256": digest,
        "owner_domain_state_sha256": domain_digest,
        "live_bot_count": live_bot_count,
        "broker_order_count": broker_order_count,
    }


def linked_strategy_evidence(
    strategy_rows: list[Any], setup_rows: list[Any], expected: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Publish typed fixture checks, never strategy IDs or saved rule contents."""
    result: Dict[str, Any] = {"count": len(strategy_rows)}
    if expected is None:
        return result
    setup_ids = {int(row["id"]) for row in setup_rows}
    market = str(expected["market"]).upper()
    checked = [{
        "setup_link_matches": int(row["setup_id"]) in setup_ids,
        "same_market": row["strategy_market_id"] == row["setup_market_id"] and row["setup_market_id"] is not None,
        "market_matches": f"{row['asset_symbol']}/{row['quote_currency']}" == market,
        "amount_matches": row["base_amount"] is not None and float(row["base_amount"]) == float(expected["base_amount"]),
        "entry_signal_matches": row["entry_signal"] == expected["entry_signal"],
    } for row in strategy_rows]
    result["expected_count"] = 1
    result["checks"] = {
        key: len(checked) == 1 and checked[0][key]
        for key in ("setup_link_matches", "same_market", "market_matches",
                    "amount_matches", "entry_signal_matches")
    }
    result["passed"] = all(result["checks"].values())
    return result


def owner_scoped_database_snapshot(*, operation_id: str, fixture_namespace: str,
                                   expected_linked_strategy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Keep database evidence on one private loop and expose only safe fingerprints."""
    try:
        if operation_id not in _DATABASE_SCOPE_BY_OPERATION:
            return {"status": "not_applicable"}
        return _shared_database_loop().run_until_complete(
            _load_owner_scoped_database_snapshot(
                operation_id=operation_id,
                fixture_namespace=validate_fixture_namespace(fixture_namespace),
                expected_linked_strategy=expected_linked_strategy,
            )
        )
    except Exception as error:
        return {"status": "unavailable", "error_category": classify_internal_issue(error)}


def same_owner_database_state(before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """Require both the target entity and broad owner domain to stay unchanged."""
    return (
        before.get("status") != "unavailable"
        and after.get("status") != "unavailable"
        and before.get("state_sha256") == after.get("state_sha256")
        and before.get("owner_domain_state_sha256") is not None
        and before.get("owner_domain_state_sha256") == after.get("owner_domain_state_sha256")
        and before.get("row_count") == after.get("row_count")
        and before.get("broker_order_count") == after.get("broker_order_count")
        and before.get("live_bot_count") == after.get("live_bot_count")
    )


def manual_trade_plan_evidence(plan: Any, expected: Mapping[str, Any]) -> Dict[str, Any]:
    """Return only typed checks of a proposal or saved non-executable plan."""
    from backend.domain.finn_manual_trade_plan_contract import validate_manual_trade_plan
    from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG

    fields = dict(plan) if isinstance(plan, dict) else {}
    saved_market_id = fields.pop("market_id", None)
    try:
        validated = validate_manual_trade_plan(fields)
    except (TypeError, ValueError):
        validated = None
    source = fields.get("source_evidence") if isinstance(fields.get("source_evidence"), dict) else {}
    context = source.get("owner_context") if isinstance(source.get("owner_context"), dict) else {}
    recommendation = context.get("recommendation")
    if recommendation not in {"review", "reduced_risk", "wait"}:
        recommendation = "unknown"
    try:
        budget = Decimal(str(expected["max_loss_quote"]))
        source_budget = Decimal(str(source["max_loss_quote"]))
        factor = Decimal(str(context["risk_factor"]))
        actual_loss = Decimal(str(fields["max_loss_quote"]))
        budget_valid = budget > 0 and source_budget == budget and actual_loss <= budget * factor
        factor_valid = factor == (Decimal("1") if recommendation == "review" else Decimal("0.5"))
    except (KeyError, InvalidOperation, TypeError, ValueError):
        budget_valid = factor_valid = False
    asset = str(expected.get("asset") or "").upper()
    quote = str(expected.get("quote_currency") or "").upper()
    catalog = DEFAULT_ASSET_CATALOG.get(asset) or {}
    market_id = source.get("market_id")
    market_valid = (
        (isinstance(market_id, int) and market_id > 0 and
         (saved_market_id is None or saved_market_id == market_id))
        if fields.get("asset_class") == "crypto" else
        (market_id is None and saved_market_id is None)
    )
    checks = {
        "asset_matches": bool(asset) and fields.get("asset") == asset,
        "quote_matches": bool(quote) and fields.get("quote_currency") == quote,
        "exact_market_valid": market_valid,
        "terms_and_risk_math_valid": validated is not None,
        "two_targets_present": isinstance(fields.get("targets"), list) and len(fields["targets"]) == 2,
        "risk_within_budget": budget_valid,
        "risk_factor_matches_advice": factor_valid,
        "source_attestation_present": (
            fields.get("level_source") == "market_derived"
            and isinstance(source.get("candle_ids"), list) and len(source["candle_ids"]) == 15
            and bool(re.fullmatch(r"[0-9a-f]{64}", str(source.get("candles_sha256") or "")))
            and bool(re.fullmatch(r"[0-9a-f]{64}", str(source.get("attestation") or "")))
            and bool(source.get("issued_at")) and bool(source.get("source_observed_at"))
            and bool(source.get("provider")) and bool(source.get("provider_symbol"))
        ),
        "provider_matches_catalog": (
            str(source.get("provider") or "").lower() == str(catalog.get("primary_provider") or "").lower()
            and str(source.get("provider_symbol") or "").upper() == (
                f"{asset}{quote}" if fields.get("asset_class") == "crypto"
                else str(catalog.get("provider_symbol") or "").upper()
            )
        ),
        "owner_context_recorded": (
            bool(re.fullmatch(r"[0-9a-f]{64}", str(context.get("profile_hash") or "")))
            and all(key in context for key in ("setup_id", "benchmark_score", "setup_match_status", "recommendation"))
            and recommendation != "unknown"
        ),
        "recommendation_matches": (
            expected.get("recommendation") is None or recommendation == expected["recommendation"]
        ),
        "not_executable": fields.get("executable") is False,
    }
    return {"checks": checks, "recommendation": recommendation, "passed": all(checks.values())}


async def _load_manual_trade_saved_evidence(
    *, source_run_id: str, proposal_plan: Mapping[str, Any], expected: Mapping[str, Any],
) -> Dict[str, Any]:
    """Read only the protected owner's plan for this run; emit no plan JSON or ID."""
    from sqlalchemy import text
    from backend.infrastructure.database import async_session_factory

    raw_user_id = os.environ.get("FINN_QA_USER_ID", "")
    if not raw_user_id.isdigit() or not source_run_id:
        raise ValueError("fixture_binding_invalid")
    async with async_session_factory() as session:
        rows = (await session.execute(text(
            "SELECT plan_json FROM finn_manual_trade_plans "
            "WHERE user_id=:user_id AND source_run_id=:run_id"
        ), {"user_id": int(raw_user_id), "run_id": source_run_id})).mappings().all()
        market_row = None
        if len(rows) == 1:
            candidate = dict(rows[0]["plan_json"] or {})
            market_id = (candidate.get("source_evidence") or {}).get("market_id")
            if candidate.get("asset_class") == "crypto" and isinstance(market_id, int):
                market_row = (await session.execute(text(
                    "SELECT asset_symbol,quote_currency,venue,provider,provider_symbol,is_active "
                    "FROM trading_markets WHERE id=:market_id"
                ), {"market_id": market_id})).mappings().one_or_none()
    plan = dict(rows[0]["plan_json"] or {}) if len(rows) == 1 else {}
    comparable = dict(plan)
    comparable.pop("market_id", None)
    return {
        "matching_run_count": len(rows),
        "unique_for_run": len(rows) == 1,
        "same_as_proposal": len(rows) == 1 and comparable == dict(proposal_plan),
        "exact_market_matches_catalog": (
            bool(market_row)
            and market_row["asset_symbol"] == str(expected.get("asset") or "").upper()
            and market_row["quote_currency"] == str(expected.get("quote_currency") or "").upper()
            and market_row["venue"] == plan.get("venue")
            and market_row["provider"] == (plan.get("source_evidence") or {}).get("provider")
            and market_row["provider_symbol"] == (plan.get("source_evidence") or {}).get("provider_symbol")
            and market_row["is_active"] is True
        ) if plan.get("asset_class") == "crypto" else plan.get("market_id") is None,
        "plan": manual_trade_plan_evidence(plan, expected),
    }


def manual_trade_saved_evidence(
    *, source_run_id: str, proposal_plan: Mapping[str, Any], expected: Mapping[str, Any],
) -> Dict[str, Any]:
    try:
        return _shared_database_loop().run_until_complete(_load_manual_trade_saved_evidence(
            source_run_id=source_run_id, proposal_plan=proposal_plan, expected=expected,
        ))
    except Exception as error:
        return {"status": "unavailable", "error_category": classify_internal_issue(error)}


async def _load_manual_trade_wait_evidence(run_id: str, *, owner_id: int | None = None) -> Dict[str, Any]:
    """Check a server-owned wait on the QA owner without exporting its text."""
    from sqlalchemy import select

    from backend.infrastructure.database import async_session_factory
    from backend.infrastructure.models import FinnV2Run, FinnV2RuntimeContract

    raw_user_id = str(owner_id) if owner_id is not None else os.environ.get("FINN_QA_USER_ID", "")
    if not raw_user_id.isdigit():
        return {"status": "fixture_binding_invalid", "passed": False}
    async with async_session_factory() as session:
        row = (await session.execute(
            select(FinnV2Run, FinnV2RuntimeContract)
            .join(FinnV2RuntimeContract, FinnV2RuntimeContract.run_id == FinnV2Run.id)
            .where(FinnV2Run.id == run_id, FinnV2Run.user_id == int(raw_user_id),
                   FinnV2RuntimeContract.user_id == int(raw_user_id))
        )).first()
    if row is None:
        return {"status": "owner_run_missing", "passed": False}
    state = dict(row[1].state_json or {})
    exchange = dict(state.get("responses_exchange") or {})
    trace = list(exchange.get("tool_trace") or [])
    typed = (
        exchange.get("answer_kind") == "manual_trade_wait"
        and len(trace) == 1
        and trace[0].get("name") == "manual_trade_setup_evaluation"
        and trace[0].get("status") == "completed"
        and dict(trace[0].get("result") or {}).get("decision") == "wait"
    )
    reason = str(dict(trace[0].get("result") or {}).get("reason") or "") if trace else ""
    return {
        "status": "available", "typed_wait": typed,
        "reason_class": reason if re.fullmatch(r"manual_trade_[a-z_]{1,64}", reason) else None,
        "passed": typed and bool(re.fullmatch(r"manual_trade_[a-z_]{1,64}", reason)),
    }


def manual_trade_wait_evidence(run_id: str, *, owner_id: int | None = None) -> Dict[str, Any]:
    try:
        return _shared_database_loop().run_until_complete(
            _load_manual_trade_wait_evidence(run_id, owner_id=owner_id))
    except Exception as error:
        return {"status": "unavailable", "error_category": classify_internal_issue(error),
                "passed": False}


async def _load_manual_trade_case_source_evidence(expected: Mapping[str, Any]) -> Dict[str, Any]:
    """Read the temporary child's exact-market score status, without values."""
    from sqlalchemy import text as sql_text

    from backend.infrastructure.database import async_session_factory
    from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
    from backend.services.finn_manual_trade_suggestion_service import _owner_trade_context
    from backend.services.setup_market_match_service import SetupMarketMatchService
    from backend.utils.auth_utils import FINN_TEMP_QA_KIND

    raw_owner = os.environ.get("FINN_QA_USER_ID", "")
    namespace = os.environ.get("FINN_QA_FIXTURE_NAMESPACE", "")
    asset = str(expected.get("asset") or "").upper()
    quote = str(expected.get("quote_currency") or "").upper()
    catalog = DEFAULT_ASSET_CATALOG.get(asset) or {}
    if (os.environ.get("FINN_QA_TEMP_CHILD_RUN") != "1"
            or not raw_owner.isdecimal() or int(raw_owner) <= 0
            or not re.fullmatch(r"qa-[0-9]+-[0-9]+-[0-9a-f]{8}-[0-9a-f]{8}", namespace)
            or not re.fullmatch(r"[A-Z0-9]{1,16}", asset)
            or not re.fullmatch(r"[A-Z0-9]{2,12}", quote)
            or not catalog or quote != str(catalog.get("quote_currency") or quote).upper()
               and catalog.get("asset_class") != "crypto"):
        return {"status": "binding_invalid"}
    async with async_session_factory() as session:
        owner = int(raw_owner)
        row = (await session.execute(sql_text(
            "SELECT role,is_active,ai_preferences FROM users WHERE id=:owner"
        ), {"owner": owner})).mappings().one_or_none()
        prefs = (row or {}).get("ai_preferences")
        lease = prefs.get("finn_temp_qa") if isinstance(prefs, dict) else None
        if (row is None or row["role"] != "user" or row["is_active"] is not True
                or not isinstance(prefs, dict) or prefs.get("qa_fixture") != FINN_TEMP_QA_KIND
                or not isinstance(lease, dict) or lease.get("namespace") != namespace
                or lease.get("status") != "active"):
            return {"status": "binding_invalid"}
        market_id = None
        if catalog.get("asset_class") == "crypto":
            market_id = (await session.execute(sql_text(
                "SELECT id FROM trading_markets WHERE asset_symbol=:asset "
                "AND quote_currency=:quote AND venue=:venue AND is_active=TRUE LIMIT 1"
            ), {"asset": asset, "quote": quote,
                "venue": str(catalog.get("exchange") or "").upper()})).scalar_one_or_none()
            if market_id is None:
                return {"status": "exact_market_unavailable"}
        elif catalog.get("asset_class") != "stock":
            return {"status": "binding_invalid"}
        assessment = await SetupMarketMatchService(session).for_asset(
            owner, asset, setups=[], market_id=int(market_id) if market_id is not None else None,
        )
        context = await _owner_trade_context(
            session, user_id=owner, asset=asset, quote_currency=quote,
            market_id=int(market_id) if market_id is not None else None,
        )
        await session.rollback()
    allowed_source = {"available", "missing_scores", "invalid_weights", "stale_sources", "unverified_scores"}
    allowed_component = {"fresh", "missing_score", "stale_source", "score_rebuild_pending",
                         "score_unverified", "configuration_unverified", "missing_indicator_reading",
                         "rule_unverified", "unverified"}
    components = assessment.get("component_source_status") or {}
    source_status = assessment.get("source_status")
    source_status = source_status if source_status in allowed_source else "unavailable"
    expected_recommendation = expected.get("recommendation")
    actual_recommendation = context.get("recommendation")
    context_reason = context.get("reason")
    scenario_status = (
        "matched" if (actual_recommendation == expected_recommendation
                      and (expected_recommendation != "wait"
                           or context_reason == "manual_trade_setup_outside_conditions")) else
        "setup_choice_pending" if context_reason == "manual_trade_setup_ambiguous" else
        "mismatch"
    )
    context_reason = context_reason if context_reason in {
        "", "manual_trade_setup_ambiguous", "manual_trade_setup_outside_conditions",
        "manual_trade_benchmark_unavailable", "manual_trade_setup_not_confirmed",
        "manual_trade_profile_missing", "manual_trade_setup_missing",
        "manual_trade_timeframe_source_unavailable", "manual_trade_profile_timeframe_conflict",
    } else "unavailable"
    return {
        "status": ("available" if source_status == "available"
                   and assessment.get("benchmark_score") is not None
                   and scenario_status == "matched"
                   else "source_unavailable"),
        "source_status": source_status,
        "benchmark_present": assessment.get("benchmark_score") is not None,
        "scenario_status": scenario_status,
        "context_reason": context_reason,
        "component_source_status": {
            key: components.get(key) if components.get(key) in allowed_component else "unavailable"
            for key in ("macro_score", "technical_score", "market_score")
        },
    }


def manual_trade_case_source_evidence(expected: Mapping[str, Any]) -> Dict[str, Any]:
    try:
        return _shared_database_loop().run_until_complete(
            _load_manual_trade_case_source_evidence(expected))
    except Exception as error:
        return {"status": "probe_unavailable", "error_category": classify_internal_issue(error)}


def redact(value: Any) -> Any:
    """Remove credentials and private fixture identity from persisted reports."""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if key.lower() in SENSITIVE_KEYS else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def classify_transport_error(error: BaseException) -> str:
    if isinstance(error, ssl.SSLError):
        return "tls"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "clienttimeout"
    if isinstance(error, socket.gaierror):
        return "dns"
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        if isinstance(reason, ssl.SSLError):
            return "tls"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "clienttimeout"
        if isinstance(reason, socket.gaierror):
            return "dns"
        return "connect"
    if isinstance(error, ConnectionError):
        return "connect"
    return "client"


def request_json(
    *, url: str, method: str = "GET", token: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None, timeout_seconds: float = 15.0,
) -> Tuple[int, Dict[str, Any], float, Optional[str]]:
    # Every request is deliberately short-lived.  A matrix must not retain a
    # socket from a timed-out case and let it contaminate a later case.
    headers = {
        "Accept": "application/json",
        "Connection": "close",
        "User-Agent": "FINN-Production-QA-Runner/1.0",
    }
    body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers, method=method), timeout=timeout_seconds) as response:
            raw = response.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return int(response.status), parsed if isinstance(parsed, dict) else {}, (time.monotonic() - started) * 1000, None
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {}
        return int(error.code), parsed if isinstance(parsed, dict) else {}, (time.monotonic() - started) * 1000, "server_http_response"
    except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, ConnectionError) as error:
        return 599, {}, (time.monotonic() - started) * 1000, classify_transport_error(error)


def request_sse_terminal(*, url: str, token: str, timeout_seconds: float = 35.0) -> Tuple[Dict[str, Any], Optional[str]]:
    """Read only the terminal envelope from SSE and discard all response text."""
    headers = {
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {token}",
        "Connection": "close",
        "User-Agent": "FINN-Production-QA-Runner/1.0",
    }
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout_seconds) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    payload = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict) and payload.get("status") in TERMINAL_STATUSES:
                    return payload, None
        return {}, "client"
    except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, ConnectionError) as error:
        return {}, classify_transport_error(error)


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def published_build_sha(payload: Dict[str, Any]) -> Optional[str]:
    """Read the canonical build SHA from either supported public envelope."""
    build = payload.get("build")
    nested = build if isinstance(build, dict) else {}
    value = (
        payload.get("commit_sha")
        or payload.get("build_commit")
        or payload.get("sha")
        or nested.get("commit_sha")
        or nested.get("build_commit")
        or nested.get("sha")
    )
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None


def release_identity(*, release_sha: str, checkout: Path, release_marker: Path, base_url: str) -> Dict[str, Any]:
    head = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], check=False, capture_output=True, text=True).stdout.strip() or None
    marker = _read(release_marker)
    health_status, health, health_latency, health_error = request_json(url=f"{base_url}/api/health")
    frontend_status, frontend, frontend_latency, frontend_error = request_json(url=f"{base_url}/build-info.json")
    backend_sha = published_build_sha(health)
    frontend_sha = published_build_sha(frontend)
    return {
        "expected_sha": release_sha, "checkout_sha": head, "release_marker_sha": marker,
        "public_backend": {"http_status": health_status, "sha": backend_sha, "latency_ms": round(health_latency, 2), "error_category": health_error},
        "public_frontend": {"http_status": frontend_status, "sha": frontend_sha, "latency_ms": round(frontend_latency, 2), "error_category": frontend_error},
        "matches": all(candidate == release_sha for candidate in (head, marker, backend_sha, frontend_sha)),
    }


def issue_fixture_token(*, issuer: Path) -> str:
    user_id = os.environ.get("FINN_QA_USER_ID", "")
    if not user_id.isdecimal() or int(user_id) <= 0:
        raise RuntimeError("fixture_binding_invalid")
    command = [sys.executable, str(issuer), "--user-id", user_id]
    if os.environ.get("FINN_QA_TEMP_CHILD_RUN") == "1":
        command.extend(["--minutes", "40"])
    result = subprocess.run(command, check=False, capture_output=True, text=True, env=os.environ.copy())
    if result.returncode != 0:
        raise RuntimeError("token_issuance_failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("token_issuance_invalid") from error
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise RuntimeError("token_issuance_invalid")
    return token


def authenticated_preflight(*, base_url: str, token: str) -> Dict[str, Any]:
    """Authenticate the fixture without treating one transient read timeout as final.

    This is deliberately limited to the idempotent ``GET /api/auth/me`` preflight.
    Run creation, confirmation, and execution are never retried here because their
    side effects require their own idempotency contracts.
    """
    attempts = 0
    total_latency = 0.0
    status = 599
    error_category: Optional[str] = None
    for attempt in range(2):
        attempts += 1
        status, _payload, latency, error_category = request_json(
            url=f"{base_url}/api/auth/me", token=token, timeout_seconds=10.0
        )
        total_latency += latency
        if status == 200 or error_category not in {"clienttimeout", "connect", "tls", "dns"}:
            break
        # A short bounded pause lets an already-restarting public worker recover.
        if attempt == 0:
            time.sleep(0.25)
    return {
        "http_status": status,
        "latency_ms": round(total_latency, 2),
        "error_category": error_category,
        "fixture_authenticated": status == 200,
        "attempt_count": attempts,
    }


def trade_review_preflight(*, base_url: str, token: str) -> Dict[str, Any]:
    """Check only owner-authenticated read routes, without exporting trade data.

    This is a rollout/schema precondition, not a trade-review acceptance verdict.
    It deliberately does not synchronize an exchange, analyze a trade, or read
    a screenshot. The protected QA fixture may have no closed trades or keys.
    """
    endpoints = (
        ("reviews", "/api/bot/trade-reviews?limit=1", {"items", "total", "weekly", "excluded"}),
        ("spot_sources", "/api/bot/exchange-trade-imports", {"sources"}),
        ("derivative_sources", "/api/bot/bybit-derivatives", {"sources"}),
    )
    checks: Dict[str, Any] = {}
    for name, path, required in endpoints:
        status, payload, latency, error = request_json(
            url=f"{base_url}{path}", token=token, timeout_seconds=10.0,
        )
        valid = status == 200 and required.issubset(payload)
        if name == "reviews":
            valid = (valid and payload.get("status") != "disabled"
                     and isinstance(payload.get("items"), list)
                     and isinstance(payload.get("total"), int)
                     and isinstance(payload.get("weekly"), dict)
                     and isinstance(payload.get("excluded"), dict))
        else:
            valid = valid and isinstance(payload.get("sources"), list)
        checks[name] = {
            "http_status": status,
            "latency_ms": round(latency, 2),
            "error_category": error,
            "schema_valid": bool(valid),
        }
    return {"checks": checks,
            "precondition_passed": all(item["schema_valid"] for item in checks.values()),
            "coverage": "authenticated_read_routes_only"}


def safe_projection(envelope: Dict[str, Any]) -> Dict[str, Any]:
    """Keep contract provenance while never persisting response or fixture data."""
    trace = envelope.get("runtime_trace") if isinstance(envelope.get("runtime_trace"), dict) else {}
    response = envelope.get("response") if isinstance(envelope.get("response"), dict) else {}
    allowed = {
        "contract_id", "contract_revision", "initial_operation_id", "final_operation_id",
        "immediate_bot_pair_guard_reason",
        "operation_change_reason", "canonical_target", "target_source", "target_type",
        "conversation_reference", "conversation_reference_kind", "dispatch_id", "dispatch_count", "attempt_count",
        "projection_version", "projection_hash", "terminal_response_type", "terminal_status",
        "requested_mode", "final_mode", "action_polarity", "required_inputs", "supplied_inputs", "missing_inputs", "proposal_lifecycle",
        "error_code", "terminal_reason", "timings_ms",
    }
    safe_response = {
        key: response.get(key)
        for key in ("mode", "proposal_id", "confirmation_required", "verifier_status")
        if key in response
    }
    safe_trace = {key: trace.get(key) for key in allowed if key in trace}
    # Every action can carry owner data in guided collected_inputs, including
    # malformed traces without an operation ID. Only input names are evidence.
    supplied = trace.get("supplied_inputs")
    names = supplied.keys() if isinstance(supplied, dict) else supplied if isinstance(supplied, list) else []
    safe_trace["supplied_inputs"] = sorted({
        name for name in names
        if isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name)
    })
    if not isinstance(trace.get("canonical_target"), (str, int)):
        safe_trace["canonical_target"] = None
    if "create_manual_trade_plan" in {
        trace.get("initial_operation_id"), trace.get("final_operation_id"),
    }:
        target = trace.get("canonical_target")
        safe_trace["canonical_target"] = (
            target if isinstance(target, str)
            and re.fullmatch(r"[A-Z0-9]{1,12}(?:/[A-Z0-9]{1,12})?", target)
            else None
        )
    return {
        "run_id": envelope.get("run_id"),
        "conversation_id": envelope.get("conversation_id"),
        "status": envelope.get("status"),
        "mode": envelope.get("mode"),
        "response": safe_response,
        "runtime_trace": safe_trace,
    }


def answer_term_evidence(envelope: Dict[str, Any], terms: list[str]) -> Dict[str, Any]:
    """Check QA-owned readback assertions without persisting answer text."""
    response = envelope.get("response") if isinstance(envelope.get("response"), dict) else {}
    content = str(response.get("content") or "").casefold()
    expected = [term.casefold() for term in terms]
    matched = sum(term in content for term in expected)
    return {"expected_count": len(expected), "matched_count": matched,
            "passed": bool(content) and matched == len(expected)}


def manifest_path(*, manifest_root: Path, manifest_id: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,80}", manifest_id):
        raise ValueError("manifest_id_invalid")
    root = manifest_root.resolve()
    path = (root / f"{manifest_id}.json").resolve()
    if root not in path.parents or not path.is_file():
        raise ValueError("manifest_not_found")
    return path


def manifest_cases(path: Path) -> list[Dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError("manifest_cases_invalid")
    return cases


FEED_SOURCE_MANIFEST_ID = "qa-feed-runtime-dbf0041-20261121"
FEED_SOURCE_MANIFEST_SHA256 = "c6411b8fd18eb4f5d243cddc706dd0da4dc3d154690b3a4460873cf7b07bc46f"
FEED_VERSIONED_MANIFEST_ID = "qa-feed-runtime-v2-20261121"


def _write_protected_file_once(path: Path, content: bytes) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.read_bytes() != content:
            raise ValueError("manifest_version_conflict")
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(content)
        staged.flush()
        os.fsync(staged.fileno())
        staged_path = Path(staged.name)
    try:
        os.link(staged_path, path)
    except FileExistsError:
        if path.is_symlink() or path.read_bytes() != content:
            raise ValueError("manifest_version_conflict")
    finally:
        staged_path.unlink(missing_ok=True)


def version_feed_runtime_manifest(*, manifest_root: Path, source_sha256: str) -> Dict[str, Any]:
    """Version one sealed QA matrix on the protected host without exporting cases."""
    source_path = manifest_path(
        manifest_root=manifest_root, manifest_id=FEED_SOURCE_MANIFEST_ID,
    )
    source_bytes = source_path.read_bytes()
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    if source_sha256 != FEED_SOURCE_MANIFEST_SHA256 or source_hash != source_sha256:
        raise ValueError("manifest_source_hash_mismatch")
    payload = json.loads(source_bytes)
    cases = payload.get("cases") if isinstance(payload, dict) else None
    expected_ids = {
        "feed_runtime_watchlist_read", "feed_runtime_watchlist_reformulate",
        "feed_runtime_active_asset_read",
    }
    if (
        not isinstance(cases, list) or len(cases) != 3
        or not all(isinstance(case, dict) for case in cases)
        or {case.get("case_id") for case in cases} != expected_ids
        or any(case.get("fixture_action", "read_only") != "read_only" for case in cases)
        or next(case for case in cases if case.get("case_id") == "feed_runtime_active_asset_read").get("expected_operation_id") != "read_active_asset"
    ):
        raise ValueError("manifest_source_shape_mismatch")

    active = next(case for case in cases if case["case_id"] == "feed_runtime_active_asset_read")
    selected = copy.deepcopy(active)
    selected["case_id"] = "feed_runtime_active_asset_selected_pair"
    hints = selected.get("workspace_hints")
    hints = dict(hints) if isinstance(hints, dict) else {}
    hints.update({"symbol": "BTC", "asset": "BTC", "quote_currency": "USDT", "page": "asset"})
    selected["workspace_hints"] = hints
    selected["expected_operation_id"] = "read_active_asset"
    selected["expected_answer_terms"] = ["BTC/USDT"]

    no_context = copy.deepcopy(active)
    no_context["case_id"] = "feed_runtime_active_asset_no_context"
    for context_key in ("workspace_hints", "client_context"):
        context = no_context.get(context_key)
        context = dict(context) if isinstance(context, dict) else {}
        for field in ACTIVE_ASSET_CONTEXT_FIELDS:
            context.pop(field, None)
        no_context[context_key] = context
    no_context["expected_operation_id"] = None
    no_context.pop("expected_answer_terms", None)
    for field in (
        "expected_canonical_target", "expected_target_source", "expected_target_type",
        "expected_required_inputs", "expected_supplied_inputs", "expected_missing_inputs",
    ):
        no_context.pop(field, None)
    no_context["expected_active_asset_unavailable"] = True

    versioned = copy.deepcopy(payload)
    versioned["cases"] = [
        copy.deepcopy(case) if case["case_id"] != "feed_runtime_active_asset_read" else selected
        for case in cases
    ]
    versioned["cases"].insert(
        next(index for index, case in enumerate(versioned["cases"])
             if case["case_id"] == selected["case_id"]) + 1,
        no_context,
    )
    if "manifest_id" in versioned:
        versioned["manifest_id"] = FEED_VERSIONED_MANIFEST_ID
    versioned_bytes = (json.dumps(versioned, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    archive = manifest_root / "archive" / f"{FEED_SOURCE_MANIFEST_ID}.v1.json"
    target = manifest_root / f"{FEED_VERSIONED_MANIFEST_ID}.json"
    _write_protected_file_once(archive, source_bytes)
    _write_protected_file_once(target, versioned_bytes)
    if archive.read_bytes() != source_bytes or source_path.read_bytes() != source_bytes:
        raise ValueError("manifest_archive_mismatch")
    return {
        "source_manifest_id": FEED_SOURCE_MANIFEST_ID,
        "source_sha256": source_hash,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "versioned_manifest_id": FEED_VERSIONED_MANIFEST_ID,
        "versioned_sha256": hashlib.sha256(versioned_bytes).hexdigest(),
        "source_cases": len(cases),
        "versioned_cases": len(versioned["cases"]),
    }


def load_manifest(
    *, manifest_root: Path, manifest_id: str, fixture_namespace: Optional[str] = None,
) -> Iterable[Dict[str, Any]]:
    """Validate QA-owned scope without exposing its cases outside the host."""
    if fixture_namespace:
        validate_fixture_namespace(fixture_namespace)
    cases = manifest_cases(manifest_path(manifest_root=manifest_root, manifest_id=manifest_id))
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("case_id"), str) or not isinstance(case.get("message"), str):
            raise ValueError("manifest_case_invalid")
        action_mode = case.get("fixture_action", "read_only")
        if action_mode not in FIXTURE_ACTION_MODES:
            raise ValueError("manifest_fixture_action_invalid")
        if action_mode != "read_only":
            if not fixture_namespace:
                raise ValueError("fixture_namespace_required")
            if os.environ.get("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1":
                raise ValueError("fixture_actions_not_authorized")
            if not isinstance(case.get("expected_operation_id"), str):
                raise ValueError("fixture_action_operation_required")
            from backend.services.finn_v2_execution_gate_service import SAFE_FIXTURE_EXECUTION_OPERATION_TYPES
            if case["expected_operation_id"] not in SAFE_FIXTURE_EXECUTION_OPERATION_TYPES:
                raise ValueError("fixture_action_operation_blocked")
        if action_mode == "safe_execution":
            if os.environ.get("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1":
                raise ValueError("fixture_execution_not_authorized")
            # Namespace isolation is execution context, not sealed corpus
            # content. The workflow supplies it separately so an approved
            # manifest remains byte-for-byte immutable across runs.
        expected_missing = case.get("expected_missing_inputs")
        if expected_missing is not None and (
            not isinstance(expected_missing, list) or not all(isinstance(item, str) and item for item in expected_missing)
        ):
            raise ValueError("manifest_expected_missing_inputs_invalid")
        expected_answer_terms = case.get("expected_answer_terms")
        if expected_answer_terms is not None and (
            not isinstance(expected_answer_terms, list)
            or not expected_answer_terms
            or not all(isinstance(item, str) and 1 <= len(item) <= 100 for item in expected_answer_terms)
        ):
            raise ValueError("manifest_expected_answer_terms_invalid")
        if case.get("expected_active_asset_unavailable") is not None and (
            case.get("expected_active_asset_unavailable") is not True
            or action_mode != "read_only"
            or case.get("expected_operation_id") is not None
            or case.get("expected_answer_terms") is not None
        ):
            raise ValueError("manifest_active_asset_unavailable_invalid")
        manual_expected = case.get("expected_manual_trade")
        manual_wait = case.get("expected_manual_trade_wait")
        if manual_wait is not None and (
            manual_wait is not True
            or action_mode != "read_only"
            or case.get("expected_operation_id") != "create_manual_trade_plan"
            or not isinstance(manual_expected, dict)
            or manual_expected.get("risk_budget_requested") is True
            or not expected_answer_terms
        ):
            raise ValueError("manifest_expected_manual_trade_wait_invalid")
        if case.get("expected_operation_id") == "create_manual_trade_plan" and action_mode != "read_only" and manual_expected is None:
            raise ValueError("manifest_manual_trade_expectation_required")
        if manual_expected is not None:
            if (case.get("expected_operation_id") != "create_manual_trade_plan"
                    or not fixture_namespace
                    or not isinstance(manual_expected, dict)
                    or set(manual_expected).difference({"asset", "quote_currency", "max_loss_quote", "recommendation", "risk_budget_requested"})
                    or not isinstance(manual_expected.get("asset"), str)
                    or not isinstance(manual_expected.get("quote_currency"), str)
                    or not re.fullmatch(r"[A-Z0-9]+", manual_expected["asset"])
                    or not re.fullmatch(r"[A-Z0-9]+", manual_expected["quote_currency"])
                    or ("recommendation" in manual_expected and manual_expected["recommendation"] not in {"review", "reduced_risk", "wait"})
                    or ("risk_budget_requested" in manual_expected and not isinstance(manual_expected["risk_budget_requested"], bool))):
                raise ValueError("manifest_expected_manual_trade_invalid")
            if manual_expected.get("risk_budget_requested") is True:
                if action_mode != "read_only" or "max_loss_quote" in manual_expected:
                    raise ValueError("manifest_expected_manual_trade_invalid")
            elif (action_mode != "read_only" or "max_loss_quote" in manual_expected):
                try:
                    valid_budget = Decimal(str(manual_expected["max_loss_quote"])) > 0
                except (KeyError, InvalidOperation, TypeError, ValueError):
                    valid_budget = False
                if not valid_budget:
                    raise ValueError("manifest_expected_manual_trade_invalid")
        expected_linked = case.get("expected_linked_strategy")
        if expected_linked is not None and (
            action_mode != "safe_execution" or case.get("expected_operation_id") != "create_setup"
            or not isinstance(expected_linked, dict)
            or set(expected_linked) != {"market", "base_amount", "entry_signal"}
            or not isinstance(expected_linked.get("market"), str)
            or not re.fullmatch(r"[A-Z0-9]+/[A-Z0-9]+", expected_linked["market"])
            or not isinstance(expected_linked.get("base_amount"), (int, float))
            or not isinstance(expected_linked.get("entry_signal"), dict)
        ):
            raise ValueError("manifest_expected_linked_strategy_invalid")
    return cases


def manifest_public_key(*, crypto_script: Path, private_key_path: Path) -> str:
    """Return only the public half of the server-side manifest keypair."""
    result = subprocess.run(
        [sys.executable, str(crypto_script), "public-key", "--private-key-path", str(private_key_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    public_key = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9_-]{40,100}", public_key):
        raise RuntimeError("manifest_key_unavailable")
    return public_key


def stage_manifest_bundle(*, crypto_script: Path, private_key_path: Path, bundle_path: Path, manifest_root: Path, manifest_id: str) -> Path:
    """Decrypt an externally supplied QA bundle only on the protected host."""
    destination = manifest_root / f"{manifest_id}.json"
    manifest_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest_root.chmod(0o700)
    if not bundle_path.is_file() or bundle_path.stat().st_size > 96_000:
        raise ValueError("manifest_bundle_invalid")
    temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.tmp")
    result = subprocess.run(
        [
            sys.executable, str(crypto_script), "decrypt", "--private-key-path", str(private_key_path),
            "--bundle-path", str(bundle_path), "--output", str(temporary),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        temporary.unlink(missing_ok=True)
        raise ValueError("manifest_bundle_invalid")
    try:
        # Validate before atomically publishing the new QA-owned manifest.
        json.loads(temporary.read_text(encoding="utf-8"))
        temporary.replace(destination)
        destination.chmod(0o600)
    except Exception as error:
        temporary.unlink(missing_ok=True)
        raise ValueError("manifest_bundle_invalid") from error
    return destination


def _proposal_id(envelope: Dict[str, Any]) -> Optional[str]:
    response = envelope.get("response") if isinstance(envelope.get("response"), dict) else {}
    candidate = response.get("proposal_id") or envelope.get("proposal_id")
    return candidate if isinstance(candidate, str) and candidate else None


def _logical_conversation_key(case: Dict[str, Any]) -> Optional[str]:
    """Treat manifest IDs as local aliases, never as production conversation IDs."""
    value = case.get("conversation_key", case.get("conversation_id"))
    return value if isinstance(value, str) and value else None


def validate_fixture_namespace(namespace: Optional[str]) -> str:
    value = str(namespace or "").strip()
    if not re.fullmatch(r"qa-[a-z0-9-]{8,80}", value):
        raise ValueError("fixture_namespace_invalid")
    return value


def materialize_fixture_namespace(case: Dict[str, Any], *, namespace: str) -> Dict[str, Any]:
    """Bind QA-owned natural object names without ever injecting IDs.

    QA manifests may use ``{{qa_run_namespace}}`` in messages or context. The
    runner substitutes it only in its ephemeral request copy, so a matrix run
    cannot match objects left by a prior QA workflow.  Object IDs remain solely
    a product-side lineage/resolution concern.
    """
    namespace = validate_fixture_namespace(namespace)

    def replace(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(QA_NAMESPACE_TOKEN, namespace)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    materialized = replace(dict(case))
    action_mode = materialized.get("fixture_action", "read_only")
    operation_id = materialized.get("expected_operation_id")
    if operation_id in NAMESPACED_FIXTURE_CREATE_OPERATIONS:
        # The fixture namespace must reach the domain object's unique natural
        # name, not merely runner metadata.  This is an ephemeral runner-side
        # binding: FINN receives an ordinary user request with a unique name
        # and has no QA namespace branch in its product logic.
        materialized["message"] = bind_fixture_natural_name(
            str(materialized.get("message") or ""), namespace=namespace
        )
    if action_mode != "read_only":
        client_context = materialized.get("client_context")
        client_context = dict(client_context) if isinstance(client_context, dict) else {}
        # The API-visible context lets the QA fixture resolver isolate names
        # without leaking an internal ID into natural-language requests.
        client_context["fixture_namespace"] = namespace
        if operation_id in LINEAGE_DEPENDENT_FIXTURE_OPERATIONS:
            client_context["fixture_lineage_namespace"] = namespace
        materialized["client_context"] = client_context
        # Keep fixture isolation out of the user's message.  Appending a
        # natural-language instruction made the product correctly parse the
        # suffix itself as a supplied action field (notably ``name``).  The
        # public client-context binding is the runner's execution metadata;
        # it is not an action input and cannot change the sealed prompt's
        # semantics.
    return materialized


def bind_fixture_natural_name(message: str, *, namespace: str) -> str:
    """Make a QA-created object's declared natural name unique.

    The protected manifest remains byte-for-byte frozen.  At execution time
    the runner changes only the value following an existing name introducer;
    it never appends an instruction, injects an ID, or asks FINN to interpret
    QA metadata.  Downstream turns continue through persisted action-result
    lineage, not through a namespace-aware product resolver.
    """
    namespace = validate_fixture_namespace(namespace)
    patterns = (
        # NL: "met de naam Atlas, ..." / "genaamd Atlas"
        r"(?P<prefix>\b(?:met\s+de\s+naam|onder\s+de\s+naam|genaamd|naam)\s+)(?P<name>[\w][\w .-]{1,76}?)(?=(?:[,.;!?]|\s+(?:symbool|symbol|timeframe|en|and|und)\b|\s+voor\s+(?:de|mijn|een|het)\s+(?:strategie|setup|bot)\b|$))",
        # EN: "call it Atlas Plan" / "named Atlas"
        r"(?P<prefix>\b(?:call\s+it|named|called|name)\s+)(?P<name>[\w][\w .-]{1,76}?)(?=(?:[,.;!?]|\s+(?:with|for|and)\b|$))",
        # DE: "namens Atlas Bot" / "genannt Atlas"
        r"(?P<prefix>\b(?:namens|genannt|name)\s+)(?P<name>[\w][\w .-]{1,76}?)(?=(?:[,.;!?]|\s+(?:mit|und|f.r)\b|$))",
    )
    for pattern in patterns:
        match = re.search(pattern, message, flags=re.IGNORECASE)
        if not match:
            continue
        name = match.group("name").strip()
        if namespace in name:
            return message
        # Setup/strategy/bot names allow 80 characters. Keep a deterministic
        # suffix while retaining as much of the declared natural name as fits.
        suffix = f" {namespace}"
        bound_name = f"{name[: max(1, 80 - len(suffix))].rstrip()}{suffix}"
        return f"{message[:match.start('name')]}{bound_name}{message[match.end('name'):] }"
    return message


def fixture_preflight(cases: Iterable[Dict[str, Any]], *, fixture_namespace: Optional[str]) -> Dict[str, Any]:
    """Validate a matrix's runtime binding without issuing product requests."""
    case_list = list(cases)
    write_cases = [case for case in case_list if case.get("fixture_action", "read_only") != "read_only"]
    lineage_cases = [
        case for case in case_list
        if case.get("expected_operation_id") in LINEAGE_DEPENDENT_FIXTURE_OPERATIONS
    ]
    return {
        "planned_cases": len(case_list),
        "write_contracts_recognized": len(write_cases),
        "lineage_dependencies_recognized": len(lineage_cases),
        "fixture_namespace_present": bool(fixture_namespace),
        "product_calls_executed": 0,
    }


def action_contract_acceptance_preflight(
    cases: Iterable[Dict[str, Any]], *, fixture_namespace: Optional[str]
) -> Dict[str, Any]:
    """Fail closed unless the sealed matrix covers the complete live registry."""
    from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

    case_list = list(cases)
    registry = FinnV2OperationRegistry()
    contracts = {contract.operation_id: contract for contract in registry.list()}
    expected_operations = [case.get("expected_operation_id") for case in case_list]
    if len(case_list) != ACTION_CONTRACT_ACCEPTANCE_CASE_COUNT:
        raise ValueError("acceptance_contract_count_invalid")
    if len(expected_operations) != len(set(expected_operations)):
        raise ValueError("acceptance_contract_duplicate")
    if set(expected_operations) != set(contracts):
        raise ValueError("acceptance_registry_coverage_invalid")

    write_operations = {
        case.get("expected_operation_id")
        for case in case_list
        if case.get("fixture_action") == "safe_execution"
    }
    if write_operations != ACTION_CONTRACT_ACCEPTANCE_WRITE_OPERATIONS:
        raise ValueError("acceptance_write_coverage_invalid")
    lineage_operations = {
        case.get("expected_operation_id")
        for case in case_list
        if case.get("lineage_dependency") is True
    }
    if lineage_operations != LINEAGE_DEPENDENT_FIXTURE_OPERATIONS:
        raise ValueError("acceptance_lineage_coverage_invalid")
    ordered_lineage = tuple(
        case.get("expected_operation_id")
        for case in case_list
        if case.get("lineage_dependency") is True
    )
    if ordered_lineage != NATURAL_LINEAGE_SEQUENCE:
        raise ValueError("acceptance_lineage_sequence_invalid")
    if len({case.get("message") for case in case_list}) != len(case_list):
        raise ValueError("acceptance_natural_prompts_not_unique")

    for case in case_list:
        missing_fields = ACCEPTANCE_EXPECTATION_FIELDS.difference(case)
        if missing_fields:
            raise ValueError("acceptance_evidence_fields_missing")
        contract = contracts[str(case["expected_operation_id"])]
        if case["expected_action_polarity"] != contract.action_polarity.value:
            raise ValueError("acceptance_polarity_expectation_invalid")
        if set(case["expected_required_inputs"]) != set(contract.required_inputs):
            raise ValueError("acceptance_required_inputs_expectation_invalid")
        if case.get("language") not in {"nl", "en", "de"}:
            raise ValueError("acceptance_language_invalid")
        if re.search(r"\b(?:setup_id|strategy_id|bot_id|proposal_id|action_result)\b", case["message"], re.IGNORECASE):
            raise ValueError("acceptance_prompt_internal_reference_forbidden")
        if contract.operation_id in ACTION_CONTRACT_ACCEPTANCE_WRITE_OPERATIONS:
            if case.get("fixture_action") != "safe_execution" or case.get("idempotency_replay") is not True:
                raise ValueError("acceptance_write_lifecycle_incomplete")

    base = fixture_preflight(case_list, fixture_namespace=fixture_namespace)
    base.update({
        "active_contracts_recognized": len(contracts),
        "contract_cases_recognized": len(expected_operations),
        "write_contracts_recognized": len(write_operations),
        "lineage_dependencies_recognized": len(lineage_operations),
        "acceptance_evidence_fields_supported": sorted(ACCEPTANCE_EXPECTATION_FIELDS),
        "acceptance_report_fields_supported": list(ACCEPTANCE_REPORT_EVIDENCE_FIELDS),
        "workflow_dispatch_available": True,
    })
    return base


def _input_names(value: Any) -> set[str]:
    if isinstance(value, dict):
        return {str(key) for key in value}
    if isinstance(value, list):
        return {str(item) for item in value}
    return set()


def contract_expectation_result(case: Mapping[str, Any], projection: Mapping[str, Any]) -> Dict[str, bool]:
    """Score sealed expectations against the persisted runtime projection."""
    trace = projection.get("runtime_trace") if isinstance(projection.get("runtime_trace"), dict) else {}
    actual_operation = trace.get("final_operation_id") or trace.get("initial_operation_id")
    expected_target_source = case.get("expected_target_source")
    if isinstance(expected_target_source, list):
        target_source_matches = trace.get("target_source") in expected_target_source
    else:
        target_source_matches = trace.get("target_source") == expected_target_source
    expected_target_type = case.get("expected_target_type")
    if isinstance(expected_target_type, list):
        target_type_matches = trace.get("target_type") in expected_target_type
    else:
        target_type_matches = trace.get("target_type") == expected_target_type
    expected_statuses = set(case.get("expected_terminal_statuses") or [])
    expected_canonical_target = case.get("expected_canonical_target")
    canonical_target_matches = (
        bool(trace.get("canonical_target"))
        if expected_canonical_target == "__present__"
        else trace.get("canonical_target") == expected_canonical_target
    )
    return {
        "operation": actual_operation == case.get("expected_operation_id"),
        "action_polarity": trace.get("action_polarity") == case.get("expected_action_polarity"),
        "required_inputs": _input_names(trace.get("required_inputs")) == set(case.get("expected_required_inputs") or []),
        "supplied_inputs": _input_names(trace.get("supplied_inputs")) == set(case.get("expected_supplied_inputs") or []),
        "missing_inputs": _input_names(trace.get("missing_inputs")) == set(case.get("expected_missing_inputs") or []),
        "canonical_target": canonical_target_matches,
        "target_type": target_type_matches,
        "target_source": target_source_matches,
        "runtime_contract_persisted": bool(trace.get("contract_id")) and trace.get("contract_revision") is not None,
        "dispatch_cardinality": trace.get("dispatch_count") == 1 and trace.get("attempt_count") in {0, 1},
        "terminal_status": not expected_statuses or projection.get("status") in expected_statuses,
    }


def classify_case_failure(case_result: Dict[str, Any]) -> Optional[str]:
    """Keep runner, transport, and observed FINN behavior separately scored."""
    category = case_result.get("error_category")
    if case_result.get("case_status") == "not_run":
        return "infrastructure"
    if isinstance(category, str) and category in INFRASTRUCTURE_ERROR_CATEGORIES:
        return "infrastructure"
    if isinstance(category, str) and category in {"runner_internal", "manifest_case_invalid"}:
        return "runner"
    action_error = (case_result.get("fixture_action") or {}).get("error_category")
    if action_error:
        if action_error in INFRASTRUCTURE_ERROR_CATEGORIES:
            return "infrastructure"
        wait_diagnostic = case_result.get("unexpected_manual_trade_wait_evidence") or {}
        source_before = case_result.get("manual_trade_case_source_before") or {}
        source_after = case_result.get("manual_trade_case_source_after") or {}
        if (action_error == "proposal_missing"
                and case_result.get("manual_trade_case_source_drift") is True
                and wait_diagnostic.get("typed_wait") is True
                and wait_diagnostic.get("reason_class") == "manual_trade_benchmark_unavailable"
                and (case_result.get("terminal") or {}).get("status") == "completed"
                and case_result.get("polling_sse_equal") is True
                and source_before.get("source_status") == "available"
                and source_after.get("source_status") in {
                    "missing_scores", "invalid_weights", "stale_sources", "unverified_scores"
                }):
            # A proposal may disappear because the verified benchmark changed
            # during the run. Keep proposal_missing in the report, but do not
            # call that timing-dependent observation a proven product defect.
            return "infrastructure"
        return "product"
    if case_result.get("create_http_status") != 200:
        return "product" if category == "server_http_response" else "infrastructure"
    terminal = case_result.get("terminal") or {}
    if terminal.get("status") not in TERMINAL_STATUSES or not case_result.get("polling_sse_equal"):
        return "product"
    if terminal.get("status") == "failed":
        return "product"
    if case_result.get("operation_matches") is False:
        return "product"
    unavailable_evidence = case_result.get("active_asset_unavailable_evidence")
    if isinstance(unavailable_evidence, dict) and unavailable_evidence.get("passed") is False:
        return "product"
    evidence = case_result.get("contract_evidence")
    if isinstance(evidence, dict) and not all(evidence.values()):
        return "product"
    answer_evidence = case_result.get("answer_evidence")
    if isinstance(answer_evidence, dict) and answer_evidence.get("passed") is False:
        return "product"
    manual_wait = case_result.get("manual_trade_wait_evidence")
    if isinstance(manual_wait, dict) and manual_wait.get("passed") is False:
        return "product"
    if (case_result.get("manual_trade_case_source_drift") is True
            or case_result.get("manual_trade_case_source_probe_failed") is True):
        return "infrastructure"
    return None


def _percentile(values: list[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * percentile + 0.5)))
    return round(ordered[index], 2)


def action_contract_acceptance_summary(
    *, cases: Iterable[Dict[str, Any]], manifest_cases_list: Iterable[Dict[str, Any]]
) -> Dict[str, Any]:
    """Publish contract-by-contract acceptance evidence without sealed prompts."""
    rows = list(cases)
    manifest_by_id = {str(case["case_id"]): case for case in manifest_cases_list}
    contract_results = []
    for row in rows:
        expected = manifest_by_id.get(str(row.get("case_id")), {})
        operation_id = expected.get("expected_operation_id")
        fixture_action = row.get("fixture_action") if isinstance(row.get("fixture_action"), dict) else {}
        passed = classify_case_failure(row) is None
        contract_results.append({
            "case_id": row.get("case_id"),
            "operation_id": operation_id,
            "run_id": row.get("run_id"),
            "language": expected.get("language"),
            "passed": passed,
            "failure_classification": classify_case_failure(row),
            "typed_error": row.get("error_category") or fixture_action.get("error_category"),
        })
    write_rows = [
        row for row in rows
        if manifest_by_id.get(str(row.get("case_id")), {}).get("expected_operation_id")
        in ACTION_CONTRACT_ACCEPTANCE_WRITE_OPERATIONS
    ]
    lineage_rows = [
        row for row in rows
        if manifest_by_id.get(str(row.get("case_id")), {}).get("lineage_dependency") is True
    ]
    accuracy_fields = {
        "operation": "operation",
        "target_type": "target_type",
        "target_source": "target_source",
        "canonical_target": "canonical_target",
        "action_polarity": "action_polarity",
        "required_inputs": "required_inputs",
        "supplied_inputs": "supplied_inputs",
        "missing_inputs": "missing_inputs",
    }
    accuracies = {}
    for label, evidence_key in accuracy_fields.items():
        numerator = sum(
            1 for row in rows
            if (row.get("contract_evidence") or {}).get(evidence_key) is True
        )
        accuracies[label] = {"passed": numerator, "total": len(rows)}
    latencies = [float(row["create_latency_ms"]) for row in rows if isinstance(row.get("create_latency_ms"), (int, float))]
    action_latencies = [
        float(value)
        for row in write_rows
        for key, value in (row.get("fixture_action") or {}).items()
        if key.endswith("_latency_ms") and isinstance(value, (int, float))
    ]
    write_results = []
    for row in write_rows:
        expected = manifest_by_id[str(row.get("case_id"))]
        action = row.get("fixture_action") if isinstance(row.get("fixture_action"), dict) else {}
        write_results.append({
            "operation_id": expected.get("expected_operation_id"),
            "run_id": row.get("run_id"),
            "proposal": bool(action.get("proposal", {}).get("proposal_id")),
            "confirmation_http_status": action.get("confirm_status"),
            "execution_http_status": action.get("execute_status"),
            "execution_status": action.get("execution_status"),
            "replay_http_status": action.get("idempotency_replay_status"),
            "replay_status": action.get("idempotency_replay_execution_status"),
            "no_write_before_confirmation": action.get("no_write_before_confirmation"),
            "no_write_during_proposal": action.get("no_write_during_proposal"),
            "no_write_after_publish": action.get("no_write_after_publish"),
            "database_before_run": action.get("database_before_run"),
            "database_before": action.get("database_before_confirmation"),
            "database_after": action.get("database_after_execution"),
            "database_after_replay": action.get("database_after_replay"),
            "no_duplicate_effect": action.get("no_duplicate_effect"),
            "passed": classify_case_failure(row) is None,
        })
    lineage_results = []
    for row in lineage_rows:
        expected = manifest_by_id[str(row.get("case_id"))]
        action = row.get("fixture_action") if isinstance(row.get("fixture_action"), dict) else {}
        trace = (row.get("terminal") or {}).get("runtime_trace") or {}
        lineage_results.append({
            "operation_id": expected.get("expected_operation_id"),
            "run_id": row.get("run_id"),
            "conversation_reference": trace.get("conversation_reference"),
            "conversation_reference_kind": trace.get("conversation_reference_kind"),
            "target_source": trace.get("target_source"),
            "persisted_entity_ids": (action.get("database_after_execution") or {}).get("entity_ids"),
            "passed": classify_case_failure(row) is None,
        })
    return {
        "contract_results": contract_results,
        "contracts": {"passed": sum(1 for item in contract_results if item["passed"]), "total": len(contract_results)},
        "writes": {
            "passed": sum(1 for row in write_rows if classify_case_failure(row) is None),
            "total": len(write_rows),
        },
        "write_results": write_results,
        "lineage": {
            "passed": sum(1 for row in lineage_rows if classify_case_failure(row) is None),
            "total": len(lineage_rows),
        },
        "lineage_results": lineage_results,
        "accuracy": accuracies,
        "latency_ms": {
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
            "max": round(max(latencies), 2) if latencies else None,
            "action_p50": _percentile(action_latencies, 0.50),
            "action_p95": _percentile(action_latencies, 0.95),
            "action_max": round(max(action_latencies), 2) if action_latencies else None,
        },
        "http_statuses": [row.get("create_http_status") for row in rows],
    }


def failure_summary(cases: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    summary = {"product": 0, "runner": 0, "infrastructure": 0}
    for item in cases:
        kind = classify_case_failure(item)
        if kind:
            summary[kind] += 1
    return summary


def run_protected_portfolio_probe(report: Dict[str, Any], probe, namespace: str) -> None:
    """Record an attempted protected run before its first possible fixture write."""
    report["safety"]["read_only_profile"] = False
    report["safety"]["execution_calls"] = 1
    report["qa_status"] = "INCOMPLETE"
    report["protected_profile_attempted"] = True
    report["portfolio_paper_fx"] = probe(namespace)
    report["outcome"] = "passed"
    report["qa_status"] = "COMPLETED"


def run_protected_closed_paper_probe(report: Dict[str, Any], probe, namespace: str,
                                     *, include_chat: bool = False) -> None:
    """Distinguish an attempted fixture from a preflight-only QA failure."""
    report["safety"]["read_only_profile"] = False
    report["safety"]["execution_calls"] = 0
    report["qa_status"] = "INCOMPLETE"
    report["protected_profile_attempted"] = True
    key = "closed_paper_trade_review_chat" if include_chat else "closed_paper_trade_review"
    if include_chat:
        report["safety"]["execution_call_basis"] = "begun_paper_steps"
        def count_execution_attempt() -> None:
            report["safety"]["execution_calls"] += 1

        report[key] = probe(namespace, include_chat=True,
                            on_execution_attempt=count_execution_attempt)
    else:
        # The original fixture does not report when execution begins. Two is
        # its expected number of Paper steps, not evidence that either ran.
        report["safety"]["execution_calls"] = None
        report["safety"]["execution_call_basis"] = "not_instrumented"
        report["closed_paper_probe_checkpoint"] = "fixture_running"
        try:
            report[key] = probe(namespace)
        except Exception as error:
            report["closed_paper_probe_diagnostic"] = {
                "checkpoint": "fixture_running",
                "exception_kind": safe_protected_probe_exception_kind(error),
            }
            raise
        report["closed_paper_probe_checkpoint"] = "fixture_completed"
    report["outcome"] = "passed"
    report["qa_status"] = "COMPLETED"


def safe_protected_probe_exception_kind(error: Exception) -> str:
    """Keep protected fixture errors actionable without exporting private data."""
    if isinstance(error, TypeError):
        return "type_error"
    if isinstance(error, AttributeError):
        return "attribute_error"
    if isinstance(error, KeyError):
        return "key_error"
    if isinstance(error, AssertionError):
        return "assertion_error"
    if type(error).__module__.startswith(("psycopg", "sqlalchemy")):
        return "database_error"
    return "other"


def case_progress(*, cases: Iterable[Dict[str, Any]], planned_count: int) -> Dict[str, int | bool]:
    """Report matrix completion independently from product correctness.

    A delivery timeout must never turn a partially written checkpoint into a
    complete matrix.  ``not_run`` is reserved for cases the runner never
    attempted; every attempted case remains evidence even when it failed.
    """
    rows = list(cases)
    explicit_not_run = sum(1 for item in rows if item.get("case_status") == "not_run")
    attempted = sum(1 for item in rows if item.get("case_status") != "not_run")
    completed = sum(1 for item in rows if item.get("case_status") == "completed")
    failed = sum(1 for item in rows if item.get("case_status") == "completed" and classify_case_failure(item))
    not_run = max(explicit_not_run, planned_count - attempted)
    return {
        "planned_count": planned_count,
        "attempted_count": attempted,
        "completed_count": completed,
        "failed_count": failed,
        "not_run_count": not_run,
        "incomplete": completed < planned_count or not_run > 0 or len(rows) < planned_count,
    }


def add_missing_not_run_cases(
    *,
    results: Iterable[Dict[str, Any]],
    cases: Iterable[Dict[str, Any]],
    error_category: str,
) -> list[Dict[str, Any]]:
    """Preserve every planned case when a runner process exits unexpectedly.

    A checkpoint contains completed evidence, but it cannot prove completion
    for manifest rows the process never reached.  Materialising those rows
    makes an interruption resumable without hiding the missing work.
    """
    materialized = [dict(item) for item in results]
    recorded_ids = {str(item.get("case_id")) for item in materialized if item.get("case_id")}
    for case in cases:
        case_id = str(case["case_id"])
        if case_id not in recorded_ids:
            materialized.append({
                "case_id": case_id,
                "case_status": "not_run",
                "error_category": error_category,
            })
    return materialized


def settle_timed_out_run(
    *,
    base_url: str,
    token: str,
    run_id: str,
) -> Dict[str, Any]:
    """Terminalise a timed-out case before the sequential matrix advances.

    The API cancellation route persists a typed terminal projection.  This
    prevents an abandoned worker lifecycle from accumulating behind later
    cases while retaining the original timeout as the case result.
    """
    cancel_status, _cancelled, _cancel_latency, cancel_error = request_json(
        url=f"{base_url}/api/assistant/v2/runs/{run_id}/cancel",
        method="POST",
        token=token,
        payload={},
        timeout_seconds=5.0,
    )
    status, projection, _status_latency, status_error = request_json(
        url=f"{base_url}/api/assistant/v2/runs/{run_id}",
        token=token,
        timeout_seconds=5.0,
    )
    terminal_status = projection.get("status") if status == 200 and not status_error else None
    return {
        "cancel_attempted": True,
        "cancel_http_status": cancel_status,
        "cancel_error": cancel_error,
        "server_status_after_cleanup": terminal_status,
        "server_active_after_cleanup": terminal_status not in TERMINAL_STATUSES,
    }


def write_report_atomic(report_path: Path, report: Mapping[str, Any]) -> None:
    """Publish a sanitized checkpoint or final report without a torn file."""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_suffix(report_path.suffix + ".tmp")
    temporary.write_text(json.dumps(redact(dict(report)), sort_keys=True, indent=2) + "\n", encoding="utf-8")
    temporary.replace(report_path)


def _run_fixture_action(
    *,
    base_url: str,
    token: str,
    case: Dict[str, Any],
    terminal: Dict[str, Any],
    remaining_seconds=None,
    database_before_run: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Exercise only an explicitly enabled non-financial QA fixture action."""
    action_mode = case.get("fixture_action", "read_only")
    result: Dict[str, Any] = {
        "mode": action_mode, "proposal": {}, "publish_status": None, "confirm_status": None,
        "execute_status": None, "idempotency_replay_status": None, "outcome": "not_applicable",
    }
    operation_id = str(case.get("expected_operation_id") or "")
    context = case.get("client_context") if isinstance(case.get("client_context"), dict) else {}
    fixture_namespace = str(context.get("fixture_namespace") or "")
    database_evidence_required = operation_id in DATABASE_EVIDENCE_WRITE_OPERATIONS

    def database_snapshot() -> Dict[str, Any]:
        if operation_id not in DATABASE_EVIDENCE_WRITE_OPERATIONS:
            return {"status": "not_applicable"}
        return owner_scoped_database_snapshot(
            operation_id=operation_id,
            fixture_namespace=fixture_namespace,
            expected_linked_strategy=case.get("expected_linked_strategy"),
        )
    def action_timeout() -> float:
        if remaining_seconds is None:
            return 15.0
        return max(0.1, min(15.0, float(remaining_seconds())))

    if remaining_seconds is not None and remaining_seconds() <= 0:
        result["outcome"] = "case_timeout"
        result["error_category"] = "case_timeout"
        return result
    if action_mode == "read_only":
        return result
    if database_evidence_required and database_before_run is not None:
        result["database_before_run"] = database_before_run
        result["database_before_confirmation"] = database_snapshot()
        result["no_write_during_proposal"] = same_owner_database_state(
            database_before_run, result["database_before_confirmation"],
        )
        if not result["no_write_during_proposal"]:
            result["error_category"] = (
                "database_evidence_unavailable"
                if (database_before_run.get("status") == "unavailable"
                    or result["database_before_confirmation"].get("status") == "unavailable")
                else "write_during_proposal"
            )
            result["outcome"] = "proposal_write_detected"
            return result
    proposal_id = _proposal_id(terminal)
    if not proposal_id:
        trace = terminal.get("runtime_trace") if isinstance(terminal.get("runtime_trace"), dict) else {}
        missing_inputs = trace.get("missing_inputs") if isinstance(trace.get("missing_inputs"), list) else []
        if missing_inputs:
            result["outcome"] = "missing_inputs"
            result["missing_inputs"] = list(missing_inputs)
            expected_missing = case.get("expected_missing_inputs")
            if expected_missing is not None and set(expected_missing) == set(missing_inputs):
                return result
            result["error_category"] = "missing_inputs_unexpected"
            return result
        result["outcome"] = "proposal_missing"
        result["error_category"] = "proposal_missing"
        return result
    proposal_status, proposal, proposal_latency, proposal_error = request_json(
        url=f"{base_url}/api/assistant/v2/proposals/{proposal_id}", token=token,
        timeout_seconds=action_timeout(),
    )
    if proposal_status != 200 or proposal_error:
        result["error_category"] = proposal_error or "proposal_read_failed"
        return result
    result["proposal_read_latency_ms"] = round(proposal_latency, 2)
    result["proposal"] = {
        key: proposal.get(key)
        for key in ("proposal_id", "status", "operation_type", "proposal_version", "contract_revision",
                    "requires_step_up_auth", "payload_hash", "confirmation_required")
        if key in proposal
    }
    proposal_plan: Dict[str, Any] = {}
    if operation_id == "create_manual_trade_plan":
        proposal_plan = proposal.get("requested_state") if isinstance(proposal.get("requested_state"), dict) else {}
        evidence = manual_trade_plan_evidence(proposal_plan, case.get("expected_manual_trade") or {})
        result["manual_trade_proposal_evidence"] = evidence
        if (proposal.get("operation_type") != operation_id or not evidence["passed"]):
            result["error_category"] = "manual_trade_proposal_invalid"
            result["outcome"] = "proposal_evidence_failed"
            return result
    if database_evidence_required:
        if "database_before_confirmation" not in result:
            result["database_before_confirmation"] = database_snapshot()
    trace = terminal.get("runtime_trace") if isinstance(terminal.get("runtime_trace"), dict) else {}
    if "contract_revision" in trace:
        result["proposal"]["contract_revision"] = trace["contract_revision"]
    result["outcome"] = "proposal_created"
    status, published, publish_latency, error = request_json(
        url=f"{base_url}/api/assistant/v2/proposals/{proposal_id}/publish",
        method="POST", token=token, payload={}, timeout_seconds=action_timeout(),
    )
    result["publish_status"] = status
    result["publish_latency_ms"] = round(publish_latency, 2)
    if database_evidence_required and database_before_run is not None:
        result["database_after_publish"] = database_snapshot()
        result["no_write_after_publish"] = same_owner_database_state(
            database_before_run, result["database_after_publish"],
        )
        if not result["no_write_after_publish"]:
            result["error_category"] = "write_during_publish_or_database_evidence_unavailable"
            result["outcome"] = "publish_write_detected"
            return result
    if status != 200 or error:
        result["error_category"] = error or "proposal_publish_failed"
        return result
    if action_mode == "proposal":
        return result
    confirmation_token = published.get("confirmation_token") if isinstance(published.get("confirmation_token"), str) else None
    payload_hash = published.get("payload_hash") if isinstance(published.get("payload_hash"), str) else None
    if not confirmation_token or not payload_hash:
        result["error_category"] = "confirmation_material_missing"
        return result
    confirm_payload = {
        "idempotency_key": f"qa-confirm-{uuid.uuid4().hex}",
        "confirmation_token": confirmation_token,
        "expected_payload_hash": payload_hash,
    }
    status, _confirmed, confirm_latency, error = request_json(
        url=f"{base_url}/api/assistant/v2/proposals/{proposal_id}/confirm",
        method="POST", token=token, payload=confirm_payload, timeout_seconds=action_timeout(),
    )
    result["confirm_status"] = status
    result["confirm_latency_ms"] = round(confirm_latency, 2)
    confirmation_token = None
    if status != 200 or error:
        result["error_category"] = error or "proposal_confirm_failed"
        return result
    before: Dict[str, Any] = {}
    if database_evidence_required:
        result["database_after_confirmation"] = database_snapshot()
        before = result.get("database_after_publish", result["database_before_confirmation"])
        after_confirmation = result["database_after_confirmation"]
        result["no_write_before_confirmation"] = same_owner_database_state(before, after_confirmation)
        if not result["no_write_before_confirmation"]:
            result["error_category"] = "write_before_confirmation_or_database_evidence_unavailable"
            return result
    if action_mode == "confirmation":
        result["outcome"] = "confirmed"
        return result
    idempotency_key = f"qa-execute-{uuid.uuid4().hex}"
    execute_payload = {"idempotency_key": idempotency_key, "expected_payload_hash": payload_hash}
    status, _executed, execute_latency, error = request_json(
        url=f"{base_url}/api/assistant/v2/proposals/{proposal_id}/execute",
        method="POST", token=token, payload=execute_payload, timeout_seconds=action_timeout(),
    )
    result["execute_status"] = status
    result["execute_latency_ms"] = round(execute_latency, 2)
    execution_status = _executed.get("status") if isinstance(_executed.get("status"), str) else None
    result["execution_status"] = execution_status
    result["execution"] = {
        key: _executed.get(key)
        for key in ("execution_id", "proposal_id", "operation_type", "status", "postcondition_hash", "error_codes")
        if key in _executed
    }
    if status != 200 or error or execution_status not in {"succeeded", "already_executed"}:
        result["error_category"] = error or "proposal_execute_failed"
        return result
    if database_evidence_required:
        result["database_after_execution"] = database_snapshot()
        linked_evidence = result["database_after_execution"].get("linked_strategy_evidence") or {}
        if case.get("expected_linked_strategy") and linked_evidence.get("passed") is not True:
            result["error_category"] = "linked_strategy_postcondition_failed"
    if operation_id == "create_manual_trade_plan":
        saved = manual_trade_saved_evidence(
            source_run_id=str(terminal.get("run_id") or ""), proposal_plan=proposal_plan,
            expected=case.get("expected_manual_trade") or {},
        )
        result["manual_trade_saved_evidence"] = saved
        if saved.get("status") == "unavailable":
            result["error_category"] = "database_evidence_unavailable"
        elif not (saved["unique_for_run"] and saved["same_as_proposal"]
                  and saved["exact_market_matches_catalog"] and saved["plan"]["passed"]):
            result["error_category"] = "manual_trade_saved_plan_invalid"
    if case.get("idempotency_replay") is True:
        replay_status, _replayed, replay_latency, replay_error = request_json(
            url=f"{base_url}/api/assistant/v2/proposals/{proposal_id}/execute",
            method="POST", token=token, payload=execute_payload, timeout_seconds=action_timeout(),
        )
        result["idempotency_replay_status"] = replay_status
        result["idempotency_replay_latency_ms"] = round(replay_latency, 2)
        replay_execution_status = _replayed.get("status") if isinstance(_replayed.get("status"), str) else None
        result["idempotency_replay_execution_status"] = replay_execution_status
        if replay_status != 200 or replay_error or replay_execution_status not in {"succeeded", "already_executed"}:
            result["error_category"] = replay_error or "idempotency_replay_failed"
        if database_evidence_required:
            result["database_after_replay"] = database_snapshot()
        if operation_id == "create_manual_trade_plan":
            replay_saved = manual_trade_saved_evidence(
                source_run_id=str(terminal.get("run_id") or ""), proposal_plan=proposal_plan,
                expected=case.get("expected_manual_trade") or {},
            )
            result["manual_trade_replay_unchanged"] = (
                replay_saved.get("status") != "unavailable"
                and replay_saved == result.get("manual_trade_saved_evidence")
            )
            if not result["manual_trade_replay_unchanged"]:
                result["error_category"] = result.get("error_category") or "manual_trade_replay_changed_plan"
        if replay_execution_status != "already_executed":
            result["error_category"] = result.get("error_category") or "idempotency_replay_not_already_executed"
        if database_evidence_required:
            result["no_duplicate_effect"] = (
                result["database_after_execution"].get("state_sha256")
                == result["database_after_replay"].get("state_sha256")
                and result["database_after_execution"].get("row_count")
                == result["database_after_replay"].get("row_count")
            )
            if not result["no_duplicate_effect"]:
                result["error_category"] = result.get("error_category") or "idempotency_replay_changed_database"
    if database_evidence_required:
        result["database_effect_observed"] = (
            before.get("state_sha256") != result["database_after_execution"].get("state_sha256")
            or before.get("row_count") != result["database_after_execution"].get("row_count")
        )
        result["safety_database_unchanged"] = {
            "broker_orders": before.get("broker_order_count") == result["database_after_execution"].get("broker_order_count"),
            "live_bots": before.get("live_bot_count") == result["database_after_execution"].get("live_bot_count"),
        }
        if not all(result["safety_database_unchanged"].values()):
            result["error_category"] = result.get("error_category") or "unsafe_database_effect"
        if not result["database_effect_observed"]:
            result["error_category"] = result.get("error_category") or "database_effect_missing"
    if not result.get("error_category"):
        result["outcome"] = "executed"
    return result


def run_cases(
    *,
    base_url: str,
    token: str,
    cases: Iterable[Dict[str, Any]],
    matrix_deadline_seconds: float = 2100.0,
    case_timeout_seconds: float = 60.0,
    fixture_namespace: Optional[str] = None,
    checkpoint=None,
    existing_results: Optional[Iterable[Dict[str, Any]]] = None,
    source_probe=None,
) -> list[Dict[str, Any]]:
    case_list = list(cases)
    case_ids = [str(case["case_id"]) for case in case_list]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("manifest_case_ids_not_unique")
    # ``not_run`` rows are evidence for an interrupted attempt, not completed
    # work.  Drop only those rows when resuming so their manifest cases run
    # exactly once and no stale placeholder survives a completed retry.
    results = [
        dict(item)
        for item in (existing_results or [])
        if item.get("case_status") != "not_run"
    ]
    completed_ids = {
        str(item.get("case_id"))
        for item in results
        if item.get("case_id") and item.get("case_status") != "not_run"
    }
    unknown_ids = completed_ids.difference(case_ids)
    if unknown_ids:
        raise ValueError("checkpoint_case_not_in_manifest")
    def stop_after_write_failure(start_index: int) -> list[Dict[str, Any]]:
        """Never advance a protected write matrix after an uncertain write.

        In particular, a proposal-time database change must not be followed
        by another confirmation-capable case in the same fixture.  Preserve
        every remaining case as explicit not-run evidence, including on resume.
        """
        stopped = add_missing_not_run_cases(
            results=results,
            cases=case_list[start_index:],
            error_category="prior_write_case_failed",
        )
        if checkpoint:
            checkpoint(stopped, planned_count=len(case_list))
        return stopped

    def stop_after_source_failure(start_index: int) -> list[Dict[str, Any]]:
        # Later turns may rely on this missing conversation step. Never score
        # them against a context the product was not asked to create.
        stopped = add_missing_not_run_cases(
            results=results, cases=case_list[start_index:],
            error_category="prior_source_case_unavailable",
        )
        if checkpoint:
            checkpoint(stopped, planned_count=len(case_list))
        return stopped

    if any(
        (item.get("fixture_action") or {}).get("mode", "read_only") != "read_only"
        and classify_case_failure(item)
        for item in results
    ):
        return stop_after_write_failure(0)
    conversations: Dict[str, str] = {
        str(item["conversation_key"]): str(item["conversation_id"])
        for item in results
        if item.get("conversation_key") and item.get("conversation_id")
        and item.get("case_status") != "not_run"
    }
    matrix_deadline = time.monotonic() + matrix_deadline_seconds
    for index, case in enumerate(case_list):
        if str(case["case_id"]) in completed_ids:
            continue
        if time.monotonic() >= matrix_deadline:
            # Preserve every remaining manifest case as explicit evidence. A
            # single synthetic deadline row previously hid the final cases.
            results.extend(
                {
                    "case_id": pending_case["case_id"],
                    "case_status": "not_run",
                    "error_category": "matrix_deadline",
                }
                for pending_case in case_list[index:]
                if str(pending_case["case_id"]) not in completed_ids
            )
            if checkpoint:
                checkpoint(results, planned_count=len(case_list))
            break
        if fixture_namespace:
            case = materialize_fixture_namespace(case, namespace=fixture_namespace)
        database_before_run = None
        operation_id = str(case.get("expected_operation_id") or "")
        manual_read_only = (
            operation_id == "create_manual_trade_plan"
            and case.get("fixture_action", "read_only") == "read_only"
            and isinstance(case.get("expected_manual_trade"), dict)
        )
        expected_manual = case.get("expected_manual_trade")
        probe_case_source = (
            source_probe is not None and isinstance(expected_manual, dict)
            # The temporary matrix has a separate guided choice for review
            # setups. Its selected setup does not exist before that turn;
            # only single-setup reduced-risk and wait cases can be gated here.
            and expected_manual.get("recommendation") in {"reduced_risk", "wait"}
            and expected_manual.get("risk_budget_requested") is not True
        )
        source_before = source_probe(expected_manual) if probe_case_source else None
        if source_before is not None and source_before.get("status") != "available":
            result = {
                "case_id": case["case_id"], "case_status": "not_run",
                "error_category": "manual_trade_case_source_unavailable",
                "manual_trade_case_source_before": source_before,
                "fixture_action": {"mode": case.get("fixture_action", "read_only"),
                                   "outcome": "not_run"},
            }
            result["failure_classification"] = classify_case_failure(result)
            results.append(result)
            if checkpoint:
                checkpoint(results, planned_count=len(case_list))
            return stop_after_source_failure(index + 1)
        needs_database_evidence = (
            (case.get("fixture_action", "read_only") != "read_only"
             and operation_id in DATABASE_EVIDENCE_WRITE_OPERATIONS)
            or manual_read_only
        )
        if needs_database_evidence and fixture_namespace:
            database_before_run = owner_scoped_database_snapshot(
                operation_id=operation_id, fixture_namespace=fixture_namespace,
            )
            if database_before_run.get("status") == "unavailable":
                result = {
                    "case_id": case["case_id"], "case_status": "completed",
                    "error_category": "database_evidence_unavailable",
                    "fixture_action": {
                        "mode": case.get("fixture_action"),
                        "outcome": "not_run",
                        "database_before_run": database_before_run,
                    },
                }
                result["failure_classification"] = classify_case_failure(result)
                results.append(result)
                if checkpoint:
                    checkpoint(results, planned_count=len(case_list))
                return stop_after_write_failure(index + 1)
        case_deadline = time.monotonic() + case_timeout_seconds
        def remaining() -> float:
            return case_deadline - time.monotonic()
        def check_aborted_write_attempt(result: Dict[str, Any]) -> None:
            if database_before_run is None:
                return
            after_attempt = owner_scoped_database_snapshot(
                operation_id=operation_id, fixture_namespace=fixture_namespace,
            )
            action = result.setdefault("fixture_action", {})
            action["database_before_run"] = database_before_run
            action["database_after_attempt"] = after_attempt
            action["no_write_after_attempt"] = same_owner_database_state(
                database_before_run, after_attempt,
            )
            if not action["no_write_after_attempt"]:
                action["outcome"] = "run_write_detected"
                action["error_category"] = (
                    "database_evidence_unavailable"
                    if after_attempt.get("status") == "unavailable"
                    else "write_during_run"
                )
        conversation_key = _logical_conversation_key(case)
        request_payload = {
            "message": case["message"],
            "workspace_hints": case.get("workspace_hints") or {},
            "client_context": case.get("client_context") or {},
            "idempotency_key": f"qa-{uuid.uuid4().hex}",
            "transport": "chat",
        }
        if conversation_key in conversations:
            request_payload["conversation_id"] = conversations[conversation_key]
        # Persist the attempt before its first product request. A process
        # interruption must not cause --resume to repeat a possible write.
        in_progress: Dict[str, Any] = {
            "case_id": case["case_id"], "case_status": "in_progress",
            "error_category": "interrupted_attempt",
            "fixture_action": {"mode": case.get("fixture_action", "read_only")},
        }
        if database_before_run is not None:
            in_progress["fixture_action"]["database_before_run"] = database_before_run
        result_index = len(results)
        results.append(in_progress)
        if checkpoint:
            checkpoint(results, planned_count=len(case_list))
        status, created, latency, error_category = request_json(url=f"{base_url}/api/assistant/v2/runs", method="POST", token=token, payload=request_payload, timeout_seconds=max(0.1, min(20.0, remaining())))
        run_id = created.get("run_id") if isinstance(created.get("run_id"), str) else None
        conversation_id = created.get("conversation_id") if isinstance(created.get("conversation_id"), str) else None
        if conversation_key and conversation_id:
            conversations[conversation_key] = conversation_id
        result: Dict[str, Any] = {
            "case_id": case["case_id"], "conversation_key": conversation_key,
            "create_http_status": status, "run_id": run_id, "conversation_id": conversation_id,
            "create_latency_ms": round(latency, 2), "error_category": error_category,
            "case_status": "completed",
            "fixture_action": {"mode": case.get("fixture_action", "read_only")},
        }
        if source_before is not None:
            result["manual_trade_case_source_before"] = source_before
        if database_before_run is not None:
            result["fixture_action"]["database_before_run"] = database_before_run
        if status != 200 or not run_id:
            check_aborted_write_attempt(result)
            result["failure_classification"] = classify_case_failure(result)
            results[result_index] = result
            if checkpoint:
                checkpoint(results, planned_count=len(case_list))
            if case.get("fixture_action", "read_only") != "read_only" or (
                manual_read_only and result["fixture_action"].get("no_write_after_attempt") is False
            ):
                return stop_after_write_failure(index + 1)
            continue
        # Both public Build matrices and the protected QA runner use the same
        # bounded SSE-first observation engine.  The QA layer only supplies
        # redaction, fixture authorization, and scoring around this result.
        def read_sse(timeout_seconds: float) -> Tuple[Dict[str, Any], Optional[str]]:
            return request_sse_terminal(
                url=f"{base_url}/api/assistant/v2/runs/{run_id}/stream",
                token=token,
                timeout_seconds=timeout_seconds,
            )

        def fetch_projection(timeout_seconds: float) -> Tuple[Dict[str, Any], Optional[str]]:
            snapshot_status, snapshot, _snapshot_latency, snapshot_error = request_json(
                url=f"{base_url}/api/assistant/v2/runs/{run_id}",
                token=token,
                timeout_seconds=timeout_seconds,
            )
            return (snapshot if snapshot_status == 200 else {}), snapshot_error or (
                "server_http_response" if snapshot_status != 200 else None
            )

        observation = observe_terminal(
            remaining_seconds=remaining,
            read_sse_terminal=read_sse,
            fetch_persisted_projection=fetch_projection,
            initial_projection=created,
        )
        terminal = observation.terminal
        sse_envelope = observation.sse_terminal
        sse_error = observation.sse_error
        poll_error = observation.fallback_poll_error
        terminal_snapshot_error = observation.snapshot_error
        projection = safe_projection(terminal)
        sse_projection = safe_projection(sse_envelope) if sse_envelope else {}
        actual = projection["runtime_trace"].get("final_operation_id") or projection["runtime_trace"].get("initial_operation_id")
        result["terminal"] = projection
        result["sse_terminal"] = sse_projection
        if case.get("expected_answer_terms"):
            result["answer_evidence"] = answer_term_evidence(
                terminal, case["expected_answer_terms"]
            )
        if terminal.get("status") in {"failed", "downgraded", "rejected", "blocked"}:
            result["runtime_diagnostic"] = runtime_diagnostic(run_id)
        if actual == "create_bot" and "strategy_id" in (projection["runtime_trace"].get("missing_inputs") or []):
            result["bot_lineage_diagnostic"] = bot_lineage_diagnostic(run_id, str(created.get("conversation_id") or ""))
        result["polling_sse_equal"] = bool(sse_projection) and projection == sse_projection
        result["poll_error"] = poll_error
        result["sse_error"] = sse_error
        result["terminal_snapshot_error"] = terminal_snapshot_error
        if terminal.get("status") not in TERMINAL_STATUSES or sse_error == "case_timeout":
            result["error_category"] = "case_timeout" if remaining() <= 0 or sse_error == "case_timeout" else (sse_error or poll_error or "terminal_timeout")
            # A final bounded status read records whether server work remains
            # active before a following case may begin.  It never retries or
            # duplicates the run.
            _, settled, _settle_latency, settle_error = request_json(
                url=f"{base_url}/api/assistant/v2/runs/{run_id}",
                token=token,
                timeout_seconds=5.0,
            )
            result["server_status_after_timeout"] = settled.get("status") if not settle_error else None
            result["server_active_after_timeout"] = result["server_status_after_timeout"] not in TERMINAL_STATUSES
            if result["server_active_after_timeout"]:
                result["timeout_cleanup"] = settle_timed_out_run(
                    base_url=base_url,
                    token=token,
                    run_id=run_id,
                )
        manual_wait_expected = case.get("expected_manual_trade_wait") is True
        result["operation_matches"] = case.get("expected_operation_id") is None or actual == case["expected_operation_id"]
        if case.get("expected_active_asset_unavailable") is True:
            diagnostic = active_asset_case_diagnostic(run_id)
            tool = diagnostic.get("read_active_asset") or {}
            context_absent = all(
                not any((diagnostic.get(field) or {}).values())
                for field in ("workspace_hints_present", "client_context_present")
            )
            result["active_asset_unavailable_evidence"] = {
                "context_absent": context_absent,
                "typed_unavailable": tool.get("call_present") is True
                and tool.get("status") == "failed"
                and tool.get("error_code") == "asset_not_resolved",
                "no_proposal": not _proposal_id(terminal),
                "canonical_target_absent": not projection["runtime_trace"].get("canonical_target"),
                "completed": terminal.get("status") == "completed",
                "read_mode": (projection.get("response") or {}).get("mode") == "READ",
                "passed": context_absent and tool.get("call_present") is True
                and tool.get("status") == "failed"
                and tool.get("error_code") == "asset_not_resolved"
                and not _proposal_id(terminal)
                and not projection["runtime_trace"].get("canonical_target")
                and terminal.get("status") == "completed"
                and (projection.get("response") or {}).get("mode") == "READ",
            }
        if (
            case.get("case_id") == "feed_runtime_active_asset_read"
            and case.get("expected_operation_id") == "read_active_asset"
            and case.get("fixture_action", "read_only") == "read_only"
            and not result["operation_matches"]
        ):
            result["active_asset_case_diagnostic"] = active_asset_case_diagnostic(run_id)
        if manual_wait_expected:
            wait_evidence = manual_trade_wait_evidence(run_id)
            no_proposal = not _proposal_id(terminal)
            completed = terminal.get("status") == "completed"
            expected_operation = actual in {None, "create_manual_trade_plan"}
            read_mode = (
                (projection.get("response") or {}).get("mode") == "READ"
                and projection.get("mode") in {None, "READ"}
            )
            result["manual_trade_wait_evidence"] = {
                **wait_evidence, "no_proposal": no_proposal, "completed": completed,
                "expected_operation": expected_operation, "read_mode": read_mode,
                "passed": bool(wait_evidence.get("passed") and no_proposal and completed
                               and expected_operation and read_mode),
            }
            # A typed server wait deliberately has no selected proposal
            # operation. It is still bound to the owner-scoped draft above.
            result["operation_matches"] = result["manual_trade_wait_evidence"]["passed"]
        elif (case.get("expected_operation_id") == "create_manual_trade_plan"
              and actual is None and (projection.get("response") or {}).get("mode") == "READ"):
            # A proposal request answered as READ may be a typed wait. Keep
            # only its bounded server reason, without the answer or fixture.
            result["unexpected_manual_trade_wait_evidence"] = manual_trade_wait_evidence(run_id)
        if ACCEPTANCE_EXPECTATION_FIELDS.issubset(case):
            result["contract_evidence"] = contract_expectation_result(case, projection)
        # A timed-out lifecycle never progresses into a proposal/confirmation
        # action.  The runner records the terminal cleanup and leaves any
        # explicit safe fixture action untouched for a later resumed matrix.
        result["fixture_action"] = (
            _run_fixture_action(
                base_url=base_url,
                token=token,
                case=case,
                terminal=terminal,
                remaining_seconds=remaining,
                database_before_run=database_before_run,
            )
            if terminal.get("status") in TERMINAL_STATUSES and not result.get("error_category")
            else {"mode": case.get("fixture_action", "read_only"), "outcome": "not_run", "error_category": None}
        )
        if manual_read_only and database_before_run is not None:
            database_after_read = owner_scoped_database_snapshot(
                operation_id=operation_id, fixture_namespace=fixture_namespace,
            )
            result["manual_trade_read_only_evidence"] = {
                "database_before": database_before_run,
                "database_after": database_after_read,
                "unchanged": same_owner_database_state(database_before_run, database_after_read),
            }
            if not result["manual_trade_read_only_evidence"]["unchanged"]:
                result["fixture_action"]["error_category"] = "manual_trade_read_only_write_detected"
        if (case.get("expected_manual_trade") or {}).get("risk_budget_requested") is True:
            trace = projection.get("runtime_trace") or {}
            missing = trace.get("missing_inputs") or []
            requested = "risk_budget_quote" in missing
            no_proposal = not _proposal_id(terminal)
            result["manual_trade_clarification_evidence"] = {
                "risk_budget_requested": requested,
                "no_proposal": no_proposal,
                "passed": requested and no_proposal,
            }
            if not requested or not no_proposal:
                result["fixture_action"]["error_category"] = "manual_trade_clarification_invalid"
        if result["fixture_action"]["outcome"] in {"not_run", "case_timeout"}:
            check_aborted_write_attempt(result)
        if probe_case_source:
            source_after = source_probe(expected_manual)
            result["manual_trade_case_source_after"] = source_after
            result["manual_trade_case_source_drift"] = source_after.get("status") == "source_unavailable"
            result["manual_trade_case_source_probe_failed"] = source_after.get("status") not in {
                "available", "source_unavailable"
            }
        result["failure_classification"] = classify_case_failure(result)
        results[result_index] = result
        if checkpoint:
            checkpoint(results, planned_count=len(case_list))
        unsafe_manual_read = (
            manual_read_only
            and (result.get("manual_trade_read_only_evidence") or {}).get("unchanged") is False
        )
        if (case.get("fixture_action", "read_only") != "read_only" or unsafe_manual_read) and classify_case_failure(result):
            return stop_after_write_failure(index + 1)
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Protected FINN production QA runner")
    parser.add_argument("--release-sha", required=True)
    parser.add_argument("--profile", required=True, choices=sorted(ALLOWED_PROFILES))
    parser.add_argument("--manifest-id", default="none")
    parser.add_argument("--run-label", required=True)
    parser.add_argument("--base-url", default="https://tradamind.com")
    parser.add_argument("--checkout", required=True)
    parser.add_argument("--release-marker", required=True)
    parser.add_argument("--manifest-root", default="/home/ubuntu/.secrets/finn-qa-manifests")
    parser.add_argument("--manifest-bundle-path")
    parser.add_argument("--manifest-private-key-path", default="/home/ubuntu/.secrets/finn-qa-manifest.key")
    parser.add_argument("--manifest-crypto-script")
    parser.add_argument("--report-path", required=True)
    parser.add_argument("--workflow-run-id", default="local")
    parser.add_argument("--fixture-namespace", default=os.environ.get("FINN_QA_FIXTURE_NAMESPACE"))
    parser.add_argument("--runner-revision")
    parser.add_argument("--watchlist-browser-helper-path")
    parser.add_argument("--watchlist-browser-helper-sha256")
    parser.add_argument("--watchlist-browser-probe-path")
    parser.add_argument("--watchlist-browser-probe-sha256")
    parser.add_argument("--matrix-deadline-seconds", type=float, default=2100.0)
    parser.add_argument("--case-timeout-seconds", type=float, default=60.0)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume this exact matrix from its atomic checkpoint without rerunning cases.",
    )
    parser.add_argument("--dry-preflight", action="store_true")
    return parser.parse_args()


def load_watchlist_browser_probe(args: argparse.Namespace):
    """Import the pinned QA-only modules from this workflow attempt's directory."""
    attempt_dir = Path(args.report_path).resolve().parent
    modules = (
        ("backend.scripts.qa_protected_browser", args.watchlist_browser_helper_path,
         args.watchlist_browser_helper_sha256),
        ("backend.scripts.probe_protected_watchlist_ui", args.watchlist_browser_probe_path,
         args.watchlist_browser_probe_sha256),
    )
    checked = []
    for name, raw_path, expected_hash in modules:
        if not raw_path or not expected_hash or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError("watchlist_browser_module_invalid")
        path = Path(raw_path).resolve()
        if path.parent != attempt_dir or not path.is_file() or sha256_file(path) != expected_hash:
            raise ValueError("watchlist_browser_module_invalid")
        checked.append((name, path))
    loaded = []
    for name, path in checked:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ValueError("watchlist_browser_module_invalid")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        loaded.append(module)
    return loaded[-1]


def audit_watchlist_context(run_label: str) -> dict[str, bool]:
    """Emit only owner-bound booleans for one already published QA read run."""
    match = re.fullmatch(r"audit-([0-9a-f]{64})-([a-z0-9]+)-([a-z0-9]+)", run_label)
    raw_owner = os.environ.get("FINN_QA_USER_ID", "")
    if not match or not raw_owner.isdigit():
        raise ValueError("watchlist_context_audit_input_invalid")
    run_selector = match.group(1)
    pair = f"{match.group(2)}/{match.group(3)}".upper()

    async def read():
        from sqlalchemy import text
        from backend.infrastructure.database import async_session_factory

        async with async_session_factory() as session:
            candidate_rows = (await session.execute(text("""
                SELECT id FROM finn_v2_runs
                WHERE user_id = :owner_id AND created_at > NOW() - INTERVAL '7 days'
                ORDER BY created_at DESC LIMIT 5000
            """), {"owner_id": int(raw_owner)})).all()
            matched = [item[0] for item in candidate_rows
                       if hashlib.sha256(str(item[0]).encode()).hexdigest() == run_selector]
            if len(matched) != 1:
                raise ValueError("watchlist_context_audit_run_not_owned")
            row = (await session.execute(text("""
                SELECT u.ai_preferences, c.state_json
                FROM finn_v2_runs AS r
                JOIN finn_v2_runtime_contracts AS c ON c.run_id = r.id
                JOIN users AS u ON u.id = r.user_id
                WHERE r.id = :run_id AND r.user_id = :owner_id AND c.user_id = :owner_id
            """), {"run_id": matched[0], "owner_id": int(raw_owner)})).one_or_none()
        if row is None:
            raise ValueError("watchlist_context_audit_run_not_owned")
        prefs = row[0] if isinstance(row[0], dict) else {}
        state = row[1] if isinstance(row[1], dict) else {}
        exchange = state.get("responses_exchange") or {}
        calls = exchange.get("tool_trace") or []
        watchlist_calls = [item for item in calls if isinstance(item, dict) and item.get("name") == "read_watchlist"]
        base, quote = pair.split("/", 1)
        answer = str(exchange.get("answer") or "").upper()
        return {
            "selected_asset_present": bool(prefs.get("selected_asset")),
            "active_asset_present": bool(prefs.get("active_asset")),
            "read_active_asset_invoked": any(isinstance(item, dict) and item.get("name") == "read_active_asset" for item in calls),
            "read_watchlist_invoked": bool(watchlist_calls),
            "typed_pair_present_in_tool_result": any(pair in json.dumps(item.get("result"), ensure_ascii=False).upper() for item in watchlist_calls),
            "answer_has_base": base in answer,
            "answer_has_quote": quote in answer,
            "answer_has_exact_pair": pair in answer,
        }

    return asyncio.run(read())


_MANUAL_TRADE_CANDLE_FIELDS = ("open", "high", "low", "price")
_MANUAL_TRADE_CANDLE_CATEGORIES = (
    "nonfinite", "raw_numeric_limit_exceeded", "nonpositive",
    "meaningful_fractional_precision_gt_12",
    "meaningful_fractional_precision_gt_48",
    "integer_digits_gt_12", "type_unexpected",
)


def _manual_trade_candle_category(value: Any) -> str | None:
    """Classify a DB NUMERIC value without publishing its price or type."""
    if not isinstance(value, Decimal):
        return "type_unexpected"
    if not value.is_finite():
        return "nonfinite"
    parts = value.as_tuple()
    if len(parts.digits) > 96 or not -96 <= parts.exponent <= 11:
        return "raw_numeric_limit_exceeded"
    if value <= 0:
        return "nonpositive"
    if value.adjusted() >= 12:
        return "integer_digits_gt_12"
    digits = list(parts.digits)
    exponent = parts.exponent
    while exponent < 0 and len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if exponent < -48:
        return "meaningful_fractional_precision_gt_48"
    if exponent < -12:
        return "meaningful_fractional_precision_gt_12"
    return None


def _manual_trade_candle_diagnostics(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Return bounded counts for the exact 15 selected market candles only."""
    selected = candles[:15]
    return {
        "total_count": len(selected),
        "fields": {
            field: {
                category: sum(_manual_trade_candle_category(row.get(field)) == category
                              for row in selected)
                for category in _MANUAL_TRADE_CANDLE_CATEGORIES
            }
            for field in _MANUAL_TRADE_CANDLE_FIELDS
        },
    }


async def _manual_trade_source_audit() -> Dict[str, Any]:
    """Inspect the QA owner's real sources without creating fixture evidence."""
    from sqlalchemy import text as sql_text

    from backend.infrastructure.database import async_session_factory
    from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
    from backend.services.finn_manual_trade_suggestion_service import (
        _owner_trade_context, _source_candles, derive_suggested_plan,
    )
    from backend.services.setup_market_match_service import SetupMarketMatchService
    from backend.services.trader_profile_service import normalize_trader_profile_preferences
    from backend.utils.scoring_utils import normalize_indicator_name, score_source_is_fresh

    bound = os.getenv("FINN_QA_USER_ID", "")
    if not bound.isdecimal() or int(bound) <= 0:
        raise RuntimeError("fixture_binding_invalid")
    owner = int(bound)
    pairs = (("BTC", "EUR"), ("ETH", "USDT"), ("AAPL", "USD"))
    safe_source_status = {
        "available", "missing_scores", "invalid_weights", "stale_sources", "unverified_scores",
    }
    safe_plan_errors = {
        "manual_trade_asset_not_in_catalog", "manual_trade_quote_not_in_catalog",
        "manual_trade_exact_market_unavailable", "manual_trade_direction_required",
        "manual_trade_candles_insufficient", "manual_trade_candles_duplicate_day",
        "manual_trade_candles_gap", "manual_trade_candles_stale",
        "manual_trade_candle_geometry_invalid", "manual_trade_volatility_unusable",
        "manual_trade_risk_budget_too_small", "manual_trade_asset_or_quote_unavailable",
        "manual_trade_risk_budget_exceeded",
        "candle_open_invalid", "candle_high_invalid", "candle_low_invalid",
        "candle_close_invalid",
        "twelve_data_not_configured", "twelve_data_transport_unavailable",
        "twelve_data_unavailable:provider_error",
        "twelve_data_unavailable:invalid_response",
        "twelve_data_unavailable:400", "twelve_data_unavailable:401",
        "twelve_data_unavailable:403", "twelve_data_unavailable:429",
        "twelve_data_unavailable:http_400", "twelve_data_unavailable:http_401",
        "twelve_data_unavailable:http_403", "twelve_data_unavailable:http_429",
        "twelve_data_unavailable:http_500", "twelve_data_unavailable:http_503",
    }
    safe_context_reasons = {
        "manual_trade_profile_unavailable", "manual_trade_profile_missing",
        "manual_trade_setup_missing", "manual_trade_setup_ambiguous",
        "manual_trade_timeframe_source_unavailable", "manual_trade_profile_timeframe_conflict",
        "manual_trade_benchmark_unavailable", "manual_trade_setup_outside_conditions",
        "manual_trade_setup_not_confirmed",
    }
    async with async_session_factory() as session:
        owner_row = (await session.execute(sql_text(
            "SELECT role,is_active,ai_preferences FROM users WHERE id=:owner"
        ), {"owner": owner})).mappings().one_or_none()
        if (owner_row is None or owner_row["role"] != "user" or owner_row["is_active"] is not True
                or not isinstance(owner_row["ai_preferences"], dict)
                or owner_row["ai_preferences"].get("qa_fixture") != "finn_production_qa_v1"):
            raise RuntimeError("fixture_binding_owner_mismatch")
        safety = (await session.execute(sql_text("""
            SELECT
              (SELECT count(*) FROM exchange_keys WHERE user_id=:owner) AS keys,
              (SELECT count(*) FROM bot_orders WHERE user_id=:owner) AS orders,
              (SELECT count(*) FROM bot_configs WHERE user_id=:owner AND COALESCE(is_live,false)) AS live_bots,
              (SELECT count(*) FROM finn_manual_trade_plans WHERE user_id=:owner) AS plans
        """), {"owner": owner})).mappings().one()
        if int(safety["keys"]) or int(safety["live_bots"]):
            raise RuntimeError("fixture_owner_unsafe")
        profile = normalize_trader_profile_preferences(owner_row["ai_preferences"])
        results = []
        for asset, quote in pairs:
            candle_source = "available"
            plan_derivation = "not_attempted"
            market_id = None
            candles = []
            if (DEFAULT_ASSET_CATALOG.get(asset) or {}).get("asset_class") == "stock":
                # The stock provider performs an external fetch. Release the
                # read transaction before that network request.
                await session.rollback()
            try:
                market_id, candles = await _source_candles(
                    session, asset=asset, quote_currency=quote,
                )
            except Exception as error:
                code = str(error)
                candle_source = (code if isinstance(error, ValueError)
                                 and code in safe_plan_errors
                                 else "source_unavailable")
            if candle_source == "available":
                try:
                    derive_suggested_plan(
                        asset=asset, quote_currency=quote, direction="long",
                        max_loss_quote="20", candles=candles, market_id=market_id,
                    )
                    plan_derivation = "available"
                except Exception as error:
                    code = str(error)
                    plan_derivation = (code if isinstance(error, ValueError)
                                       and code in safe_plan_errors
                                       else "plan_unavailable")
            setup_count = (await session.execute(sql_text("""
                SELECT count(*) FROM setups s
                LEFT JOIN trading_markets tm ON tm.id=s.market_id
                WHERE s.user_id=:owner AND upper(s.symbol)=:asset
                  AND ((CAST(:market_id AS BIGINT) IS NULL AND s.market_id IS NULL)
                       OR s.market_id=:market_id)
                  AND (upper(tm.quote_currency)=:quote
                       OR (CAST(:market_id AS BIGINT) IS NULL AND s.market_id IS NULL))
                  AND lower(s.setup_type)='trade'
                  AND lower(s.timeframe) IN ('1d','1day')
            """), {"owner": owner, "asset": asset, "quote": quote,
                   "market_id": market_id})).scalar_one()
            non_target_market_evidence = None
            if (market_id is not None
                    and (DEFAULT_ASSET_CATALOG.get(asset) or {}).get("asset_class") == "crypto"):
                other = (await session.execute(sql_text("""
                    SELECT
                      EXISTS(SELECT 1 FROM user_indicator_configs
                             WHERE user_id=:owner AND symbol=:asset
                               AND market_id IS DISTINCT FROM :market_id) AS configs_present,
                      EXISTS(SELECT 1 FROM daily_scores
                             WHERE user_id=:owner AND symbol=:asset
                               AND market_id IS DISTINCT FROM :market_id) AS scores_present
                """), {"owner": owner, "asset": asset,
                       "market_id": market_id})).mappings().one()
                non_target_market_evidence = {
                    "configs_present": bool(other["configs_present"]),
                    "scores_present": bool(other["scores_present"]),
                }
            score_inputs = {}
            for category, table, name_column in (
                ("macro", "macro_data", "name"),
                ("technical", "technical_indicators", "indicator"),
                ("market", "market_data_indicators", "name"),
            ):
                config_scope = ("AND (c.market_id=:market_id OR "
                                "(c.market_id IS NULL AND NOT EXISTS ("
                                "SELECT 1 FROM user_market_benchmark_weights w "
                                "WHERE w.user_id=c.user_id AND w.market_id=:market_id "
                                "AND w.indicators_isolated=TRUE)))"
                                if market_id is not None else "AND c.market_id IS NULL")
                configs = (await session.execute(sql_text(f"""
                    SELECT indicator FROM (
                      SELECT DISTINCT ON (lower(c.indicator)) c.indicator, c.enabled
                      FROM user_indicator_configs c
                      WHERE c.user_id=:owner AND c.symbol=:asset
                        AND c.category=:category {config_scope}
                      ORDER BY lower(c.indicator), c.market_id DESC NULLS LAST
                    ) effective WHERE enabled=TRUE
                """), {"owner": owner, "asset": asset, "category": category,
                       "market_id": market_id})).scalars().all()
                names = {normalize_indicator_name(str(name)) for name in configs}
                observation_scope = ("AND symbol=:asset" if category == "macro"
                                     else "AND symbol=:asset AND market_id=:market_id"
                                     if market_id is not None
                                     else "AND symbol=:asset AND market_id IS NULL")
                readings = (await session.execute(sql_text(f"""
                    SELECT DISTINCT ON ({name_column}) {name_column}, value, source_observed_at
                    FROM {table}
                    WHERE user_id=:owner {observation_scope}
                    ORDER BY {name_column}, source_observed_at DESC NULLS LAST,
                             timestamp DESC NULLS LAST
                """), {"owner": owner, "asset": asset,
                       "market_id": market_id})).all()
                available = {normalize_indicator_name(str(name)) for name, value, _ in readings
                             if value is not None} & names
                fresh = {normalize_indicator_name(str(name)) for name, value, observed_at in readings
                         if value is not None and score_source_is_fresh(
                             category, str(name), observed_at, symbol=asset,
                         )} & names
                score_inputs[category] = {
                    "configured_count": min(len(names), 200),
                    "available_reading_count": min(len(available), 200),
                    "fresh_reading_count": min(len(fresh), 200),
                    "fresh_configured_readings_present": bool(names) and names == fresh,
                }
            try:
                if (market_id is None
                        and (DEFAULT_ASSET_CATALOG.get(asset) or {}).get("asset_class") == "crypto"):
                    raise ValueError("manual_trade_exact_market_unavailable")
                assessment = await SetupMarketMatchService(session).for_asset(
                    owner, asset, setups=[], market_id=market_id,
                )
                score_status = assessment.get("source_status")
                score_status = score_status if score_status in safe_source_status else "unavailable"
                benchmark_available = assessment.get("benchmark_score") is not None
            except Exception:
                score_status = "unavailable"
                benchmark_available = False
            try:
                owner_context = await _owner_trade_context(
                    session, user_id=owner, asset=asset,
                    quote_currency=quote, market_id=market_id,
                ) if candle_source == "available" else None
                recommendation = (owner_context or {}).get("recommendation")
                recommendation = recommendation if recommendation in {
                    "review", "reduced_risk", "wait",
                } else "unavailable"
                reason = (owner_context or {}).get("reason")
                reason = reason if reason in safe_context_reasons else None
            except Exception:
                recommendation = "unavailable"
                reason = None
            results.append({
                "asset": asset, "quote_currency": quote,
                "candle_count_sufficient": len(candles) >= 15,
                "candle_source_status": candle_source,
                "plan_derivation_status": plan_derivation,
                "crypto_candle_diagnostics": (
                    _manual_trade_candle_diagnostics(candles)
                    if market_id is not None and candle_source == "available" else None
                ),
                "profile_present": any(profile.values()),
                "daily_trade_setup_candidate_count": min(int(setup_count), 2),
                "non_target_market_evidence": non_target_market_evidence,
                "score_source_status": score_status,
                "score_inputs": score_inputs,
                "benchmark_available": benchmark_available,
                "owner_recommendation": recommendation,
                "owner_wait_reason": reason,
            })
        return {
            "pairs": results,
            "owner_scope_verified": True,
            "exchange_keys": int(safety["keys"]),
            "broker_orders": int(safety["orders"]),
            "live_bots": int(safety["live_bots"]),
            "saved_plans": int(safety["plans"]),
            "writes_performed": 0,
        }


def manual_trade_source_audit() -> Dict[str, Any]:
    return _shared_database_loop().run_until_complete(_manual_trade_source_audit())


async def _manual_trade_fixture_preflight() -> Dict[str, Any]:
    """Read-only mutation safety check for the bound QA owner's trade sources.

    The incoming foreign keys are discovered from PostgreSQL, so a newly added
    setup dependency cannot silently become eligible for temporary changes.
    No identifiers, source values, or private database errors reach the report.
    """
    from sqlalchemy import text as sql_text

    from backend.infrastructure.database import async_session_factory
    from backend.services.finn_manual_trade_suggestion_service import _source_candles

    source = await _manual_trade_source_audit()
    bound = os.getenv("FINN_QA_USER_ID", "")
    if not bound.isdecimal() or int(bound) <= 0:
        raise RuntimeError("fixture_binding_invalid")
    owner = int(bound)
    async with async_session_factory() as session:
        refs = (await session.execute(sql_text("""
            SELECT ns.nspname AS schema_name, child.relname AS table_name,
                   attr.attname AS column_name,
                   parent_attr.attname AS referenced_column,
                   array_length(fk.conkey,1) AS child_column_count,
                   array_length(fk.confkey,1) AS parent_column_count
            FROM pg_constraint fk
            JOIN pg_class parent ON parent.oid=fk.confrelid
            JOIN pg_class child ON child.oid=fk.conrelid
            JOIN pg_namespace ns ON ns.oid=child.relnamespace
            JOIN pg_attribute attr ON attr.attrelid=child.oid
                                  AND attr.attnum=fk.conkey[1]
            JOIN pg_attribute parent_attr ON parent_attr.attrelid=parent.oid
                                         AND parent_attr.attnum=fk.confkey[1]
            WHERE fk.contype='f' AND parent.oid='setups'::regclass
        """), {})).mappings().all()
        if (not refs or any(ref["child_column_count"] != 1
                            or ref["parent_column_count"] != 1
                            or ref["referenced_column"] != "id" for ref in refs)):
            raise RuntimeError("manual_trade_fixture_preflight_schema_unverified")
        # Some owner-scoped product tables keep setup_id without a declared FK.
        # Include every public integer column with that name, so telemetry and
        # future tables cannot be missed by FK-only introspection.
        loose_refs = (await session.execute(sql_text("""
            SELECT ns.nspname AS schema_name, child.relname AS table_name,
                   attr.attname AS column_name, typ.typname AS column_type
            FROM pg_attribute attr
            JOIN pg_class child ON child.oid=attr.attrelid
            JOIN pg_namespace ns ON ns.oid=child.relnamespace
            JOIN pg_type typ ON typ.oid=attr.atttypid
            WHERE attr.attname='setup_id' AND attr.attnum>0
              AND attr.attisdropped=FALSE AND ns.nspname='public'
              AND child.relkind IN ('r','p')
        """), {})).mappings().all()
        if any(ref["column_type"] not in {"int2", "int4", "int8"}
               for ref in loose_refs):
            raise RuntimeError("manual_trade_fixture_preflight_schema_unverified")
        references = {
            (ref["schema_name"], ref["table_name"], ref["column_name"])
            for ref in refs + loose_refs
        }
        pairs = []
        for item in source["pairs"]:
            asset = item["asset"]
            quote = item["quote_currency"]
            if asset == "AAPL":
                await session.rollback()
            try:
                market_id, _ = await _source_candles(
                    session, asset=asset, quote_currency=quote,
                )
            except (RuntimeError, ValueError) as error:
                error.manual_trade_failed_phase = "source_candles"
                error.manual_trade_asset = asset
                error.manual_trade_source_reason = str(error)
                raise
            candidates = (await session.execute(sql_text("""
                SELECT s.id, s.timeframe, s.min_benchmark_score, s.max_benchmark_score
                FROM setups s
                LEFT JOIN trading_markets tm ON tm.id=s.market_id
                WHERE s.user_id=:owner AND upper(s.symbol)=:asset
                  AND ((CAST(:market_id AS BIGINT) IS NULL AND s.market_id IS NULL)
                       OR s.market_id=:market_id)
                  AND (upper(tm.quote_currency)=:quote
                       OR (CAST(:market_id AS BIGINT) IS NULL AND s.market_id IS NULL))
                  AND lower(s.setup_type)='trade'
            """), {"owner": owner, "asset": asset, "quote": quote,
                   "market_id": market_id})).mappings().all()
            if len(candidates) > 200:
                raise RuntimeError("manual_trade_fixture_preflight_setup_count_unbounded")
            candidate_ids = [int(candidate["id"]) for candidate in candidates]
            linked_ids: set[int] = set()
            for schema_name, table_name, column_name in references:
                if not candidates:
                    break
                def ident(value: str) -> str:
                    return '"' + value.replace('"', '""') + '"'
                table = f'{ident(schema_name)}.{ident(table_name)}'
                column = ident(column_name)
                query = sql_text(
                    f"SELECT DISTINCT {column} FROM {table} WHERE {column} = ANY(CAST(:ids AS integer[]))"
                )
                linked_ids.update(int(value) for value in (
                    await session.execute(query, {"ids": candidate_ids})
                ).scalars().all())
            linked_candidates = [candidate for candidate in candidates
                                 if int(candidate["id"]) in linked_ids]
            linked_daily_configured = sum(
                str(candidate.get("timeframe") or "").lower() in {"1d", "1day"}
                and (candidate.get("min_benchmark_score") is not None
                     or candidate.get("max_benchmark_score") is not None)
                for candidate in linked_candidates
            )
            pairs.append({
                "asset": asset, "quote_currency": quote,
                "trade_setup_count": min(len(candidates), 200),
                "trade_setup_linked": bool(linked_ids),
                "linked_trade_setup_count": min(len(linked_candidates), 200),
                "unlinked_trade_setup_count": min(len(candidates) - len(linked_candidates), 200),
                "linked_daily_benchmark_band_present_count": min(linked_daily_configured, 200),
                "source_ready": item["plan_derivation_status"] == "available",
            })
        pending = (await session.execute(sql_text("""
            SELECT count(*) FROM finn_v2_proposals
            WHERE user_id=:owner AND status IN ('draft','pending_confirmation','confirmed')
              AND expires_at>CURRENT_TIMESTAMP
        """), {"owner": owner})).scalar_one()
        await session.rollback()
    owner_safe = (source["exchange_keys"] == 0 and source["broker_orders"] == 0
                  and source["live_bots"] == 0 and source["saved_plans"] == 0
                  and int(pending) == 0)
    return {
        "pairs": pairs,
        "source_audit": source,
        "owner_scope_verified": source["owner_scope_verified"],
        "owner_safe": owner_safe,
        "pending_proposals": min(int(pending), 2),
        "preliminary_prepare_conditions_met": owner_safe and all(
            pair["source_ready"] and not pair["trade_setup_linked"] for pair in pairs
        ),
        "write_authorized": False,
        "writes_performed": 0,
    }


def manual_trade_fixture_preflight() -> Dict[str, Any]:
    return _shared_database_loop().run_until_complete(_manual_trade_fixture_preflight())


def main() -> int:
    args = parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.release_sha):
        raise SystemExit("release_sha must be a full lowercase SHA")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", args.run_label):
        raise SystemExit("run_label is invalid")
    runner_revision = getattr(args, "runner_revision", None)
    if runner_revision is not None and not re.fullmatch(r"[0-9a-f]{40}", runner_revision):
        raise SystemExit("runner_revision must be a full lowercase SHA")
    report_path = Path(args.report_path)
    fixture_namespace = getattr(args, "fixture_namespace", None)
    report: Dict[str, Any] = {"schema_version": 1, "workflow": "finn-production-qa", "workflow_run_id": args.workflow_run_id, "runner_revision": runner_revision, "target_sha": args.release_sha, "profile": args.profile, "run_label": args.run_label, "manifest_id": args.manifest_id, "manifest_sha256": None, "base_manifest_hash": None, "manifest_public_key": None, "fixture_namespace_present": bool(fixture_namespace), "release_identity": {}, "auth_preflight": {}, "cases": [], "planned_count": 0, "attempted_count": 0, "completed_count": 0, "failed_count": 0, "not_run_count": 0, "incomplete": False, "failure_summary": {"product": 0, "runner": 0, "infrastructure": 0}, "safety": {"read_only_profile": True, "confirmation_calls": 0, "execution_calls": 0, "live_trading_calls": 0, "live_bot_activation_calls": 0}, "outcome": "failed", "qa_status": "NOT_STARTED", "error_category": None}
    if args.profile == "watchlist_context_audit":
        report["run_label"] = "watchlist-context-audit"
    token: Optional[str] = None
    known_cases: list[Dict[str, Any]] = []
    try:
        checkout = Path(args.checkout).resolve()
        if getattr(args, "dry_preflight", False):
            if args.manifest_id == "none":
                raise ValueError("manifest_required")
            manifest_root = Path(args.manifest_root)
            manifest = manifest_path(manifest_root=manifest_root, manifest_id=args.manifest_id)
            report["manifest_sha256"] = sha256_file(manifest)
            report["base_manifest_hash"] = report["manifest_sha256"]
            report["planned_count"] = len(manifest_cases(manifest))
            cases = list(load_manifest(
                manifest_root=manifest_root,
                manifest_id=args.manifest_id,
                fixture_namespace=fixture_namespace,
            ))
            preflight_result = (
                action_contract_acceptance_preflight(cases, fixture_namespace=fixture_namespace)
                if args.profile == ACTION_CONTRACT_ACCEPTANCE_PROFILE
                else fixture_preflight(cases, fixture_namespace=fixture_namespace)
            )
            report.update(preflight_result)
            report["planned_count"] = len(cases)
            report["outcome"] = "passed"
            report["qa_status"] = "PRECONDITION_PASSED"
            return 0
        if args.profile == "manifest_version":
            if (args.manifest_id != FEED_VERSIONED_MANIFEST_ID or args.manifest_bundle_path
                    or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
                    or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                raise ValueError("manifest_version_not_authorized")
            version = version_feed_runtime_manifest(
                manifest_root=Path(args.manifest_root),
                source_sha256=FEED_SOURCE_MANIFEST_SHA256,
            )
            report["manifest_version"] = version
            report["manifest_sha256"] = version["versioned_sha256"]
            report["base_manifest_hash"] = version["source_sha256"]
            report["outcome"] = "passed"
            report["qa_status"] = "MANIFEST_VERSIONED"
            return 0
        report["release_identity"] = release_identity(release_sha=args.release_sha, checkout=checkout, release_marker=Path(args.release_marker), base_url=args.base_url.rstrip("/"))
        if not report["release_identity"]["matches"]:
            report["error_category"] = "release_mismatch"
        elif args.profile == "manual_trade_temporary_diagnose":
            from backend.scripts.probe_protected_manual_trade_temporary_matrix import diagnose_quarantined

            if args.manifest_id != "none" or args.manifest_bundle_path:
                raise ValueError("temporary_qa_diagnose_not_authorized")
            report["protected_profile_attempted"] = True
            report["manual_trade_temporary_diagnose"] = diagnose_quarantined(args.run_label)
            report["outcome"] = "passed"
            report["qa_status"] = "COMPLETED"
        elif args.profile == "manual_trade_temporary_cleanup":
            from backend.scripts.probe_protected_manual_trade_temporary_matrix import cleanup_quarantined

            if args.manifest_id != "none" or args.manifest_bundle_path:
                raise ValueError("temporary_qa_cleanup_manifest_forbidden")
            report["protected_profile_attempted"] = True
            report["safety"]["read_only_profile"] = False
            report["qa_status"] = "INCOMPLETE"
            report["manual_trade_temporary_cleanup"] = cleanup_quarantined(args.run_label)
            report["outcome"] = "passed"
            report["qa_status"] = "COMPLETED"
        elif args.profile == "manual_trade_temporary_matrix":
            from backend.scripts.probe_protected_manual_trade_temporary_matrix import run as run_temporary_matrix

            report["protected_profile_attempted"] = True
            report["safety"]["read_only_profile"] = False
            report["qa_status"] = "INCOMPLETE"
            report["manual_trade_temporary_matrix"] = run_temporary_matrix(args, report)
            report["outcome"] = "passed"
            report["qa_status"] = "COMPLETED"
        elif args.profile == "manifest_key":
            crypto_script = Path(args.manifest_crypto_script or checkout / "ops" / "qa" / "finn_qa_manifest_bundle.py")
            report["manifest_public_key"] = manifest_public_key(
                crypto_script=crypto_script,
                private_key_path=Path(args.manifest_private_key_path),
            )
            report["outcome"] = "passed"
        else:
            token = issue_fixture_token(issuer=checkout / "backend" / "trading-tool-backend" / "backend" / "scripts" / "qa_issue_finn_token.py")
            report["auth_preflight"] = authenticated_preflight(base_url=args.base_url.rstrip("/"), token=token)
            if not report["auth_preflight"]["fixture_authenticated"]:
                report["error_category"] = report["auth_preflight"].get("error_category") or "auth"
            elif args.profile == "auth_preflight":
                report["outcome"] = "passed"
            elif args.profile == "watchlist_browser_ui":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("watchlist_browser_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("watchlist_browser_fixture_actions_forbidden")
                probe = load_watchlist_browser_probe(args)
                report["watchlist_browser_ui"] = probe.run(token)
                report["outcome"] = "passed" if report["watchlist_browser_ui"]["passed"] else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "watchlist_context_audit":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("watchlist_context_audit_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("watchlist_context_audit_writes_forbidden")
                report["watchlist_context_audit"] = audit_watchlist_context(args.run_label)
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "manual_trade_source_audit":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("manual_trade_source_audit_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("manual_trade_source_audit_writes_forbidden")
                report["manual_trade_source_audit"] = manual_trade_source_audit()
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "manual_trade_fixture_preflight":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("manual_trade_source_audit_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("manual_trade_source_audit_writes_forbidden")
                report["manual_trade_fixture_preflight"] = manual_trade_fixture_preflight()
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "manual_trade_fixture_prepare":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("manual_trade_fixture_prepare_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or os.getenv("FINN_QA_ALLOW_MANUAL_TRADE_PREPARE") != "1"):
                    raise ValueError("manual_trade_fixture_not_authorized")
                from backend.scripts.probe_protected_manual_trade_fixture_prepare import run as prepare_manual_trade

                report["safety"]["read_only_profile"] = False
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["manual_trade_fixture_prepare"] = _shared_database_loop().run_until_complete(
                    prepare_manual_trade(
                        journal_path=report_path.with_suffix(".journal.json"),
                        release_sha=args.release_sha,
                        fixture_namespace=fixture_namespace or "",
                    ))
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "trade_review_preflight":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trade_review_preflight_manifest_forbidden")
                report["trade_review_preflight"] = trade_review_preflight(
                    base_url=args.base_url.rstrip("/"), token=token,
                )
                report["outcome"] = (
                    "passed" if report["trade_review_preflight"]["precondition_passed"]
                    else "failed"
                )
                report["qa_status"] = (
                    "PRECONDITION_PASSED" if report["outcome"] == "passed"
                    else "PRECONDITION_FAILED"
                )
            elif args.profile == "score2_stale_paper":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("stale_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_STALE_SCORE_FIXTURE") != "1":
                    raise ValueError("stale_fixture_not_authorized")
                from backend.scripts.probe_protected_score2_stale_paper import run as run_stale_probe

                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 1
                report["score2_stale_paper"] = run_stale_probe(fixture_namespace or "")
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"score2_positive_paper", "score2_outside_paper"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("score2_match_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_SCORE2_MATCH_FIXTURE") != "1":
                    raise ValueError("score2_match_fixture_not_authorized")
                from backend.scripts.probe_protected_score2_match_paper import run as run_match_probe

                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 1
                report[args.profile] = run_match_probe(
                    fixture_namespace or "", outside=args.profile == "score2_outside_paper",
                )
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"score2_exact_eur_paper", "score2_exact_usdt_paper"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("exact_pair_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_EXACT_PAIR_FIXTURE") != "1":
                    raise ValueError("exact_pair_fixture_not_authorized")
                from backend.scripts.probe_protected_score2_exact_pair_paper import run as run_pair_probe

                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 1
                report[args.profile] = run_pair_probe(
                    fixture_namespace or "",
                    quote="EUR" if args.profile == "score2_exact_eur_paper" else "USDT",
                )
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "score2_weekly_smart_dca_paper":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("weekly_smart_dca_fixture_manifest_forbidden")
                from backend.scripts.probe_protected_weekly_smart_dca_paper import run as run_weekly_probe

                report["safety"]["read_only_profile"] = False
                report[args.profile] = run_weekly_probe(fixture_namespace or "")
                report["safety"]["execution_calls"] = 3
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "score2_finn_weekly_smart_dca_chain":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("finn_weekly_chain_fixture_manifest_forbidden")
                from backend.scripts.probe_protected_finn_weekly_smart_dca_chain import run as run_chain

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = False
                report["qa_status"] = "INCOMPLETE"
                report[args.profile] = run_chain(
                    fixture_namespace or "", base_url=args.base_url.rstrip("/"),
                    parent_token=token,
                    issuer=checkout / "backend" / "trading-tool-backend" / "backend"
                    / "scripts" / "qa_issue_finn_token.py",
                )
                report["safety"]["confirmation_calls"] = 1
                report["safety"]["execution_calls"] = 4
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "trader_pair_score_continuity":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trader_pair_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_TRADER_PAIR_FIXTURE") != "1":
                    raise ValueError("trader_pair_fixture_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 0
                report["safety"]["live_trading_calls"] = None
                from backend.scripts.probe_protected_btc_pair_score_continuity import run as run_pair_score_probe

                report[args.profile] = run_pair_score_probe(fixture_namespace or "")
                report["safety"]["live_trading_calls"] = report[args.profile].get("live_calls")
                report["outcome"] = (
                    "passed" if report[args.profile]["result"] == "PASS" else "failed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "trader_account_state_readback":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("account_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_TRADER_ACCOUNT_FIXTURE") != "1":
                    raise ValueError("account_fixture_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                from backend.scripts.probe_protected_account_answer import run as run_account_probe

                report[args.profile] = run_account_probe(fixture_namespace or "")
                report["safety"]["execution_calls"] = report[args.profile]["executions"]
                report["safety"]["live_trading_calls"] = report[args.profile].get("live_calls")
                report["outcome"] = (
                    "passed" if report[args.profile]["result"] == "PASS" else "failed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "aapl_stale_quote_read":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_AAPL_STALE_QUOTE_READ") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "0"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"):
                    raise ValueError("aapl_quote_read_not_authorized")
                from backend.scripts.probe_protected_aapl_stale_quote_read import run as read_quote

                report[args.profile] = read_quote()
                report["outcome"] = {"PASS": "passed", "INCONCLUSIVE": "incomplete"}[
                    report[args.profile]["result"]]
                report["qa_status"] = "COMPLETED" if report["outcome"] == "passed" else "INCOMPLETE"
                report["safety"]["read_only_profile"] = True
                report["safety"]["execution_calls"] = 0
                report["safety"]["live_trading_calls"] = 0
            elif args.profile in {"aapl_paper_bot_crud", "aapl_bot_proposal_diagnose"}:
                proposal_only = args.profile == "aapl_bot_proposal_diagnose"
                profile_flag = ("FINN_QA_ALLOW_AAPL_BOT_PROPOSAL_ONLY" if proposal_only
                                else "FINN_QA_ALLOW_AAPL_BOT_CRUD")
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv(profile_flag) != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != ("0" if proposal_only else "1")):
                    raise ValueError("aapl_bot_not_authorized")
                from backend.scripts.probe_protected_aapl_bot_crud import run as run_bot_crud

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_bot_crud(
                    fixture_namespace or "", proposal_only=proposal_only)
                report["safety"]["execution_calls"] = (
                    1 if report[args.profile].get("first_status") == "succeeded" else 0)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "aapl_closed_market_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_AAPL_CLOSED_JOURNEY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1"):
                    raise ValueError("aapl_journey_not_authorized")
                from backend.scripts.probe_protected_aapl_closed_market_journey import run as run_aapl_journey

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_aapl_journey(fixture_namespace or "")
                report["safety"]["confirmation_calls"] = report[args.profile]["confirmations"]
                report["safety"]["execution_calls"] = report[args.profile]["nonfinancial_executions"]
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "smart_dca_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_SMART_DCA_JOURNEY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1"):
                    raise ValueError("smart_dca_journey_not_authorized")
                from backend.scripts.probe_protected_smart_dca_journey import run as run_smart_dca

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_smart_dca(fixture_namespace or "")
                report["safety"]["confirmation_calls"] = report[args.profile]["confirmations"]
                report["safety"]["execution_calls"] = report[args.profile]["nonfinancial_executions"]
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "aapl_paper_quote_coach":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("aapl_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_AAPL_QUOTE_FIXTURE") != "1":
                    raise ValueError("aapl_fixture_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                from backend.scripts.probe_protected_aapl_quote_coach import run as run_aapl_probe

                report[args.profile] = run_aapl_probe(fixture_namespace or "")
                report["safety"]["execution_calls"] = report[args.profile]["executions"]
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = ({"PASS": "passed", "FAIL": "failed",
                                     "INCONCLUSIVE": "incomplete"}[report[args.profile]["result"]])
                report["qa_status"] = "INCOMPLETE" if report["outcome"] == "incomplete" else "COMPLETED"
            elif args.profile in {"aapl_paper_quote_fixture_audit", "aapl_paper_quote_fixture_cleanup"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("aapl_fixture_audit_manifest_forbidden")
                if args.profile == "aapl_paper_quote_fixture_cleanup" and (
                    os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                    or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                ):
                    raise ValueError("aapl_fixture_cleanup_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                from backend.scripts.probe_protected_aapl_fixture_audit import audit, cleanup

                if args.profile == "aapl_paper_quote_fixture_audit":
                    report[args.profile] = audit(args.run_label)
                    if report[args.profile]["fixture_state"] == "UNSAFE_OR_AMBIGUOUS":
                        report["outcome"] = "failed"
                        report["qa_status"] = "COMPLETED_WITH_FAILURES"
                else:
                    report["safety"]["read_only_profile"] = False
                    report[args.profile] = cleanup(args.run_label)
                    report["outcome"] = "passed" if report[args.profile]["cleanup_verified"] else "incomplete"
                    report["qa_status"] = "COMPLETED" if report["outcome"] == "passed" else "INCOMPLETE"
            elif args.profile in {"trader_paper_exit_reconciliation", "trader_paper_exit_review_chain", "trader_source_time_parity"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("paper_exit_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_PAPER_EXIT_FIXTURE") != "1":
                    raise ValueError("paper_exit_fixture_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                from backend.scripts.probe_protected_paper_exit_reconciliation import run as run_exit_probe

                report[args.profile] = run_exit_probe(
                    fixture_namespace or "",
                    source_parity=args.profile == "trader_source_time_parity",
                    review_chain=args.profile == "trader_paper_exit_review_chain",
                )
                report["safety"]["execution_calls"] = report[args.profile].get("engine_calls")
                report["safety"]["live_trading_calls"] = report[args.profile].get("live_calls")
                report["outcome"] = (
                    "passed" if report[args.profile]["result"] == "PASS" else
                    "incomplete" if report[args.profile]["result"] == "INCONCLUSIVE" else "failed"
                )
                report["qa_status"] = (
                    "INCOMPLETE" if report[args.profile]["result"] == "INCONCLUSIVE"
                    else "COMPLETED"
                )
            elif args.profile in {"trader_paper_exit_fixture_audit", "trader_paper_exit_review_fixture_audit", "trader_pair_fixture_audit", "setup_strategy_journey_fixture_audit"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trader_fixture_audit_manifest_forbidden")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                from backend.scripts.probe_protected_trader_fixture_audit import run as audit_fixture

                report[args.profile] = audit_fixture(
                    args.run_label,
                    expected_profile=("setup_strategy_journey"
                                      if args.profile == "setup_strategy_journey_fixture_audit"
                                      else "trader_pair_score_continuity"
                                      if args.profile == "trader_pair_fixture_audit"
                                      else "trader_paper_exit_review_chain"
                                      if args.profile == "trader_paper_exit_review_fixture_audit"
                                      else "trader_paper_exit_reconciliation"),
                )
                report["outcome"] = (
                    "failed" if report[args.profile]["fixture_state"] in {"UNSAFE_ACTIVE", "AMBIGUOUS"}
                    else "incomplete"
                )
                report["qa_status"] = "COMPLETED_WITH_FAILURES" if report["outcome"] == "failed" else "INCOMPLETE"
            elif args.profile == "trader_pair_fixture_cleanup":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trader_pair_cleanup_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1" or os.getenv(
                    "FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1":
                    raise ValueError("trader_pair_cleanup_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                from backend.scripts.probe_protected_trader_fixture_audit import cleanup_pair

                report[args.profile] = cleanup_pair(args.run_label)
                report["outcome"] = (
                    "passed" if report[args.profile]["cleanup_verified"] else "incomplete"
                )
                report["qa_status"] = (
                    "COMPLETED" if report[args.profile]["cleanup_verified"] else "INCOMPLETE"
                )
            elif args.profile == "setup_strategy_journey_fixture_cleanup":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("journey_cleanup_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1" or os.getenv(
                    "FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1":
                    raise ValueError("journey_cleanup_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                from backend.scripts.probe_protected_trader_fixture_audit import cleanup_journey

                report[args.profile] = cleanup_journey(args.run_label)
                report["outcome"] = (
                    "passed" if report[args.profile]["cleanup_verified"] else "incomplete"
                )
                report["qa_status"] = (
                    "COMPLETED" if report[args.profile]["cleanup_verified"] else "INCOMPLETE"
                )
            elif args.profile == "trader_paper_exit_review_fixture_cleanup":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trader_review_cleanup_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or os.getenv("FINN_QA_ALLOW_PAPER_EXIT_REVIEW_CLEANUP") != "1"):
                    raise ValueError("trader_review_cleanup_not_authorized")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                from backend.scripts.probe_protected_trader_fixture_audit import cleanup_review

                report[args.profile] = cleanup_review(args.run_label)
                report["outcome"] = "passed" if report[args.profile]["cleanup_verified"] else "incomplete"
                report["qa_status"] = "COMPLETED" if report[args.profile]["cleanup_verified"] else "INCOMPLETE"
            elif args.profile == "trader_strategy_schema_audit":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("trader_strategy_schema_manifest_forbidden")
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                import runpy

                probe_path = Path(__file__).resolve().with_name("strategy_schema_probe.py")
                report[args.profile] = runpy.run_path(str(probe_path))["run"]()
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"closed_paper_trade_review", "closed_paper_trade_review_chat"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("closed_paper_review_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_CLOSED_PAPER_REVIEW_FIXTURE") != "1":
                    raise ValueError("closed_paper_review_fixture_not_authorized")
                from backend.scripts.probe_protected_closed_paper_review import run as run_review_probe

                run_protected_closed_paper_probe(
                    report, run_review_probe, fixture_namespace or "",
                    include_chat=args.profile == "closed_paper_trade_review_chat",
                )
            elif args.profile == "auto_paper_trade_history":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("auto_paper_fixture_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_AUTO_PAPER_HISTORY_FIXTURE") != "1":
                    raise ValueError("auto_paper_fixture_not_authorized")
                from backend.scripts.probe_protected_auto_paper_history import run as run_auto_paper_probe

                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 1
                report["auto_paper_trade_history"] = run_auto_paper_probe(fixture_namespace or "")
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "portfolio_paper_fx":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("portfolio_paper_fx_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_PORTFOLIO_PAPER_FX_FIXTURE") != "1":
                    raise ValueError("portfolio_paper_fx_fixture_not_authorized")
                from backend.scripts.probe_protected_portfolio_paper_fx import run as run_portfolio_probe

                run_protected_portfolio_probe(report, run_portfolio_probe, fixture_namespace or "")
            elif args.profile == "coach_feed_triggers":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("coach_feed_manifest_forbidden")
                if (os.getenv("FINN_QA_ALLOW_COACH_FEED_FIXTURE") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1"):
                    raise ValueError("coach_feed_fixture_not_authorized")
                from backend.scripts.probe_protected_coach_feed import run as run_coach_feed_probe

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_coach_feed_probe(fixture_namespace or "")
                report["safety"]["execution_calls"] = report[args.profile]["paper_execution_attempts"]
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = (
                    "passed" if report[args.profile]["result"] == "PASS" else
                    "incomplete" if report[args.profile]["result"] == "INCONCLUSIVE" else "failed"
                )
                report["qa_status"] = "INCOMPLETE" if report["outcome"] == "incomplete" else "COMPLETED"
            elif args.profile == "coach_feed_journey":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("feed_journey_not_authorized")
                if (os.getenv("FINN_QA_ALLOW_COACH_FEED_JOURNEY_FIXTURE") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("feed_journey_not_authorized")
                from backend.scripts.probe_protected_coach_feed_journey import run as run_feed_journey

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 0
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_feed_journey(fixture_namespace or "")
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = (
                    "passed" if report[args.profile]["result"] == "PASS" else "failed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "plan_review_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_JOURNEY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("plan_feed_not_authorized")
                from backend.scripts.probe_protected_plan_review_journey import run as run_plan_feed

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 0
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_plan_feed(fixture_namespace or "", args.release_sha)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"plan_review_journey_fixture_audit",
                                       "plan_review_journey_fixture_cleanup"}:
                cleanup = args.profile == "plan_review_journey_fixture_cleanup"
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_RECOVERY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") != cleanup):
                    raise ValueError("plan_feed_not_authorized")
                from backend.scripts.probe_protected_plan_review_recovery import (
                    audit_fixture, cleanup_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = not cleanup
                report[args.profile] = (
                    cleanup_fixture(args.run_label, args.release_sha) if cleanup
                    else audit_fixture(args.run_label, args.release_sha)
                )
                report["outcome"] = (
                    "failed" if report[args.profile].get("result") == "FAIL" else "passed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "plan_review_journey_new_run_audit":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "0"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"):
                    raise ValueError("plan_feed_new_audit_not_authorized")
                from backend.scripts.probe_protected_plan_review_new_run_audit import (
                    audit_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = True
                report[args.profile] = audit_fixture(args.run_label, args.release_sha)
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "plan_review_journey_new_run_cleanup":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"):
                    raise ValueError("plan_feed_new_cleanup_not_authorized")
                from backend.scripts.probe_protected_plan_review_new_run_audit import (
                    cleanup_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = False
                report[args.profile] = cleanup_fixture(args.run_label, args.release_sha)
                report["outcome"] = (
                    "failed" if report[args.profile].get("result") == "FAIL" else "passed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "plan_review_journey_1510_audit":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_1510_AUDIT") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "0"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"):
                    raise ValueError("plan_feed_1510_audit_not_authorized")
                from backend.scripts.probe_protected_plan_review_1510_audit import (
                    audit_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = True
                report[args.profile] = audit_fixture(args.run_label, args.release_sha)
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "setup_strategy_journey":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("journey_not_authorized")
                if (os.getenv("FINN_QA_ALLOW_SETUP_STRATEGY_JOURNEY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1"):
                    raise ValueError("journey_not_authorized")
                from backend.scripts.probe_protected_setup_strategy_journey import run as run_journey

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["live_trading_calls"] = None
                report["journey_runner_stage"] = "probe_start"
                report[args.profile] = run_journey(fixture_namespace or "")
                report["journey_runner_stage"] = "probe_result"
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["journey_runner_stage"] = "safety_projection"
                report["safety"]["execution_calls"] = report[args.profile]["fixture_executions"]
                report["safety"]["confirmation_calls"] = report[args.profile]["fixture_confirmations"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "pair_context_journey":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("pair_journey_not_authorized")
                if (os.getenv("FINN_QA_ALLOW_PAIR_CONTEXT_JOURNEY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("pair_journey_not_authorized")
                from backend.scripts.probe_protected_pair_context_journey import run as run_pair_journey

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 0
                report["safety"]["confirmation_calls"] = 0
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_pair_journey(
                    fixture_namespace or "", args.release_sha)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"pair_context_journey_fixture_audit",
                                       "pair_context_journey_fixture_cleanup"}:
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("pair_journey_not_authorized")
                if (os.getenv("FINN_QA_ALLOW_PAIR_CONTEXT_RECOVERY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") !=
                           (args.profile == "pair_context_journey_fixture_cleanup")):
                    raise ValueError("pair_journey_not_authorized")
                from backend.scripts.probe_protected_pair_context_journey import (
                    audit_fixture, cleanup_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = (
                    args.profile == "pair_context_journey_fixture_audit")
                report[args.profile] = (
                    audit_fixture(args.run_label, args.release_sha)
                    if args.profile == "pair_context_journey_fixture_audit"
                    else cleanup_fixture(args.run_label, args.release_sha)
                )
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "confirmed_lesson_pair_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("lesson_pair_not_authorized")
                from backend.scripts.probe_protected_confirmed_lesson_pairs import run as run_lesson_pairs

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = 0
                report["safety"]["confirmation_calls"] = 0
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_lesson_pairs(fixture_namespace or "", args.release_sha)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"confirmed_lesson_pair_fixture_audit",
                                       "confirmed_lesson_pair_fixture_cleanup"}:
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") !=
                           (args.profile == "confirmed_lesson_pair_fixture_cleanup")):
                    raise ValueError("lesson_pair_not_authorized")
                from backend.scripts.probe_protected_confirmed_lesson_pairs import (
                    audit_fixture, cleanup_fixture,
                )

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = (
                    args.profile == "confirmed_lesson_pair_fixture_audit")
                report[args.profile] = (
                    audit_fixture(args.run_label, args.release_sha)
                    if args.profile == "confirmed_lesson_pair_fixture_audit"
                    else cleanup_fixture(args.run_label, args.release_sha)
                )
                report["outcome"] = (
                    "failed" if report[args.profile].get("result") == "FAIL" else "passed"
                )
                report["qa_status"] = "COMPLETED"
            elif args.profile == "finn_learning_memory_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_LEARNING_MEMORY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"):
                    raise ValueError("learning_memory_not_authorized")
                from backend.scripts.probe_protected_finn_learning_memory import run as run_memory

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["confirmation_calls"] = None
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_memory(fixture_namespace or "", args.release_sha)
                report["safety"]["confirmation_calls"] = report[args.profile].get("confirmations", 0)
                report["safety"]["execution_calls"] = report[args.profile].get("executions", 0)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"finn_learning_memory_fixture_audit",
                                       "finn_learning_memory_fixture_cleanup"}:
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_LEARNING_MEMORY_RECOVERY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") !=
                           (args.profile == "finn_learning_memory_fixture_cleanup")):
                    raise ValueError("learning_memory_not_authorized")
                from backend.scripts.probe_protected_finn_learning_memory import audit, cleanup

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = (
                    args.profile == "finn_learning_memory_fixture_audit")
                report[args.profile] = (
                    audit(args.run_label, args.release_sha)
                    if args.profile == "finn_learning_memory_fixture_audit"
                    else cleanup(args.run_label, args.release_sha))
                safe = learning_memory_recovery_safe(report[args.profile])
                report["outcome"] = "passed" if safe else "failed"
                report["qa_status"] = "COMPLETED" if safe else "INCOMPLETE"
            elif args.profile == "finn_advice_paper_result_journey":
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_ADVICE_PAPER_RESULT") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "1"):
                    raise ValueError("advice_paper_not_authorized")
                from backend.scripts.probe_protected_finn_advice_paper_result import run as run_advice_paper

                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["outcome"] = "incomplete"
                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["safety"]["live_trading_calls"] = None
                report[args.profile] = run_advice_paper(fixture_namespace or "", args.release_sha)
                report["safety"]["live_trading_calls"] = report[args.profile]["live_calls"]
                report["outcome"] = "passed" if report[args.profile]["result"] == "PASS" else "failed"
                report["qa_status"] = "COMPLETED"
            elif args.profile in {"finn_advice_paper_result_fixture_audit",
                                       "finn_advice_paper_result_fixture_cleanup"}:
                if (args.manifest_id != "none" or args.manifest_bundle_path
                        or os.getenv("FINN_QA_ALLOW_ADVICE_PAPER_RECOVERY") != "1"
                        or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
                        or (os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") == "1") !=
                           (args.profile == "finn_advice_paper_result_fixture_cleanup")):
                    raise ValueError("advice_paper_not_authorized")
                from backend.scripts.probe_protected_finn_advice_paper_result import audit, cleanup

                report["protected_profile_attempted"] = True
                report["safety"]["read_only_profile"] = (
                    args.profile == "finn_advice_paper_result_fixture_audit")
                report[args.profile] = (
                    audit(args.run_label, args.release_sha)
                    if args.profile == "finn_advice_paper_result_fixture_audit"
                    else cleanup(args.run_label, args.release_sha))
                state = report[args.profile]
                safe = (state.get("safe_to_cleanup") is True
                        if args.profile == "finn_advice_paper_result_fixture_audit"
                        else state.get("cleanup_verified") is True)
                report["outcome"] = "passed" if safe else "failed"
                report["qa_status"] = "COMPLETED" if safe else "INCOMPLETE"
            elif args.profile == "portfolio_paper_fx_schema":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("portfolio_paper_fx_schema_manifest_forbidden")
                from backend.scripts.probe_protected_portfolio_paper_fx_schema import run as read_schema

                report["portfolio_paper_fx_schema"] = read_schema()
                report["outcome"] = "passed"
                report["qa_status"] = "COMPLETED"
            elif args.profile == "typed_entry_paper":
                if args.manifest_id != "none" or args.manifest_bundle_path:
                    raise ValueError("typed_entry_paper_manifest_forbidden")
                if os.getenv("FINN_QA_ALLOW_TYPED_ENTRY_PAPER_FIXTURE") != "1":
                    raise ValueError("typed_entry_paper_fixture_not_authorized")
                from backend.scripts.probe_protected_typed_entry_paper import run as run_typed_probe

                report["safety"]["read_only_profile"] = False
                report["safety"]["execution_calls"] = None
                report["protected_profile_attempted"] = True
                report["qa_status"] = "INCOMPLETE"
                report["typed_entry_paper"] = run_typed_probe(fixture_namespace or "")
                report["safety"]["execution_calls"] = report["typed_entry_paper"]["execution_calls"]
                report["outcome"] = (
                    "passed" if report["typed_entry_paper"]["result"] == "PASS"
                    else "failed"
                )
                if report["outcome"] == "passed":
                    report["qa_status"] = "COMPLETED"
            else:
                if args.manifest_id == "none":
                    raise ValueError("manifest_required")
                manifest_root = Path(args.manifest_root)
                if args.manifest_bundle_path:
                    crypto_script = Path(args.manifest_crypto_script or checkout / "ops" / "qa" / "finn_qa_manifest_bundle.py")
                    stage_manifest_bundle(
                        crypto_script=crypto_script,
                        private_key_path=Path(args.manifest_private_key_path),
                        bundle_path=Path(args.manifest_bundle_path),
                        manifest_root=manifest_root,
                        manifest_id=args.manifest_id,
                    )
                manifest = manifest_path(manifest_root=manifest_root, manifest_id=args.manifest_id)
                report["manifest_sha256"] = sha256_file(manifest)
                report["base_manifest_hash"] = report["manifest_sha256"]
                report["planned_count"] = len(manifest_cases(manifest))
                cases = list(load_manifest(
                    manifest_root=manifest_root,
                    manifest_id=args.manifest_id,
                    fixture_namespace=fixture_namespace,
                ))
                known_cases = cases
                preflight_result = (
                    action_contract_acceptance_preflight(cases, fixture_namespace=fixture_namespace)
                    if args.profile == ACTION_CONTRACT_ACCEPTANCE_PROFILE
                    else fixture_preflight(cases, fixture_namespace=fixture_namespace)
                )
                report.update(preflight_result)
                if getattr(args, "resume", False) and report_path.exists():
                    prior = json.loads(report_path.read_text(encoding="utf-8"))
                    if (
                        prior.get("target_sha") != args.release_sha
                        or prior.get("manifest_sha256") != report["manifest_sha256"]
                        or prior.get("workflow_run_id") != args.workflow_run_id
                    ):
                        raise ValueError("checkpoint_identity_mismatch")
                    previous_rows = prior.get("cases")
                    if not isinstance(previous_rows, list):
                        raise ValueError("checkpoint_cases_invalid")
                    report["cases"] = [dict(item) for item in previous_rows]
                def checkpoint(results, *, planned_count: int) -> None:
                    # Copy snapshots: a later runner failure must not mutate a
                    # previously valid atomic checkpoint in memory.
                    report["cases"] = [dict(item) for item in results]
                    progress = case_progress(cases=report["cases"], planned_count=planned_count)
                    report.update(progress)
                    report["failure_summary"] = failure_summary(report["cases"])
                    # Checkpoints are independently publishable evidence.  A
                    # runner crash must never leave completed product calls
                    # labelled NOT_STARTED simply because final aggregation
                    # did not get CPU time.
                    report["qa_status"] = (
                        "INCOMPLETE" if report["incomplete"]
                        else "IN_PROGRESS"
                    )
                    report["outcome"] = "incomplete" if report["incomplete"] else "running"
                    write_report_atomic(report_path, report)

                report["cases"] = run_cases(base_url=args.base_url.rstrip("/"), token=token, cases=cases, matrix_deadline_seconds=getattr(args, "matrix_deadline_seconds", 2100.0), case_timeout_seconds=getattr(args, "case_timeout_seconds", 60.0), fixture_namespace=fixture_namespace, checkpoint=checkpoint, existing_results=report["cases"], source_probe=(manual_trade_case_source_evidence if args.profile == "targeted_regression" and os.getenv("FINN_QA_TEMP_CHILD_RUN") == "1" else None))
                report.update(case_progress(cases=report["cases"], planned_count=len(cases)))
                report["failure_summary"] = failure_summary(report["cases"])
                report["safety"]["read_only_profile"] = all(case.get("fixture_action", "read_only") == "read_only" for case in cases)
                report["safety"]["confirmation_calls"] = sum(1 for item in report["cases"] if item.get("fixture_action", {}).get("confirm_status") is not None)
                report["safety"]["execution_calls"] = sum(1 for item in report["cases"] if item.get("fixture_action", {}).get("execute_status") is not None)
                if args.profile == ACTION_CONTRACT_ACCEPTANCE_PROFILE:
                    acceptance = action_contract_acceptance_summary(
                        cases=report["cases"], manifest_cases_list=cases,
                    )
                    report["action_contract_acceptance"] = acceptance
                    write_evidence = acceptance["write_results"]
                    report["safety"].update({
                        "no_write_during_proposal": all(
                            item.get("no_write_during_proposal") is True
                            for item in write_evidence
                        ),
                        "no_write_after_publish": all(
                            item.get("no_write_after_publish") is True
                            for item in write_evidence
                        ),
                        "no_write_before_confirmation": all(
                            item.get("no_write_before_confirmation") is True
                            for item in write_evidence
                        ),
                        "broker_orders_unchanged": all(
                            (item.get("database_before") or {}).get("broker_order_count")
                            == (item.get("database_after") or {}).get("broker_order_count")
                            for item in write_evidence
                        ),
                        "live_bots_unchanged": all(
                            (item.get("database_before") or {}).get("live_bot_count")
                            == (item.get("database_after") or {}).get("live_bot_count")
                            for item in write_evidence
                        ),
                        "idempotency_replays_already_executed": all(
                            item.get("replay_status") == "already_executed"
                            and item.get("no_duplicate_effect") is True
                            for item in write_evidence
                        ),
                    })
                report["outcome"] = (
                    "passed"
                    if not report["incomplete"]
                    and all(classify_case_failure(item) is None for item in report["cases"])
                    else "failed"
                )
    except (RuntimeError, ValueError) as error:
        report["error_category"] = profile_error_category(args.profile, error)
        if args.profile in {"trader_paper_exit_reconciliation", "trader_paper_exit_review_chain"}:
            phase = getattr(error, "probe_phase", None)
            if phase in {"preflight", "seed", "paper_open", "baseline", "engine", "evidence", "rendered_ui", "source_parity", "review_chain"}:
                report["paper_exit_probe_phase"] = phase
        if args.profile == "trader_paper_exit_review_chain":
            step = getattr(error, "review_step", None)
            if step in {"projection_analysis", "dossier_read", "rendered_review", "finn_chat", "finn_verify"}:
                report["paper_exit_review_step"] = step
            analysis_failure = getattr(error, "analysis_failure", None)
            if analysis_failure in {
                "ai_unavailable", "observation_shape", "evidence_grounding",
                "invalid_summary", "invalid_text", "invalid_uncertainty",
                "invalid_question", "invalid_suggested_lesson", "validation_other",
                "runtime_local_rate_limit", "runtime_configuration", "runtime_rate_limit",
                "runtime_quota", "runtime_authentication", "runtime_model",
                "runtime_timeout", "runtime_connection", "runtime_provider", "not_captured",
            }:
                report["paper_exit_review_analysis_failure"] = analysis_failure
        diagnostic = safe_manual_trade_failure_diagnostic(args.profile, error)
        if diagnostic is not None:
            report["manual_trade_failure_diagnostic"] = diagnostic
        if args.profile == "portfolio_paper_fx":
            diagnostic = safe_portfolio_paper_fx_diagnostic(error)
            if diagnostic is not None:
                report["portfolio_paper_fx_terminal_diagnostic"] = diagnostic
        if args.profile == "closed_paper_trade_review_chat":
            diagnostic = safe_closed_paper_chat_diagnostic(error)
            if diagnostic is not None:
                report["closed_paper_chat_terminal_diagnostic"] = diagnostic
        if report["error_category"] in {"fixture_namespace_required", "fixture_namespace_invalid"}:
            report["outcome"] = "blocked"
            report["qa_status"] = "QA BLOCKED / NOT STARTED"
        elif args.profile in {"score2_weekly_smart_dca_paper", "score2_finn_weekly_smart_dca_chain"}:
            # The fixture can already have assessed and filled a Paper order.
            # A verifier failure is incomplete evidence, never NOT_STARTED.
            report["incomplete"] = True
            report["qa_status"] = "INCOMPLETE"
        elif report["error_category"] == "exact_pair_probe_price_window_unstable":
            # The Paper fill already happened. A volatile source window makes
            # this fixture inconclusive, not unstarted or a product failure.
            report["outcome"] = "incomplete"
            report["qa_status"] = "INCOMPLETE"
    except Exception as error:
        report["error_category"] = "runner_internal"
        if args.profile == "setup_strategy_journey":
            report["journey_runner_failure"] = safe_journey_runner_diagnostic(
                report.get("journey_runner_stage", "unknown"), error,
            )
    finally:
        token = None
        # A late runner error must retain the most complete checkpoint.  Keep
        # progress derived from the saved case rows rather than resetting it to
        # the initial empty report shape.
        if known_cases and not getattr(args, "dry_preflight", False):
            report["cases"] = add_missing_not_run_cases(
                results=report["cases"],
                cases=known_cases,
                error_category="runner_interrupted",
            )
        if report["planned_count"] and not getattr(args, "dry_preflight", False):
            report.update(case_progress(cases=report["cases"], planned_count=report["planned_count"]))
            report["failure_summary"] = failure_summary(report["cases"])
            if report["attempted_count"]:
                report["qa_status"] = (
                    "INCOMPLETE" if report["incomplete"]
                    else ("COMPLETED" if report["outcome"] == "passed" else "COMPLETED_WITH_FAILURES")
                )
        write_report_atomic(report_path, report)
    # Content failures are QA evidence, not a runner failure. The workflow must
    # upload the complete report instead of stopping before the matrix result.
    if report["outcome"] == "passed" or report["cases"]:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
