"""Read-only, one-run inventory for the retained plan-review QA child."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter

from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_plan_review_journey as plan
from backend.scripts import probe_protected_score2_stale_paper as fixture


ORIGIN_SHA = "528ccf4952af9f1932f7ea4fd15b7975ddd5b040"
SOURCE_RUN_ID = "47335711206"
NAMESPACE_PREFIX = f"qa-{SOURCE_RUN_ID}-1-{ORIGIN_SHA[:8]}-"
RUN_LABEL_DIGEST = "92c39665685c2390bfdbc5e296c4f91143ecb1cb97aff237bb54e7cecaaae848"
NAMESPACE_DIGEST = "5b4f0957de8202dcc26bb17fdbb5f834a06a0ebd5c5cc2ba703ed7528553a5ee"
SAFE_ERRORS = frozenset({"plan_feed_new_audit_not_authorized",
                         "plan_feed_new_audit_failed",
                         "plan_feed_new_cleanup_not_authorized",
                         "plan_feed_new_cleanup_failed"})
NEW_READ_RESULTS = Counter({
    ("read_active_setup", "completed", True): 3,
    ("read_asset_scores", "completed", True): 1,
    ("read_asset_scores", "failed", False): 2,
    ("read_bot_status", "failed", False): 3,
    ("read_confirmed_lessons", "failed", False): 1,
    ("read_latest_report", "failed", False): 1,
    ("read_linked_bot", "failed", False): 1,
    ("read_linked_strategy", "failed", False): 3,
    ("read_market_snapshot", "completed", True): 1,
    ("read_portfolio", "completed", True): 6,
    ("read_profile", "completed", True): 1,
    ("read_review_history", "executing", None): 3,
})
NEW_READ_SELECTORS = {
    **recovery.EXACT_READ_SELECTORS,
    "read_active_setup": ("setup_id",),
    "read_asset_scores": ("asset",),
    "read_bot_status": ("setup_id",),
    "read_latest_report": ("asset",),
    "read_linked_bot": ("setup_id",),
    "read_linked_strategy": ("setup_id",),
    "read_review_history": ("asset",),
}
SCORE_ERROR_CODES = frozenset({
    "market_pair_ambiguous", "market_pair_not_supported",
    "market_quote_not_supported", "tool_timeout", "tool_internal_error",
})


def _authorized(run_label: str, current_sha: str) -> int:
    owner = os.getenv("FINN_QA_USER_ID", "")
    if (not re.fullmatch(r"qa-plan-review-20261204-[0-9a-f]{8}", run_label)
            or hashlib.sha256(run_label.encode("ascii")).hexdigest() != RUN_LABEL_DIGEST
            or not re.fullmatch(r"[0-9a-f]{40}", current_sha)
            or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_AUDIT") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "0"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"
            or not owner.isdecimal() or int(owner) <= 0):
        raise RuntimeError("plan_feed_new_audit_not_authorized")
    return int(owner)


def _authorized_cleanup(run_label: str, current_sha: str) -> int:
    owner = os.getenv("FINN_QA_USER_ID", "")
    if (not re.fullmatch(r"qa-plan-review-20261204-[0-9a-f]{8}", run_label)
            or hashlib.sha256(run_label.encode("ascii")).hexdigest() != RUN_LABEL_DIGEST
            or not re.fullmatch(r"[0-9a-f]{40}", current_sha)
            or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_NEW_CLEANUP") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") != "0"
            or not owner.isdecimal() or int(owner) <= 0):
        raise RuntimeError("plan_feed_new_cleanup_not_authorized")
    return int(owner)


def _bound_candidates(conn, bound: int, *, read_only: bool) -> list[str]:
    with conn.cursor() as cur:
        if read_only:
            cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s",
                    (bound,))
        owner = cur.fetchone()
        if (not owner or owner[0] != "user" or owner[1] is not True
                or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
            raise RuntimeError("plan_feed_new_audit_not_authorized")
        cur.execute("""SELECT ai_preferences->>'qa_namespace' FROM users
                       WHERE ai_preferences->>'qa_namespace' LIKE %s""",
                    (f"{NAMESPACE_PREFIX}%",))
        return [row[0] for row in cur.fetchall()]


def _exact_candidate(candidates: list[str]) -> str | None:
    if (len(candidates) != 1 or not isinstance(candidates[0], str)
            or not re.fullmatch(re.escape(NAMESPACE_PREFIX) + r"[0-9a-f]{8}",
                                candidates[0])):
        return None
    return candidates[0]


def _setup_artifact_category(row: tuple, *, run_id: int, setup_id: int,
                             setup_name: str, market_id: int) -> str:
    if row[5] is None:
        return "artifact_missing"
    if row[1] != run_id or row[2:4] != ("completed", True):
        return "call_not_completed"
    if row[5] != run_id or row[6] is not True or row[7] != "read_active_setup":
        return "artifact_scope_mismatch"
    selector = row[4]
    if (not isinstance(selector, dict)
            or str(selector.get("setup_id")) != str(setup_id)
            or any(key in selector and str(selector[key]) != str(value)
                   for key, value in (("asset", "BTC"), ("symbol", "BTC"),
                                      ("quote_currency", "USDT"),
                                      ("pair", "BTC/USDT"),
                                      ("market_id", market_id),
                                      ("_selected_feed_setup_id", setup_id)))):
        return "selector_mismatch"
    payload = row[8]
    if not isinstance(payload, dict):
        return "payload_missing"
    if (str(payload.get("setup_id")) != str(setup_id)
            or payload.get("name") != setup_name == plan.NAMES["USDT"]
            or payload.get("symbol") != "BTC"
            or str(payload.get("market_id")) != str(market_id)
            or payload.get("quote_currency") != "USDT"
            or payload.get("pair") != "BTC/USDT"):
        return "payload_identity_mismatch"
    return "exact"


def _typed_source_diagnostic(conn, child: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("""SELECT s.id,s.name,s.symbol,s.market_id,m.quote_currency
                       FROM setups s JOIN trading_markets m ON m.id=s.market_id
                       WHERE s.user_id=%s AND s.symbol='BTC'
                         AND m.quote_currency='USDT'""", (child,))
        setups = cur.fetchall()
        cur.execute("""SELECT run_id,tool_name,status,success,selector_json,
                              result_summary_json,error_codes_json
                       FROM finn_v2_tool_calls WHERE user_id=%s""", (child,))
        calls = cur.fetchall()
        cur.execute("SELECT id,response_json FROM finn_v2_runs WHERE user_id=%s", (child,))
        runs = cur.fetchall()
        cur.execute("SELECT run_id,state_json FROM finn_v2_runtime_contracts WHERE user_id=%s",
                    (child,))
        contracts = cur.fetchall()
        cur.execute("""SELECT c.id,c.run_id,c.status,c.success,c.selector_json,
                              e.run_id,e.user_scoped,e.tool_name,e.payload_json
                       FROM finn_v2_tool_calls c
                       LEFT JOIN finn_v2_evidence_artifacts e
                         ON e.tool_call_id=c.id AND e.user_id=c.user_id
                        AND e.run_id=c.run_id
                       WHERE c.user_id=%s AND c.tool_name='read_active_setup'""",
                    (child,))
        artifacts = cur.fetchall()
    if len(setups) != 1 or len(runs) != 1:
        return {"active_setup_result_bound": False, "typed_trace_bound": False,
                "score_failure_categories": [], "first_line": {}}

    setup_id, setup_name, symbol, market_id, quote = setups[0]
    run_id, response = runs[0]
    active = [row for row in calls if row[1] == "read_active_setup"]
    active_summary_bound = len(active) == 3 and all(
        row[0] == run_id and row[2:4] == ("completed", True)
        and isinstance(row[4], dict) and str(row[4].get("setup_id")) == str(setup_id)
        and isinstance(row[5], dict) and row[5].get("title") == "active_setup"
        and str(row[5].get("setup_id")) == str(setup_id)
        and row[5].get("symbol") == "BTC"
        for row in active
    )
    all_artifact_categories = sorted(_setup_artifact_category(
        row, run_id=run_id, setup_id=setup_id, setup_name=setup_name,
        market_id=market_id) for row in artifacts)
    active_evidence_bound = (len(artifacts) == 3
                             and len({row[0] for row in artifacts}) == 3
                             and all_artifact_categories == ["exact"] * 3
                             and symbol == "BTC" and quote == "USDT")
    active_bound = active_summary_bound and active_evidence_bound
    quote_selectors = sum(
        row[4].get("quote_currency") == "USDT"
        for row in active if isinstance(row[4], dict)
    )
    state = next((value for key, value in contracts if key == run_id), {}) or {}
    exchange = state.get("responses_exchange") or state.get("responses_progress") or {}
    trace = exchange.get("tool_trace") or []
    typed_results = []
    if isinstance(trace, list):
        for item in trace:
            if not isinstance(item, dict) or item.get("name") not in recovery.READ_TOOLS:
                continue
            results = (item.get("result") or {}).get("results") or []
            for result in results if isinstance(results, list) else []:
                if not isinstance(result, dict) or result.get("scope") != "read_active_setup":
                    continue
                typed_results.append(result)
    typed_bound = bool(typed_results) and all(
        result.get("status") == "completed"
        and isinstance(result.get("data"), dict)
        and str(result["data"].get("setup_id")) == str(setup_id)
        and result["data"].get("name") == setup_name == plan.NAMES["USDT"]
        and result["data"].get("symbol") == symbol == "BTC"
        and str(result["data"].get("market_id")) == str(market_id)
        and result["data"].get("quote_currency") == quote == "USDT"
        and result["data"].get("pair") == "BTC/USDT"
        for result in typed_results
    )

    failed_scores = [row for row in calls if row[1] == "read_asset_scores"
                     and row[2:4] == ("failed", False)]
    score_categories = sorted(
        code if isinstance(code, str) and code in SCORE_ERROR_CODES else "other"
        for row in failed_scores for code in (
            row[6] if isinstance(row[6], list) and row[6] else ["unknown"])
    )
    content = (response or {}).get("content") if isinstance(response, dict) else None
    lines = content.splitlines() if isinstance(content, str) else []
    first = lines[0].strip().casefold() if lines else ""
    first_nonempty = next((line.strip() for line in lines if line.strip()), "")
    return {
        "active_setup_result_bound": active_bound,
        "active_setup_evidence_bound": active_evidence_bound,
        "active_setup_artifact_categories": all_artifact_categories[:4],
        "active_setup_artifact_count": min(len(artifacts), 5),
        "active_setup_artifacts_truncated": len(artifacts) > 4,
        "active_setup_quote_selector_count": quote_selectors,
        "typed_trace_bound": typed_bound,
        "score_failure_categories": score_categories,
        "score_failure_count": len(failed_scores),
        "first_line": {
            "blank": not first,
            "pair_present": "btc/usdt" in first,
            "plan_word_present": "plan" in first,
            "setup_name_present": plan.NAMES["USDT"].casefold() in first,
            "generic_setup_word_present": "setup" in first,
            "first_nonempty_line_status_accepted": bool(first_nonempty) and
                plan._answer_checks(first_nonempty, "USDT")["current_status_first"],
        },
        "answer_has_exact_setup_name": isinstance(content, str)
            and plan.NAMES["USDT"].casefold() in content.casefold(),
        "answer_has_generic_setup_word": isinstance(content, str)
            and "setup" in content.casefold(),
    }


def audit_fixture(run_label: str, current_sha: str) -> dict:
    bound = _authorized(run_label, current_sha)
    conn = fixture._connection()
    try:
        candidates = _bound_candidates(conn, bound, read_only=True)
        if not candidates:
            return {"fixture_state": "NO_MATCHING_NAMESPACE", "safe_to_cleanup": False,
                    "candidate_count": 0}
        namespace = _exact_candidate(candidates)
        if (namespace is None or hashlib.sha256(namespace.encode("ascii")).hexdigest()
                != NAMESPACE_DIGEST):
            return {"fixture_state": "RETAINED_UNVERIFIED", "safe_to_cleanup": False,
                    "candidate_count": min(len(candidates), 2)}
        target = recovery._target(
            conn, namespace, bound, lock=False, origin_sha=ORIGIN_SHA,
            eth_feed_status=("resolved", "unread"), read_results=NEW_READ_RESULTS,
            read_selectors=NEW_READ_SELECTORS,
        )
        typed = _typed_source_diagnostic(conn, target["child"]) if target.get("child") else {}
        marker_bound = target.get("marker_bound") is True
        turns = target.get("turns", [])
        selected_cards = [row for row in target.get("feed_diagnostics", [])
                          if row.get("selected_by_run") is True]
        selected_plan_card_bound = (
            len(selected_cards) == 1
            and selected_cards[0].get("event_type") == "plan_review"
            and selected_cards[0].get("subject_relation") == "usdt"
            and selected_cards[0].get("evidence_pair") == "btc_usdt"
            and selected_cards[0].get("evidence_setup_matches_subject") is True
        )
        inactive = (marker_bound and target.get("bot") is not None
                    and target.get("setup_shape_ok") is True
                    and target.get("owner_scope_ok") is True
                    and selected_plan_card_bound
                    and target.get("unexpected_tool_call_present") is False
                    and target.get("financial_rows_present") is False
                    and target.get("inactive_portfolio_empty") is True
                    and target.get("run_count") == 1
                    and target.get("terminal_turns") is True)
        inactive = inactive and len(turns) == 1 and turns[0].get("selected_card_bound") is True
        inactive = inactive and turns[0].get("pair") == "USDT"
        safe_to_cleanup = (inactive and target.get("safe_to_cleanup") is True
                           and target.get("fixture_state") == "QUARANTINED_INACTIVE"
                           and typed.get("active_setup_result_bound") is True
                           and typed.get("typed_trace_bound") is True
                           and typed.get("score_failure_count") == 2)
        return {
            "fixture_state": "QUARANTINED_INACTIVE" if inactive else "RETAINED_UNVERIFIED",
            "safe_to_cleanup": safe_to_cleanup,
            "candidate_count": 1,
            "namespace_sha256": (hashlib.sha256(namespace.encode("ascii")).hexdigest()
                                 if marker_bound else None),
            "marker_bound": marker_bound,
            "setup_shape_ok": target.get("setup_shape_ok") is True,
            "owner_scope_ok": target.get("owner_scope_ok") is True,
            "selected_plan_card_bound": selected_plan_card_bound,
            "financial_rows_present": target.get("financial_rows_present"),
            "inactive_portfolio_empty": target.get("inactive_portfolio_empty"),
            "run_count": target.get("run_count", 0),
            "terminal_turns": target.get("terminal_turns"),
            "turns": turns,
            "failed_answer_checks": [
                sorted(key for key, passed in (turn.get("answer_checks") or {}).items()
                       if passed is False)
                for turn in turns
            ],
            "feed_row_count": target.get("feed_row_count", 0),
            "feed_diagnostics_truncated": target.get("feed_diagnostics_truncated", False),
            "feed_diagnostics": target.get("feed_diagnostics", []),
            "tool_call_count": target.get("tool_call_count", 0),
            "tool_diagnostics_truncated": target.get("tool_diagnostics_truncated", False),
            "tool_diagnostics": target.get("tool_diagnostics", []),
            "unexpected_tool_call_present": target.get("unexpected_tool_call_present"),
            "typed_source_diagnostic": typed,
        }
    finally:
        conn.rollback()
        conn.close()


def cleanup_fixture(run_label: str, current_sha: str) -> dict:
    bound = _authorized_cleanup(run_label, current_sha)
    conn = fixture._connection()
    stage = "target"
    try:
        candidates = _bound_candidates(conn, bound, read_only=False)
        namespace = _exact_candidate(candidates)
        if (namespace is None or hashlib.sha256(namespace.encode("ascii")).hexdigest()
                != NAMESPACE_DIGEST):
            conn.rollback()
            return {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                    "safe_to_cleanup": False}
        target = recovery._target(
            conn, namespace, bound, lock=True, origin_sha=ORIGIN_SHA,
            eth_feed_status=("resolved", "unread"), read_results=NEW_READ_RESULTS,
            read_selectors=NEW_READ_SELECTORS,
        )
        child = target.get("child")
        typed = _typed_source_diagnostic(conn, child) if child else {}
        if (target.get("safe_to_cleanup") is not True
                or target.get("fixture_state") != "QUARANTINED_INACTIVE"
                or typed.get("active_setup_result_bound") is not True
                or typed.get("typed_trace_bound") is not True
                or typed.get("score_failure_count") != 2):
            conn.rollback()
            return {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                    "safe_to_cleanup": False}
        with conn.cursor() as cur:
            for table in recovery.DELETE_TABLES:
                stage = table
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"DELETE FROM {table} WHERE user_id=%s", (child,))
            stage = "user"
            cur.execute("DELETE FROM users WHERE id=%s AND is_active=FALSE", (child,))
            if cur.rowcount != 1:
                raise RuntimeError("plan_feed_new_cleanup_failed")
        stage = "commit"
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM users WHERE id=%s", (child,))
            if cur.fetchone()[0] != 0:
                return {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                        "cleanup_stage": "user", "sqlstate_class": "unknown"}
        return {"result": "PASS", "fixture_state": "NO_RETAINED_FIXTURE",
                "safe_to_cleanup": False}
    except Exception as error:
        conn.rollback()
        failure = recovery.CleanupFailure(stage, getattr(error, "sqlstate", None) or
                                          getattr(error, "pgcode", None))
        return {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                "cleanup_stage": failure.stage, "sqlstate_class": failure.sqlstate_class}
    finally:
        conn.close()
