"""Read-only, bounded diagnosis for the failed selected-plan product QA run."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter

from backend.scripts import probe_protected_plan_review_journey as plan
from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_score2_stale_paper as fixture


ORIGIN_SHA = "89dbab4994437ede2ee6bf32688f56ab6c1d449f"
SOURCE_RUN_ID = "47351371580"
RUN_LABEL = "qa-plan-review-1510-20261204"
NAMESPACE_PREFIX = f"qa-{SOURCE_RUN_ID}-1-{ORIGIN_SHA[:8]}-"
SAFE_ERRORS = frozenset({"plan_feed_1510_audit_not_authorized",
                         "plan_feed_1510_audit_failed"})
ANSWER_KINDS = frozenset({
    "free_text", "grounded_plan_review", "selected_plan_unavailable",
    "factual_source", "provider_unavailable",
})
VERIFIER_ACTIONS = frozenset({
    "deliver", "repair_once", "downgrade_to_fact",
    "downgrade_to_clarification", "downgrade_to_unavailable", "reject",
})
READ_STATUSES = recovery.READ_STATUSES | {"executing"}
TERMINAL_REASON_CODES = frozenset({
    "responses_evidence_not_verified", "no_evidence_available",
    "personal_fit_not_established", "current_market_claim_unverified",
    "saved_action_claim_unverified", "trading_outcome_claim_unverified",
    "user_condition_bypass_blocked", "saved_entity_type_unverified",
    "turn_contract_mismatch", "price_relation_conflicts_with_source",
    "profile_presence_conflicts_with_source", "latest_quote_conflicts_with_source",
    "source_moment_conflicts_with_source", "source_unavailable",
    "insufficient_evidence", "responses_tool_execution_failed",
    "responses_provider_timeout",
})
RESPONSES_READ_SOURCES = frozenset({
    "responses_tool_loop", "owner_scoped_account_projection",
    "responses_typed_capability_facts",
})


def _authorized(run_label: str, current_sha: str) -> int:
    owner = os.getenv("FINN_QA_USER_ID", "")
    if (run_label != RUN_LABEL or not re.fullmatch(r"[0-9a-f]{40}", current_sha)
            or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_1510_AUDIT") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "0"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"
            or not owner.isdecimal() or int(owner) <= 0):
        raise RuntimeError("plan_feed_1510_audit_not_authorized")
    return int(owner)


def _candidate(conn, bound: int) -> tuple[str | None, int]:
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s",
                    (bound,))
        owner = cur.fetchone()
        if (not owner or owner[0] != "user" or owner[1] is not True
                or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
            raise RuntimeError("plan_feed_1510_audit_not_authorized")
        cur.execute("SELECT COUNT(*) FROM exchange_keys WHERE user_id=%s", (bound,))
        if cur.fetchone()[0]:
            raise RuntimeError("plan_feed_1510_audit_not_authorized")
        cur.execute("""SELECT ai_preferences->>'qa_namespace' FROM users
                       WHERE ai_preferences->>'qa_namespace' LIKE %s""",
                    (f"{NAMESPACE_PREFIX}%",))
        candidates = [row[0] for row in cur.fetchall()]
    if (len(candidates) != 1 or not isinstance(candidates[0], str)
            or not re.fullmatch(re.escape(NAMESPACE_PREFIX) + r"[0-9a-f]{8}",
                                candidates[0])):
        return None, min(len(candidates), 2)
    return candidates[0], 1


def _plan_call_checks(trace: object, setup_id: int, name: str) -> dict:
    if not isinstance(trace, list):
        return {"call_count": 0, "truncated": False, "calls": [], "all_exact": False}
    calls = [item for item in trace if isinstance(item, dict)
             and item.get("name") == "get_active_plan_and_strategy"]
    checks = []
    for call in calls[:5]:
        result = call.get("result")
        results = result.get("results") if isinstance(result, dict) else None
        reads = [item for item in results if isinstance(item, dict)
                 and item.get("scope") == "read_active_setup"] if isinstance(results, list) else []
        read = reads[0] if len(reads) == 1 else {}
        data = read.get("data") if isinstance(read.get("data"), dict) else {}
        checks.append({
            "read_count": min(len(reads), 2),
            "status": read.get("status") if read.get("status") in
                {"completed", "failed", "executing"} else "other_or_missing",
            "setup_id_match": str(data.get("setup_id")) == str(setup_id),
            "pair_match": str(data.get("pair") or "").upper() == "BTC/USDT",
            "name_match": str(data.get("name") or "") == name,
        })
    exact = bool(calls) and len(calls) <= 5 and all(
        check == {"read_count": 1, "status": "completed",
                  "setup_id_match": True, "pair_match": True,
                  "name_match": True} for check in checks)
    return {"call_count": min(len(calls), 6), "truncated": len(calls) > 5,
            "calls": checks, "all_exact": exact}


def _direct_selected_run(conn, child: int, setup: tuple | None,
                         run: tuple | None) -> dict:
    context = run[5] if run and isinstance(run[5], dict) else {}
    item_id = context.get("feed_item_id")
    cards = []
    if isinstance(item_id, str) and item_id and setup is not None:
        with conn.cursor() as cur:
            cur.execute("""SELECT id,event_key,event_type,subject_type,subject_id,
                                  symbol,status,evidence
                           FROM finn_coach_feed_items
                           WHERE user_id=%s AND id=%s""", (child, item_id))
            cards = cur.fetchall()
    card = cards[0] if len(cards) == 1 else None
    evidence = card[7] if card and isinstance(card[7], dict) else {}
    setup_id, setup_name, market_id = setup if setup else (None, None, None)
    checks = {
        "owner_run_present": run is not None,
        "terminal_run": run is not None and run[1] in recovery.TERMINAL_STATUSES,
        "run_surface_feed": context.get("surface") == "qa_coach_feed",
        "selected_item_present": isinstance(item_id, str) and bool(item_id),
        "one_owner_card": len(cards) == 1,
        "event_key_exact": bool(card) and card[1] == f"plan-review:{setup_id}",
        "event_type_plan_review": bool(card) and card[2] == "plan_review",
        "subject_setup_exact": bool(card) and card[3] == "setup"
            and str(card[4]) == str(setup_id),
        "card_symbol_btc": bool(card) and card[5] == "BTC",
        "card_status_allowed": bool(card) and card[6] in recovery.CARD_STATUSES,
        "evidence_setup_exact": bool(card) and setup_id is not None
            and str(evidence.get("setup_id")) == str(setup_id),
        "evidence_pair_usdt": evidence.get("trading_pair") == "BTC/USDT",
        "evidence_market_exact": market_id is not None
            and str(evidence.get("market_id")) == str(market_id),
        "setup_name_exact": setup_name == plan.NAMES["USDT"],
        "run_trace_present": bool(run and run[6]),
    }
    return {"checks": checks, "bound": all(checks.values())}


def _read_scope_summary(trace: object) -> dict:
    if not isinstance(trace, list):
        return {"categories": [], "result_count": 0, "truncated": False}
    counts: Counter[tuple[str, str]] = Counter()
    seen = 0
    truncated = len(trace) > 32
    for call in trace[:32]:
        result = call.get("result") if isinstance(call, dict) else None
        results = result.get("results") if isinstance(result, dict) else None
        if not isinstance(results, list):
            continue
        for item in results:
            if seen == 32:
                truncated = True
                break
            seen += 1
            scope = item.get("scope") if isinstance(item, dict) else None
            status = item.get("status") if isinstance(item, dict) else None
            counts[(scope if isinstance(scope, str)
                    and scope in recovery.DIAGNOSTIC_READ_TOOLS else "other",
                    status if isinstance(status, str)
                    and status in READ_STATUSES else "other")] += 1
    categories = [
        {"scope": scope, "status": status, "count": min(count, 4)}
        for (scope, status), count in sorted(counts.items())[:12]
    ]
    return {"categories": categories, "result_count": min(seen, 32),
            "truncated": truncated or len(counts) > 12}


def _terminal_cause(conn, child: int, run_id: str, error_code: object,
                    status: str) -> dict:
    queries = (
        ("policy", "SELECT decision_json FROM finn_v2_policy_decisions "
         "WHERE user_id=%s AND run_id=%s ORDER BY created_at DESC LIMIT 4"),
        ("verifier", "SELECT action,passed,reason_codes_json FROM finn_v2_verifier_results "
         "WHERE user_id=%s AND run_id=%s ORDER BY created_at DESC LIMIT 4"),
        ("orchestrator", "SELECT unavailable_codes_json FROM finn_v2_orchestrator_results "
         "WHERE user_id=%s AND run_id=%s ORDER BY created_at DESC LIMIT 4"),
        ("reasoning", "SELECT result_json FROM finn_v2_reasoning_results "
         "WHERE user_id=%s AND run_id=%s ORDER BY created_at DESC LIMIT 4"),
    )
    rows_by_phase = {}
    for phase, query in queries:
        with conn.cursor() as cur:
            cur.execute(query, (child, run_id))
            rows_by_phase[phase] = cur.fetchall()
    verifier_rows = rows_by_phase["verifier"]
    actions = {row[0] for row in verifier_rows
               if isinstance(row[0], str) and row[0] in VERIFIER_ACTIONS}
    action = (next(iter(actions)) if len(actions) == 1 and
              all(row[0] in actions for row in verifier_rows
                  if isinstance(row[0], str)) and
              all(isinstance(row[0], str) for row in verifier_rows) else
              "multiple_or_missing")
    code = error_code if isinstance(error_code, str) else None
    reason_class = "none" if not code else "other"
    if code:
        def codes_from(row: tuple, key: str | None = None) -> list:
            value = row[0]
            if key is not None:
                value = value.get(key) if isinstance(value, dict) else None
            return value if isinstance(value, list) else []

        phase_codes = (
            ("policy", lambda row: codes_from(row, "blocking_codes")),
            ("verifier", lambda row: row[2]),
            ("orchestrator", lambda row: codes_from(row)),
            ("reasoning", lambda row: codes_from(row, "uncertainty_codes")),
        )
        for phase, extract in phase_codes:
            if any(code in codes for row in rows_by_phase[phase]
                   if isinstance((codes := extract(row)), list)):
                reason_class = phase
                break
        if reason_class == "other" and code == f"terminal_{status}":
            reason_class = "terminal_fallback"
    return {"reason_class": reason_class, "verifier_action": action,
            "verifier_rows": min(len(verifier_rows), 4),
            "verifier_rows_truncated": len(verifier_rows) > 3}


def _terminal_code_detail(response: object, error_code: object) -> dict:
    value = response if isinstance(response, dict) else {}
    code = error_code if isinstance(error_code, str) else None
    uncertainty = value.get("uncertainty")
    uncertainty_code = (uncertainty[0] if isinstance(uncertainty, list)
                        and len(uncertainty) == 1
                        and isinstance(uncertainty[0], str) else None)
    provenance = value.get("reasoning_provenance")
    source = (provenance.get("reasoning_source")
              if isinstance(provenance, dict) else None)
    verifier_status = value.get("verifier_status")
    exact_uncertainty = bool(code and uncertainty == [code])
    responses_read_proven = bool(
        value.get("mode") == "UNAVAILABLE"
        and value.get("response_source") == "v2_runtime"
        and isinstance(verifier_status, str)
        and verifier_status in {"failed", "not_run"}
        and exact_uncertainty
        and isinstance(source, str) and source in RESPONSES_READ_SOURCES
    )
    return {
        "run_error_code": code if code in TERMINAL_REASON_CODES else
            "other" if code else "none",
        "uncertainty_code": uncertainty_code if uncertainty_code in TERMINAL_REASON_CODES
            else "other" if uncertainty_code else "missing_or_multiple",
        "uncertainty_matches_run_code": exact_uncertainty,
        "complete_responses_read_proven": responses_read_proven,
        # The placeholder response shape is shared, so it cannot prove this path.
        "terminalize_unavailable_proven": False,
    }


def audit_fixture(run_label: str, current_sha: str) -> dict:
    bound = _authorized(run_label, current_sha)
    conn = fixture._connection()
    try:
        namespace, count = _candidate(conn, bound)
        if namespace is None:
            return {"fixture_state": "NO_MATCHING_NAMESPACE" if count == 0
                    else "RETAINED_UNVERIFIED", "candidate_count": count,
                    "safe_to_cleanup": False}
        target = recovery._target(conn, namespace, bound, lock=False,
                                  origin_sha=ORIGIN_SHA)
        child = target.get("child")
        marker_bound = target.get("marker_bound") is True
        if not marker_bound or not child:
            return {"fixture_state": "RETAINED_UNVERIFIED", "candidate_count": 1,
                    "marker_bound": False, "safe_to_cleanup": False}
        with conn.cursor() as cur:
            cur.execute("""SELECT s.id,s.name,s.market_id FROM setups s
                           JOIN trading_markets m ON m.id=s.market_id
                           WHERE s.user_id=%s AND s.symbol='BTC'
                             AND m.quote_currency='USDT'""", (child,))
            setups = cur.fetchall()
            cur.execute("""SELECT r.id,r.status,r.error_code,r.response_json,c.state_json,
                                  r.client_context_json,r.trace_id
                           FROM finn_v2_runs r LEFT JOIN finn_v2_runtime_contracts c
                             ON c.run_id=r.id AND c.user_id=r.user_id
                           WHERE r.user_id=%s ORDER BY r.created_at,r.id LIMIT 4""", (child,))
            runs = cur.fetchall()
            cur.execute("SELECT COUNT(*) FROM finn_v2_proposals WHERE user_id=%s", (child,))
            proposal_rows = cur.fetchone()[0]
        turns = target.get("turns") or []
        selected = [row for row in target.get("feed_diagnostics") or []
                    if row.get("selected_by_run") is True]
        card = selected[0] if len(selected) == 1 else {}
        binding_checks = {
            "one_selected_card": len(selected) == 1,
            "event_type_plan_review": card.get("event_type") == "plan_review",
            "subject_usdt": card.get("subject_relation") == "usdt",
            "event_key_exact": card.get("event_key_matches_subject_plan") is True,
            "evidence_pair_usdt": card.get("evidence_pair") == "btc_usdt",
            "evidence_setup_exact": card.get("evidence_setup_matches_subject") is True,
            "one_turn_selected": len(turns) == 1
                and turns[0].get("selected_card_bound") is True,
            "owner_run_scope": target.get("owner_scope_ok") is True,
            "setup_shape": target.get("setup_shape_ok") is True,
            "inactive_bot_present": target.get("bot") is not None,
        }
        selected_bound = all(binding_checks.values())
        run_set_consistent = (len(runs) <= 3
                              and target.get("run_count") == len(runs))
        direct_runs = []
        for run in runs[:3]:
            direct = _direct_selected_run(
                conn, child, setups[0] if len(setups) == 1 else None, run)
            direct_bound = (run_set_consistent and direct["bound"]
                            and target.get("marker_bound") is True
                            and target.get("setup_shape_ok") is True
                            and target.get("bot") is not None
                            and target.get("financial_rows_present") is False
                            and target.get("inactive_portfolio_empty") is True)
            plan_calls = None
            if direct_bound:
                state = run[4] if isinstance(run[4], dict) else {}
                exchange = state.get("responses_exchange") or state.get("responses_progress") or {}
                trace = exchange.get("tool_trace") if isinstance(exchange, dict) else None
                plan_calls = _plan_call_checks(trace, setups[0][0], setups[0][1])
                answer_kind = (exchange.get("answer_kind")
                               if isinstance(exchange, dict) else None)
                cause = _terminal_cause(conn, child, run[0], run[2], run[1])
                terminal_detail = _terminal_code_detail(run[3], run[2])
                read_scopes = _read_scope_summary(trace)
            else:
                answer_kind = None
                cause = None
                terminal_detail = None
                read_scopes = None
            response = run[3] if direct_bound and isinstance(run[3], dict) else {}
            content = response.get("content") if isinstance(response.get("content"), str) else ""
            answer_checks = plan._answer_checks(content, "USDT") if content else None
            direct_runs.append({
                "direct_selected_plan_bound": direct_bound,
                "direct_selected_plan_checks": direct["checks"],
                "terminal": {"status": run[1] if direct_bound else "unknown",
                             "error_code": (run[2] if run[2] in
                                 plan.coach_probe.SAFE_TURN_ERROR_CODES else
                                 "other" if run[2] else "none") if direct_bound else "unknown"},
                "answer_checks": {key: answer_checks.get(key) is True for key in (
                    "current_status_first", "setup", "pair", "practical_check",
                    "other_pair_absent", "no_fabricated_buy")} if answer_checks else None,
                "plan_calls": plan_calls,
                "answer_kind": (answer_kind if isinstance(answer_kind, str)
                                and answer_kind in ANSWER_KINDS else
                                "other" if answer_kind else "missing") if direct_bound else None,
                "terminal_cause": cause,
                "terminal_detail": terminal_detail,
                "read_scopes": read_scopes,
                "trace_withheld": plan_calls is None,
            })
        return {
            "fixture_state": "QUARANTINED_INACTIVE" if target.get("marker_bound") is True
                and target.get("setup_shape_ok") is True
                and target.get("bot") is not None
                and target.get("owner_scope_ok") is True
                and selected_bound
                and target.get("financial_rows_present") is False
                and target.get("inactive_portfolio_empty") is True
                and target.get("run_count") == 1 else "RETAINED_UNVERIFIED",
            "safe_to_cleanup": False,
            "candidate_count": 1,
            "namespace_sha256": hashlib.sha256(namespace.encode("ascii")).hexdigest(),
            "marker_bound": marker_bound,
            "setup_shape_ok": target.get("setup_shape_ok") is True,
            "selected_plan_card_bound": selected_bound,
            "selected_plan_card_checks": binding_checks,
            "direct_runs": direct_runs,
            "feed_row_count": min(target.get("feed_row_count", 0), 7),
            "feed_rows_truncated": target.get("feed_row_count", 0) > 6,
            "financial_rows_present": target.get("financial_rows_present"),
            "inactive_portfolio_empty": target.get("inactive_portfolio_empty"),
            "run_count": min(target.get("run_count", 0), 4),
            "run_rows_truncated": target.get("run_count", 0) > 3,
            "run_set_consistent": run_set_consistent,
            "proposal_rows_present": proposal_rows != 0 if any(
                row["direct_selected_plan_bound"] for row in direct_runs) else None,
        }
    finally:
        conn.rollback()
        conn.close()
