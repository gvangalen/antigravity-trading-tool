"""One-off, exact-namespace audit and guarded cleanup for a retained plan-feed child."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from backend.scripts import probe_protected_plan_review_journey as plan
from backend.scripts import probe_protected_score2_stale_paper as fixture
from backend.scripts.finn_v2_matrix_transport import TERMINAL_STATUSES


ORIGIN_SHA = "4324930f4ea72a0399227215593548443b701554"
NAMESPACE_DIGEST = "1b8082ff8c99594a1c4aa1b4a57da926513fc00f87cc6297cbbc865a93d33fab"
RUN_ID = "47314064884"
ATTEMPT = "1"
SAFE_ERRORS = frozenset({"plan_feed_not_authorized", "plan_feed_fixture_unsafe",
                         "plan_feed_cleanup_failed", "plan_feed_recovery_failed"})
FINANCIAL_TABLES = (
    "exchange_keys", "bot_orders", "bot_executions", "bot_decisions",
    "bot_trade_plans", "bot_ledger", "finn_v2_proposals", "finn_v2_executions",
)
DELETE_TABLES = (
    "finn_coach_feed_items", "daily_scores", "bot_trade_plans",
    "bot_executions", "bot_ledger", "bot_orders", "bot_decisions",
    "portfolio_value_snapshots_v2", "bot_portfolio_snapshots",
    "portfolio_balance_snapshots", "bot_portfolios", "bot_configs",
    "strategies", "setups", "daily_reports", "watchlists", "macro_data",
    "technical_indicators", "market_data_indicators", "user_indicator_configs",
)
READ_TOOLS = frozenset({
    "get_active_plan_and_strategy", "get_profile_portfolio_and_bots",
    "get_portfolio_and_exposure", "get_personal_asset_outlook",
    "get_market_snapshot", "get_current_score", "get_decision_history",
    "get_saved_setup", "get_saved_setup_inventory",
})
DIAGNOSTIC_READ_TOOLS = READ_TOOLS | frozenset({
    "read_active_setup", "read_linked_strategy", "read_linked_strategies",
    "read_linked_bot", "read_bot_status", "read_profile", "read_portfolio",
    "read_confirmed_lessons", "read_market_snapshot", "read_asset_scores",
    "read_user_preferences", "read_active_asset", "read_indicator_configuration",
    "read_setup_market_matches", "read_forward_returns", "read_macro_snapshot",
    "read_technical_snapshot", "read_watchlist", "read_latest_report",
    "read_review_history", "read_saved_setup_inventory",
})
TOOL_STATUSES = frozenset({"requested", "executing", "completed", "failed"})
CARD_STATUSES = frozenset({"unread", "read", "handled", "resolved"})
DIAGNOSTIC_CARD_STATUSES = CARD_STATUSES | {"archived"}
DIAGNOSTIC_EVENT_TYPES = frozenset({
    "plan_match", "plan_review", "position_risk", "portfolio_cash_low",
    "live_portfolio_cash_low", "live_trade_filled", "live_order_attention",
    "trade_review_ready", "live_broker_data_blocked", "weekly_reflection",
    "improvement_suggestion", "data_blocked", "proposal_pending",
    "market_move", "bot_decision", "live_bot_paused", "daily_report_ready",
    "periodic_report_ready", "watchlist_added", "analysis_ready",
    "strategy_next_step", "paper_next_step",
})
DIAGNOSTIC_SUBJECT_TYPES = frozenset({
    "setup", "strategy", "bot", "asset", "portfolio", "report", "trade",
})
EXACT_READ_RESULTS = Counter({
    ("read_active_setup", "completed", True): 3,
    ("read_asset_scores", "completed", True): 3,
    ("read_bot_status", "failed", False): 3,
    ("read_confirmed_lessons", "failed", False): 1,
    ("read_latest_report", "failed", False): 1,
    ("read_linked_bot", "failed", False): 1,
    ("read_linked_strategy", "failed", False): 3,
    ("read_market_snapshot", "completed", True): 1,
    ("read_portfolio", "completed", True): 6,
    ("read_profile", "completed", True): 2,
    ("read_review_history", "executing", None): 3,
})
EXACT_READ_SELECTORS = {
    "read_active_setup": ("quote_currency", "setup_id"),
    "read_asset_scores": ("asset", "quote_currency"),
    "read_bot_status": ("quote_currency", "setup_id"),
    "read_confirmed_lessons": ("asset",),
    "read_latest_report": ("asset", "quote_currency"),
    "read_linked_bot": ("quote_currency", "setup_id"),
    "read_linked_strategy": ("quote_currency", "setup_id"),
    "read_market_snapshot": ("asset", "quote_currency"),
    "read_portfolio": (),
    "read_profile": (),
    "read_review_history": ("asset", "quote_currency"),
}
READ_SCOPES = frozenset({
    "read_active_setup", "read_linked_strategy", "read_profile", "read_portfolio",
    "read_confirmed_lessons", "read_market_snapshot", "read_decision_history",
    "read_bot_status", "read_saved_setup_inventory",
})
READ_STATUSES = frozenset({"completed", "unavailable", "failed", "skipped"})


class CleanupFailure(RuntimeError):
    def __init__(self, stage: str, sqlstate: str | None = None):
        super().__init__("plan_feed_cleanup_failed")
        self.stage = stage if stage in {*DELETE_TABLES, "target", "user", "commit"} else "unknown"
        self.sqlstate_class = sqlstate[:2] if sqlstate and re.fullmatch(r"[0-9A-Z]{5}", sqlstate) else "unknown"


def _authorized(namespace: str, current_sha: str, *, cleanup: bool) -> int:
    match = re.fullmatch(r"qa-([1-9][0-9]{5,15})-([1-9][0-9]*)-([0-9a-f]{8})-([0-9a-f]{8})", namespace)
    owner = os.getenv("FINN_QA_USER_ID", "")
    if (not match or match.group(1) != RUN_ID or match.group(2) != ATTEMPT
            or match.group(3) != ORIGIN_SHA[:8]
            or hashlib.sha256(namespace.encode("ascii")).hexdigest() != NAMESPACE_DIGEST
            or not re.fullmatch(r"[0-9a-f]{40}", current_sha)
            or os.getenv("FINN_QA_ALLOW_PLAN_REVIEW_RECOVERY") != "1"
            or os.getenv("FINN_QA_ALLOW_FIXTURE_ACTIONS") != ("1" if cleanup else "0")
            or os.getenv("FINN_QA_ALLOW_FIXTURE_EXECUTION") == "1"
            or not owner.isdecimal() or int(owner) <= 0):
        raise RuntimeError("plan_feed_not_authorized")
    return int(owner)


def _turn_projection(row: tuple, cards: dict[str, tuple], calls: list[tuple],
                     contracts: dict[str, dict]) -> dict:
    run_id, status, error_code, response, context = row
    card = cards.get(str((context or {}).get("feed_item_id") or ""))
    quote, setup_id = card if card else (None, None)
    content = (response or {}).get("content") if isinstance(response, dict) else None
    if not isinstance(content, str):
        content = None
    scoped_calls = [call for call in calls if call[0] == run_id]
    plan_reads = [call for call in scoped_calls if call[1] == "read_active_setup"]
    pair_bound = bool(card and plan_reads and all(
        isinstance(call[3], dict)
        and call[2] == "completed" and call[4] is True
        and str(call[3].get("setup_id")) == str(setup_id)
        and call[3].get("quote_currency") == quote
        and ("_selected_feed_setup_id" not in call[3]
             or str(call[3]["_selected_feed_setup_id"]) == str(setup_id))
        for call in plan_reads
    ))
    state = contracts.get(run_id) or {}
    exchange = (state.get("responses_exchange") or state.get("responses_progress") or {})
    trace = exchange.get("tool_trace") or []
    read_scopes = []
    for item in trace if isinstance(trace, list) else []:
        if not isinstance(item, dict) or item.get("name") not in READ_TOOLS:
            continue
        results = (item.get("result") or {}).get("results") or []
        for result in results if isinstance(results, list) else []:
            if isinstance(result, dict) and result.get("scope") in READ_SCOPES:
                read_scopes.append({"scope": result["scope"],
                                    "status": result.get("status") if result.get("status")
                                    in READ_STATUSES else "other"})
    return {
        "pair": quote if quote in {"USDT", "EUR"} else "unbound",
        "selected_card_bound": card is not None,
        "status": status if status in TERMINAL_STATUSES else "nonterminal_or_other",
        "error_code": error_code if error_code in plan.coach_probe.SAFE_TURN_ERROR_CODES else (
            "other" if error_code else "none"),
        "run_returned": True,
        "response_present": isinstance(response, dict),
        "content_present": bool(content),
        "plan_read_pair_bound": pair_bound,
        "tool_reads": sorted({call[1] for call in scoped_calls
                              if call[1] in EXACT_READ_SELECTORS}),
        "read_scopes": [{"scope": scope, "status": read_status} for scope, read_status in
                        sorted({(item["scope"], item["status"]) for item in read_scopes})[:12]],
        "tool_statuses": sorted({call[2] if call[2] in TOOL_STATUSES else "other"
                                 for call in scoped_calls}),
        "opening_diagnostic": _opening_diagnostic(content),
        "answer_checks": (plan._answer_checks(content, quote) if content and quote else None),
    }


def _tool_call_bound(call: tuple, run_ids: set[str], child: int,
                     setup_id: int | None, market_id: int | None) -> bool:
    run_id, name, status, selector, success = call
    if (run_id not in run_ids or name not in READ_TOOLS or status != "completed"
            or success is not True or not isinstance(selector, dict)):
        return False
    if name == "get_active_plan_and_strategy" and not (
            selector.get("asset") == "BTC"
            and selector.get("quote_currency") == "USDT"
            and str(selector.get("setup_id")) == str(setup_id)
            and str(selector.get("_selected_feed_setup_id")) == str(setup_id)):
        return False
    for key, expected in (
        ("asset", "BTC"), ("symbol", "BTC"),
        ("quote_currency", "USDT"), ("pair", "BTC/USDT"),
        ("trading_pair", "BTC/USDT"), ("setup_id", setup_id),
        ("_selected_feed_setup_id", setup_id), ("market_id", market_id),
        ("user_id", child),
    ):
        if key in selector and str(selector[key]) != str(expected):
            return False
    return True


def _match_state(selector: object, key: str, expected: object) -> str:
    if not isinstance(selector, dict) or key not in selector:
        return "missing"
    return "match" if str(selector[key]) == str(expected) else "mismatch"


def _tool_diagnostic(call: tuple, run_ids: set[str], child: int,
                     setup_id: int | None, market_id: int | None) -> dict:
    run_id, name, status, selector, success = call
    return {
        "name": name if name in DIAGNOSTIC_READ_TOOLS else "other_or_action",
        "allowed_by_cleanup": name in EXACT_READ_SELECTORS,
        "run_bound": run_id in run_ids,
        "status": status if status in TOOL_STATUSES else "other",
        "success": "true" if success is True else "false" if success is False else "unknown",
        "selector": {key: _match_state(selector, key, expected) for key, expected in (
            ("asset", "BTC"), ("symbol", "BTC"), ("quote_currency", "USDT"),
            ("pair", "BTC/USDT"), ("trading_pair", "BTC/USDT"),
            ("setup_id", setup_id), ("_selected_feed_setup_id", setup_id),
            ("market_id", market_id), ("user_id", child),
        )},
    }


def _opening_diagnostic(content: str | None) -> dict:
    lines = (content or "").casefold().splitlines()[:5]
    old_terms = ("onvoldoende", "ontbreekt", "niet verifieerbaar", "niet betrouwbaar")
    status_pattern = re.compile(
        r"\b(?:onvoldoende|ontbreekt|niet verifieerbaar|niet betrouwbaar|"
        r"niet (?:te )?(?:beoordelen|toetsen|vaststellen)|"
        r"wacht(?:en)?\b[^.\n]{0,80}\b(?:score|scorerapport))\b"
    )
    first = lines[0][:220] if lines else ""
    first_status = next((index for index, line in enumerate(lines)
                         if status_pattern.search(line[:220])), None)
    return {
        "old_lexicon_first_line": any(term in first for term in old_terms),
        "alternative_status_first_line": bool(status_pattern.search(first))
            and not any(term in first for term in old_terms),
        "status_line": ("first" if first_status == 0 else "second" if first_status == 1
                        else "later" if first_status is not None else "none"),
    }


def _feed_diagnostic(row: tuple, btc: dict, eth_setup: int | None,
                     selected_card_ids: set[str]) -> dict:
    item_id, event_key, event_type, subject_type, subject_id, symbol, status, evidence = row
    relation = next((quote.lower() for quote in ("USDT", "EUR")
                     if quote in btc and str(btc[quote][0]) == str(subject_id)), None)
    if relation is None and str(subject_id) == str(eth_setup):
        relation = "eth_fixture"
    pair = (evidence or {}).get("trading_pair") if isinstance(evidence, dict) else None
    return {
        "selected_by_run": str(item_id) in selected_card_ids,
        "event_type": event_type if event_type in DIAGNOSTIC_EVENT_TYPES else "other",
        "subject_type": subject_type if subject_type in DIAGNOSTIC_SUBJECT_TYPES else "other",
        "subject_relation": relation or "other",
        "status": status if status in DIAGNOSTIC_CARD_STATUSES else "other",
        "symbol_category": "btc" if symbol == "BTC" else "eth" if symbol == "ETH" else "other",
        "event_key_matches_subject_plan": event_key == f"plan-review:{subject_id}",
        "evidence_pair": ("btc_usdt" if pair == "BTC/USDT" else
                          "btc_eur" if pair == "BTC/EUR" else "other_or_missing"),
        "evidence_setup_matches_subject": isinstance(evidence, dict)
            and str(evidence.get("setup_id")) == str(subject_id),
    }


def _exact_feed_shape(feeds: list[tuple], btc: dict, eth_setup: int | None,
                      selected_item_id: str, *,
                      eth_status: str | tuple[str, str] = "resolved") -> bool:
    eth_statuses = (eth_status,) if isinstance(eth_status, str) else eth_status
    if (eth_statuses not in (("resolved",), ("unread",),
                             ("resolved", "unread"))
            or len(feeds) != 3 + len(eth_statuses)
            or set(btc) != {"USDT", "EUR"} or eth_setup is None):
        return False
    expected = {
        ("plan_review", "USDT", "handled"): (btc["USDT"][0], "plan-review"),
        ("strategy_next_step", "USDT", "unread"): (
            btc["USDT"][0], "strategy-next-step"),
        ("strategy_next_step", "EUR", "unread"): (
            btc["EUR"][0], "strategy-next-step"),
    }
    expected.update({("plan_match", "ETH", status): (eth_setup, "plan-match")
                     for status in eth_statuses})
    found = set()
    item_ids = set()
    for item_id, key, kind, subject_type, subject_id, symbol, status, evidence in feeds:
        if not isinstance(evidence, dict) or subject_type != "setup":
            return False
        quote = next((name for name in ("USDT", "EUR")
                      if str(subject_id) == str(btc[name][0])), None)
        if quote is None and str(subject_id) == str(eth_setup):
            quote = "ETH"
        identity = (kind, quote, status)
        if identity not in expected or identity in found or str(item_id) in item_ids:
            return False
        setup_id, prefix = expected[identity]
        if (str(subject_id) != str(setup_id) or key != f"{prefix}:{setup_id}"
                or evidence.get("setup_id") != setup_id
                or symbol != ("ETH" if quote == "ETH" else "BTC")):
            return False
        if quote == "ETH":
            if (evidence.get("status") != "matches"
                    or evidence.get("match_status") != "matches"
                    or evidence.get("trading_pair") not in (None, "")):
                return False
        elif (evidence.get("trading_pair") != f"BTC/{quote}"
              or evidence.get("market_id") != btc[quote][3]):
            return False
        elif kind == "plan_review" and (
                evidence.get("status") != "measured_move"
                or evidence.get("plan_status") != "insufficient_data"
                or evidence.get("source_status") != "missing_scores"):
            return False
        elif kind == "strategy_next_step" and evidence.get("setup_name") != plan.NAMES[quote]:
            return False
        if (str(item_id) == selected_item_id) != (identity == ("plan_review", "USDT", "handled")):
            return False
        found.add(identity)
        item_ids.add(str(item_id))
    return found == set(expected)


def _aware(moment: object) -> bool:
    return isinstance(moment, datetime) and moment.tzinfo is not None


def _exact_tool_shape(calls: list[tuple], run: tuple | None, child: int,
                      setup_id: int | None, market_id: int | None,
                      dispatches: list[tuple], *,
                      read_results: Counter = EXACT_READ_RESULTS,
                      read_selectors: dict = EXACT_READ_SELECTORS) -> tuple[bool, bool, bool]:
    if (run is None or len(run) != 7 or len(calls) != sum(read_results.values())
            or Counter((call[1], call[2], call[4]) for call in calls)
            != read_results):
        return False, False, False
    run_id, status, error_code, response, _context, trace_id, finished_at = run
    quiescent = (len(dispatches) <= 1 and all(
        row[0] == "completed" and row[1] is None for row in dispatches))
    if (status != "completed" or error_code is not None
            or not isinstance(response, dict) or not trace_id
            or not _aware(finished_at) or not quiescent):
        return False, False, quiescent
    now = datetime.now(timezone.utc)
    # Three historical read-only calls never recorded completion; require a
    # terminal, aged run with no live dispatch before treating them as stale.
    stale = now - finished_at >= timedelta(hours=1)
    expected = {
        "asset": "BTC", "symbol": "BTC", "quote_currency": "USDT",
        "pair": "BTC/USDT", "trading_pair": "BTC/USDT",
        "setup_id": setup_id, "_selected_feed_setup_id": setup_id,
        "market_id": market_id, "user_id": child,
    }
    for call in calls:
        if len(call) != 9:
            return False, False, quiescent
        call_run, name, call_status, selector, _success, call_trace, operation_id, started, ended = call
        if (call_run != run_id or call_trace != trace_id or operation_id is not None
                or not isinstance(selector, dict) or not _aware(started)
                or started > finished_at
                or any(key in selector and str(selector[key]) != str(value)
                       for key, value in expected.items())
                or any(key not in selector for key in read_selectors[name])):
            return False, False, quiescent
        if call_status == "executing":
            stale = stale and name == "read_review_history" and ended is None
        elif not _aware(ended) or ended < started or ended > finished_at:
            return False, False, quiescent
    return stale, stale, quiescent


def _target(conn, namespace: str, bound: int, *, lock: bool,
            origin_sha: str = ORIGIN_SHA,
            eth_feed_status: str | tuple[str, str] = "resolved",
            read_results: Counter = EXACT_READ_RESULTS,
            read_selectors: dict = EXACT_READ_SELECTORS) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT role,is_active,ai_preferences FROM users WHERE id=%s", (bound,))
        owner = cur.fetchone()
        if (not owner or owner[0] != "user" or owner[1] is not True
                or (owner[2] or {}).get("qa_fixture") != fixture.QA_OWNER_MARKER):
            raise RuntimeError("plan_feed_fixture_unsafe")
        cur.execute("""SELECT id,email,role,is_active,ai_preferences FROM users
                       WHERE ai_preferences->>'qa_namespace'=%s OR email=%s"""
                    + (" FOR UPDATE" if lock else ""),
                    (namespace, f"score2-stale-{namespace}@tradamind.example"))
        users = cur.fetchall()
        if not users:
            return {"fixture_state": "NO_RETAINED_FIXTURE", "safe_to_cleanup": False,
                    "turns": [], "run_count": 0, "financial_rows_present": False}
        if len(users) != 1:
            return {"fixture_state": "RETAINED_UNVERIFIED", "safe_to_cleanup": False,
                    "turns": [], "run_count": 0, "financial_rows_present": None}
        child, email, role, active, prefs = users[0]
        marker_ok = (
            email == f"score2-stale-{namespace}@tradamind.example"
            and role == "user" and active is False
            and (prefs or {}).get("qa_fixture") == fixture.FIXTURE_MARKER
            and (prefs or {}).get("qa_namespace") == namespace
            and (prefs or {}).get("qa_plan_feed_child") == plan.MARKER
            and (prefs or {}).get("qa_bound_owner") == bound
            and (prefs or {}).get("qa_release_sha") == origin_sha
        )
        if not marker_ok:
            return {"fixture_state": "RETAINED_UNVERIFIED", "safe_to_cleanup": False,
                    "turns": [], "run_count": 0, "financial_rows_present": None,
                    "marker_bound": False}
        cur.execute("""SELECT s.id,s.name,s.symbol,s.market_id,m.quote_currency,m.venue,m.is_active
                       FROM setups s LEFT JOIN trading_markets m ON m.id=s.market_id
                       WHERE s.user_id=%s""", (child,))
        setups = cur.fetchall()
        btc = {row[4]: row for row in setups if row[2] == "BTC" and row[4] in {"USDT", "EUR"}}
        setup_ok = (len(setups) == 3 and len(btc) == 2
                    and all(btc[quote][1:] == (plan.NAMES[quote], "BTC", btc[quote][3],
                                                  quote, "BINANCE", True)
                            for quote in ("USDT", "EUR"))
                    and len([row for row in setups if row[1:] == (namespace, "ETH", None,
                                                                   None, None, None)]) == 1)
        cur.execute("SELECT id,setup_id,symbol,market_id FROM strategies WHERE user_id=%s", (child,))
        strategies = cur.fetchall()
        eth_setup = next((row[0] for row in setups if row[2] == "ETH"), None)
        strategy_ok = (len(strategies) == 1 and strategies[0][1:] == (eth_setup, "ETH", None))
        cur.execute("""SELECT id,strategy_id,symbol,is_active,is_live,mode
                       FROM bot_configs WHERE user_id=%s""", (child,))
        bots = cur.fetchall()
        bot_ok = (len(bots) == 1 and len(strategies) == 1
                  and bots[0][1:] == (strategies[0][0], "ETH", False, False, "manual"))
        cur.execute("""SELECT id,event_key,event_type,subject_type,subject_id,symbol,status,evidence
                       FROM finn_coach_feed_items WHERE user_id=%s""", (child,))
        feeds = cur.fetchall()
        cards = {}
        card_ok = len(feeds) == 1 and setup_ok
        card_mismatches = set()
        if len(feeds) != 1:
            card_mismatches.add("card_count")
        for row in feeds:
            item_id, event_key, event_type, subject_type, subject_id, symbol, status, evidence = row
            matching = next((quote for quote in ("USDT", "EUR")
                             if setup_ok and str(btc[quote][0]) == str(subject_id)), None)
            if not matching:
                card_mismatches.add("subject_setup")
            duplicate_pair = matching in {value[0] for value in cards.values()}
            if duplicate_pair:
                card_mismatches.add("duplicate_pair")
            if not matching or duplicate_pair:
                card_ok = False
                continue
            cards[str(item_id)] = (matching, btc[matching][0])
            checks = {
                "event_key": event_key == f"plan-review:{btc[matching][0]}",
                "event_type": event_type == "plan_review",
                "subject_type": subject_type == "setup",
                "symbol": symbol == "BTC",
                "status": status in CARD_STATUSES,
                "evidence_type": isinstance(evidence, dict),
                "evidence_setup": isinstance(evidence, dict)
                    and evidence.get("setup_id") == btc[matching][0],
                "evidence_market": isinstance(evidence, dict)
                    and evidence.get("market_id") == btc[matching][3],
                "evidence_pair": isinstance(evidence, dict)
                    and evidence.get("trading_pair") == f"BTC/{matching}",
            }
            card_mismatches.update(key for key, passed in checks.items() if not passed)
            card_ok = card_ok and (
                all(checks.values())
            )
        card_ok = card_ok and {quote for quote, _ in cards.values()} == {"USDT"}
        if {quote for quote, _ in cards.values()} != {"USDT"}:
            card_mismatches.add("selected_pair")
        cur.execute("""SELECT id,status,error_code,response_json,client_context_json,trace_id,completed_at
                       FROM finn_v2_runs WHERE user_id=%s ORDER BY created_at,id""", (child,))
        runs = cur.fetchall()
        selected_item_id = str((runs[0][4] or {}).get("feed_item_id") or "") if len(runs) == 1 else ""
        exact_card_ok = setup_ok and _exact_feed_shape(
            feeds, btc, eth_setup, selected_item_id, eth_status=eth_feed_status)
        selected_card_ids = {str((row[4] or {}).get("feed_item_id") or "") for row in runs}
        feed_diagnostics = [_feed_diagnostic(row, btc if setup_ok else {},
                                             eth_setup, selected_card_ids)
                            for row in sorted(feeds, key=lambda row:
                                              str(row[0]) not in selected_card_ids)[:16]]
        cur.execute("""SELECT run_id,tool_name,status,selector_json,success,
                              trace_id,operation_id,started_at,completed_at
                       FROM finn_v2_tool_calls WHERE user_id=%s""", (child,))
        calls = cur.fetchall()
        unexpected_tool_call = any(call[1] not in EXACT_READ_SELECTORS for call in calls)
        run_ids = {row[0] for row in runs}
        expected_setup = btc["USDT"][0] if setup_ok else None
        expected_market = btc["USDT"][3] if setup_ok else None
        diagnostic_calls = sorted(calls, key=lambda call: (
            call[1] in EXACT_READ_SELECTORS,
            _tool_call_bound(call[:5], run_ids, child, expected_setup, expected_market),
        ))
        tool_diagnostics = [_tool_diagnostic(call[:5], run_ids, child,
                                            expected_setup, expected_market)
                            for call in diagnostic_calls[:64]]
        tool_call_binding_ok = all(_tool_call_bound(
            call[:5], run_ids, child, expected_setup, expected_market) for call in calls)
        cur.execute("""SELECT d.status,d.lease_expires_at FROM finn_v2_run_dispatches d
                       JOIN finn_v2_runs r ON r.id=d.run_id WHERE r.user_id=%s""", (child,))
        dispatches = cur.fetchall()
        exact_tool_ok, stale_read_quiescent, dispatch_quiescent = _exact_tool_shape(
            calls, runs[0] if len(runs) == 1 else None, child,
            expected_setup, expected_market, dispatches,
            read_results=read_results, read_selectors=read_selectors)
        cur.execute("""SELECT run_id,state_json FROM finn_v2_runtime_contracts
                       WHERE user_id=%s""", (child,))
        contracts = {run_id: state for run_id, state in cur.fetchall()}
        turns = [_turn_projection(row[:5], cards, calls, contracts) for row in runs[:3]]
        plan_read_verified = bool(turns) and any(
            turn["plan_read_pair_bound"] for turn in turns
        )
        run_scope_ok = (len(runs) <= 1
                        and all((row[4] or {}).get("surface") == "qa_coach_feed"
                                and str((row[4] or {}).get("feed_item_id") or "") in cards
                                and row[1] in TERMINAL_STATUSES for row in runs))
        financial = {}
        for table in FINANCIAL_TABLES:
            cur.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=%s", (child,))
            financial[table] = int(cur.fetchone()[0])
        cur.execute("""SELECT cash_eur,position_qty,invested_eur FROM bot_portfolios
                       WHERE user_id=%s""", (child,))
        portfolios = cur.fetchall()
        portfolio_ok = (len(portfolios) == 1 and float(portfolios[0][0] or 0) == 100
                        and float(portfolios[0][1] or 0) == 0
                        and float(portfolios[0][2] or 0) == 0)
        safe = (marker_ok and setup_ok and strategy_ok and bot_ok and exact_card_ok
                and run_scope_ok and not unexpected_tool_call and exact_tool_ok
                and stale_read_quiescent and dispatch_quiescent
                and not any(financial.values()) and portfolio_ok)
        return {"fixture_state": "QUARANTINED_INACTIVE" if safe else "RETAINED_UNVERIFIED",
                "safe_to_cleanup": safe, "child": child,
                "bot": bots[0][0] if bot_ok else None,
                "marker_bound": marker_ok, "setup_shape_ok": setup_ok,
                "card_shape_ok": exact_card_ok, "owner_scope_ok": run_scope_ok,
                "legacy_card_shape_ok": card_ok,
                "legacy_card_mismatch_fields": sorted(card_mismatches),
                "exact_tool_shape_ok": exact_tool_ok,
                "stale_read_quiescent": stale_read_quiescent,
                "dispatch_quiescent": dispatch_quiescent,
                "feed_row_count": min(len(feeds), 17),
                "feed_diagnostics_truncated": len(feeds) > 16,
                "feed_diagnostics": feed_diagnostics,
                "tool_call_count": min(len(calls), 65),
                "tool_diagnostics_truncated": len(calls) > 64,
                "tool_diagnostics": tool_diagnostics,
                "terminal_turns": all(row[1] in TERMINAL_STATUSES for row in runs),
                "run_count": min(len(runs), 4), "turns": turns,
                "unexpected_tool_call_present": unexpected_tool_call,
                "tool_call_binding_ok": tool_call_binding_ok,
                "plan_read_verified": plan_read_verified,
                "financial_rows_present": any(financial.values()),
                "inactive_portfolio_empty": portfolio_ok}


def audit_fixture(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha, cleanup=False)
    conn = fixture._connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
        target = _target(conn, namespace, bound, lock=False)
        return {key: value for key, value in target.items() if key not in {"child", "bot"}}
    finally:
        conn.rollback()
        conn.close()


def cleanup_fixture(namespace: str, release_sha: str) -> dict:
    bound = _authorized(namespace, release_sha, cleanup=True)
    conn = fixture._connection()
    stage = "target"
    try:
        target = _target(conn, namespace, bound, lock=True)
        if not target["safe_to_cleanup"]:
            conn.rollback()
            return {"result": "FAIL", "fixture_state": target["fixture_state"],
                    "safe_to_cleanup": False}
        child = target["child"]
        with conn.cursor() as cur:
            for table in DELETE_TABLES:
                stage = table
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    cur.execute(f"DELETE FROM {table} WHERE user_id=%s", (child,))
            stage = "user"
            cur.execute("DELETE FROM users WHERE id=%s AND is_active=FALSE", (child,))
            if cur.rowcount != 1:
                raise RuntimeError("plan_feed_cleanup_failed")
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
        failure = CleanupFailure(stage, getattr(error, "sqlstate", None) or
                                 getattr(error, "pgcode", None))
        return {"result": "FAIL", "fixture_state": "RETAINED_UNVERIFIED",
                "cleanup_stage": failure.stage, "sqlstate_class": failure.sqlstate_class}
    finally:
        conn.close()
