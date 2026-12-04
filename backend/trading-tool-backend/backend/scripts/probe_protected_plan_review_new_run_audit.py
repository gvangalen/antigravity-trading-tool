"""Read-only, one-run inventory for the retained plan-review QA child."""

from __future__ import annotations

import hashlib
import os
import re

from backend.scripts import probe_protected_plan_review_recovery as recovery
from backend.scripts import probe_protected_score2_stale_paper as fixture


ORIGIN_SHA = "528ccf4952af9f1932f7ea4fd15b7975ddd5b040"
SOURCE_RUN_ID = "47335711206"
NAMESPACE_PREFIX = f"qa-{SOURCE_RUN_ID}-1-{ORIGIN_SHA[:8]}-"
RUN_LABEL_DIGEST = "92c39665685c2390bfdbc5e296c4f91143ecb1cb97aff237bb54e7cecaaae848"
SAFE_ERRORS = frozenset({"plan_feed_new_audit_not_authorized",
                         "plan_feed_new_audit_failed"})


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


def audit_fixture(run_label: str, current_sha: str) -> dict:
    bound = _authorized(run_label, current_sha)
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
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
            candidates = [row[0] for row in cur.fetchall()]
        if not candidates:
            return {"fixture_state": "NO_MATCHING_NAMESPACE", "safe_to_cleanup": False,
                    "candidate_count": 0}
        if (len(candidates) != 1 or not isinstance(candidates[0], str)
                or not re.fullmatch(re.escape(NAMESPACE_PREFIX) + r"[0-9a-f]{8}",
                                    candidates[0])):
            return {"fixture_state": "RETAINED_UNVERIFIED", "safe_to_cleanup": False,
                    "candidate_count": min(len(candidates), 2)}

        namespace = candidates[0]
        target = recovery._target(conn, namespace, bound, lock=False,
                                  origin_sha=ORIGIN_SHA)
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
        return {
            "fixture_state": "QUARANTINED_INACTIVE" if inactive else "RETAINED_UNVERIFIED",
            "safe_to_cleanup": False,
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
        }
    finally:
        conn.rollback()
        conn.close()
