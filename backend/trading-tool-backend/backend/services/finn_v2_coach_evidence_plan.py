"""Source and answer coverage for a named, read-only coach question.

The plan identifies requested source domains; it never chooses an action or
substitutes user-stated values for owner-scoped reads.
"""

from __future__ import annotations

import re
import math
from dataclasses import dataclass
from typing import Any, Mapping

from backend.services.finn_v2_paper_position_answer import asks_about_bot_decision
from backend.services.finn_v2_coach_source_fallback import asks_about_bot_plan_lineage, asks_about_bot_status


@dataclass(frozen=True)
class CoachEvidencePlan:
    topics: tuple[str, ...]
    read_tools: tuple[str, ...]
    decision_required: bool = False
    next_step_required: bool = False
    personal_plan_advice: bool = False


_TOPICS = (
    ("setup", r"\b(?:setup|plan|strategie|strategy|weging|voorwaarden|scoreband)\b",
     ("read_active_setup", "read_linked_strategy")),
    ("score", r"\b(?:score\w*|benchmark\w*|indicator\w*)\b",
     ("read_asset_scores",)),
    ("bot", r"\b(?:bot\w*|automatisering|automation)\b",
     ("read_bot_status", "read_review_history")),
    ("report", r"\b(?:dagrapport|ochtendrapport|rapport|report)\b",
     ("read_latest_report",)),
    ("quote", r"\b(?:koers\w*|prijs\w*|quote)\b",
     ("read_market_snapshot",)),
    ("portfolio", r"\b(?:positie\w*|portefeuille|portfolio|kas|cash|saldo)\b",
     ("read_portfolio",)),
)

_ANSWER_CUES = {
    "setup": r"\b(?:setup|plan|strategie|band|weging|voorwaard\w*)\b",
    "score": r"\b(?:\w*score\w*|benchmark\w*|indicator\w*)\b",
    "bot": r"\b(?:bot\w*|automatisering|voorstel|besluit|beslissing)\b",
    "report": r"\b(?:rapport|momentopname)\b",
    "quote": r"\b(?:koers\w*|prijs\w*|quote)\b",
    "portfolio": r"\b(?:positie\w*|portefeuille|portfolio|kas|cash|saldo)\b",
}


_PERSONAL_PLAN_ADVICE = re.compile(
    r"\b(?:wat\s+(?:vind|denk|raad)\s+(?:je|jij)|"
    r"wat\s+(?:moet|kan|zou)\s+ik|welke\s+(?:volgende\s+)?stap|"
    r"hoe\s+(?:kan|zou)\s+ik|hoe\s+kijk\s+je|"
    r"past\s+(?:dit|mijn)|verstandig|raadzaam|"
    r"beoordeel\w*|verbeter\w*|adviseer\w*|advies|"
    r"what\s+should\s+i|what\s+do\s+you\s+think|"
    r"was\s+h[aä]ltst\s+du|recommend\w*|improv\w*)\b", re.I,
)

_NARROW_PLAN_CHECK_QUESTION = re.compile(
    r"wat kan ik (?:nu )?(?:concreet )?(?:"
    r"controleren (?:bij|in|voor) mijn (?:opgeslagen )?[\w/-]+-?(?:plan|setup)|"
    r"(?:bij|in|voor) mijn (?:opgeslagen )?[\w/-]+-?(?:plan|setup)"
    r"(?: en strategie)? controleren"
    r")\?\s*(?:houd rekening met mijn risicostijl\.\s*)?(?:lees alleen\.)?",
    re.I,
)


def personal_plan_advice_request(message: str, *, named_asset_count: int, read_only: bool) -> bool:
    """One read-only personal plan route, independent of the asset class."""
    return bool(
        read_only and named_asset_count == 1
        and re.search(r"\b(?:mijn|mij|ik|me|my|our|ons|onze|mein\w*)\b", message, re.I)
        and re.search(r"\b(?:setup|plan|strategie|strategy)\b", message, re.I)
        and _PERSONAL_PLAN_ADVICE.search(message)
        and len(set(re.findall(r"\b[A-Z]{2,10}/(?:EUR|USDT)\b", message, re.I))) <= 1
    )


def coach_evidence_plan(message: str, *, named_asset_count: int, read_only: bool) -> CoachEvidencePlan | None:
    """Require a source bundle only for one explicitly named personal asset."""
    if not read_only or named_asset_count != 1 or not re.search(
        r"\b(?:mijn|mij|ik|me|my|our|ons|onze|mein\w*)\b", message, re.I,
    ):
        return None
    if len(set(re.findall(r"\b[A-Z]{2,10}/(?:EUR|USDT)\b", message, re.I))) > 1:
        return None
    chosen = [(name, tools) for name, pattern, tools in _TOPICS
              if re.search(pattern, message, re.I)]
    personal_plan_advice = personal_plan_advice_request(
        message, named_asset_count=named_asset_count, read_only=read_only,
    ) and not asks_about_bot_plan_lineage(message)
    if len(chosen) < 2 and not personal_plan_advice:
        return None
    topics = tuple(name for name, _ in chosen)
    reads = tuple(dict.fromkeys(tool for _, tools in chosen for tool in tools))
    if personal_plan_advice:
        # A plan recommendation depends on the exact saved plan and current
        # market. Account-wide profile, exposure and confirmed lessons are
        # added by the shared personal-context path, with their own selectors.
        reads = tuple(dict.fromkeys((
            *reads, "read_active_asset", "read_active_setup", "read_linked_strategy",
            "read_asset_scores", "read_market_snapshot", "read_linked_bot",
            "read_bot_status",
        )))
    pure_bot_lineage = (set(topics) == {"setup", "bot"}
                        and asks_about_bot_plan_lineage(message)
                        and not asks_about_bot_decision(message)
                        and not re.search(r"\b(?:profiel|traderstijl)\b", message, re.I)
                        and not asks_about_bot_status(message))
    if pure_bot_lineage:
        # This owner's portfolio bot row already contains its exact setup and
        # strategy parents. A separate latest-setup read can refer to another
        # plan for the same asset.
        reads = ("read_portfolio",)
    elif set(topics) == {"setup", "bot"} and asks_about_bot_plan_lineage(message) and asks_about_bot_status(message):
        # The owner-bound portfolio bot row carries both parents and its
        # operational status, with a common retrieval moment.
        reads = ("read_portfolio",)
    elif "bot" in topics and asks_about_bot_decision(message):
        # The portfolio bot list supplies the owner-bound bot ID and its
        # strategy/setup parents. An asset's most recent setup may belong to
        # a different bot, even when both use the same symbol.
        reads = tuple(dict.fromkeys((*reads, "read_portfolio")))
    return CoachEvidencePlan(
        topics=topics, read_tools=reads,
        decision_required="bot" in topics and bool(re.search(
            r"\b(?:besliss\w*|beoordel\w*|check\w*|blokkeer\w*|(?:bot)?reden\w*|waarom)\b",
            message, re.I,
        )),
        next_step_required=personal_plan_advice or bool(re.search(
            r"\b(?:wat\s+(?:doe|moet|kan)\s+ik|vervolgstap|bij\s+(?:de\s+)?beursopening|"
            r"wat\s+nu|should\s+i\s+do|next\s+step)\b", message, re.I,
        )),
        personal_plan_advice=personal_plan_advice,
    )


def coach_answer_gap(plan: CoachEvidencePlan, answer: str) -> str | None:
    """Detect an omitted requested domain, including an explicit unavailable one."""
    for topic in plan.topics:
        if not re.search(_ANSWER_CUES[topic], answer, re.I):
            return f"coach_topic_missing:{topic}"
    if plan.decision_required and re.search(
        r"\b(?:reden|omdat|wegens|vanwege|door|geblokkeer\w*|blokkeer\w*)\b", answer, re.I,
    ) is None:
        return "coach_bot_decision_missing"
    if plan.next_step_required and not plan.personal_plan_advice and re.search(
        r"\b(?:controleer|wacht|bekijk|herbeoordeel|verander|pas\s+aan|"
        r"vergelijk|toets|bepaal|kies|ga\s+na|"
        r"doe|volgende\s+stap|bij\s+(?:de\s+)?beursopening|"
        r"check|wait|review|next\s+step)\b", answer, re.I,
    ) is None:
        return "coach_next_step_missing"
    if plan.personal_plan_advice and re.search(
        r"\b(?:controleer|bekijk|vergelijk|toets|herbeoordeel|bepaal|kies|ga\s+na|"
        r"wacht\s+(?:op|tot|met)|pas\s+aan|check|review|compare|choose|"
        r"wait\s+(?:for|until)|pr[uü]f\w*|warte\s+auf)\b"
        r"[^.!?\n]{0,110}\b(?:score\w*|benchmark\w*|voorwaard\w*|regel\w*|"
        r"niveau\w*|band\w*|positie\w*|risico\w*|strategie\w*|setup\w*|"
        r"koers\w*|bron\w*|horizon\w*|doel\w*|budget\w*|markt\w*|"
        r"condition\w*|rule\w*|level\w*|position\w*|risk\w*|strategy\w*|"
        r"price\w*|source\w*|goal\w*|market\w*|beding\w*|kurs\w*)\b",
        answer, re.I,
    ) is None:
        return "coach_plan_check_missing"
    return None


def complete_verified_plan_check(
    plan: CoachEvidencePlan, answer: str, *,
    contract: Mapping[str, Any], tool_trace: tuple[dict[str, Any], ...], locale: str,
) -> str:
    """Use a factual short answer if the model omitted the requested plan check.

    Replacing the whole answer avoids appending a correct fact to a conflicting
    model claim. Only the single owner-bound setup and exact score source qualify.
    """
    if (not plan.personal_plan_advice
            or set(plan.topics) - {"setup", "score"}
            or coach_answer_gap(plan, answer) != "coach_plan_check_missing"):
        return answer
    targets = contract.get("targets") or ()
    if len(targets) != 1 or not isinstance(targets[0], dict):
        return answer
    setup_id = targets[0].get("setup_id")
    raw_name = targets[0].get("name")
    if type(setup_id) is not int or not isinstance(raw_name, str):
        return answer
    name = re.sub(r"[\x00-\x1f\x7f]+", " ", raw_name).strip()
    if not name or name != raw_name.strip():
        return answer
    setups = [item["data"] for call in tool_trace
              for item in (call.get("result") or {}).get("results") or []
              if isinstance(item, dict) and item.get("scope") == "read_active_setup"
              and item.get("status") == "completed" and isinstance(item.get("data"), dict)
              and item["data"].get("setup_id") == setup_id]
    if not setups or any(row != setups[0] for row in setups[1:]):
        return answer
    setup = setups[0]
    question = str(contract.get("question") or "")
    if not _NARROW_PLAN_CHECK_QUESTION.fullmatch(question.strip()):
        # A broader personal-context answer can contain exposure, lessons or
        # profile facts this narrow renderer cannot reconstruct safely.
        return answer
    symbol = str(setup.get("symbol") or "").upper()
    quote = str(setup.get("quote_currency") or "").upper()
    pair = str(setup.get("trading_pair") or setup.get("pair") or "").upper()
    if not pair and symbol and quote:
        pair = f"{symbol}/{quote}"
    if not symbol or not quote or pair != f"{symbol}/{quote}":
        return answer
    setup_market_id = setup.get("market_id")
    asset_rows = [item["data"] for call in tool_trace
                  for item in (call.get("result") or {}).get("results") or []
                  if isinstance(item, dict) and item.get("scope") == "read_active_asset"
                  and item.get("status") == "completed" and isinstance(item.get("data"), dict)
                  and str(item["data"].get("symbol") or "").upper() == symbol]
    if not asset_rows or any(row != asset_rows[0] for row in asset_rows[1:]):
        return answer
    asset_class = str(asset_rows[0].get("asset_class") or "").lower()
    if asset_class not in {"crypto", "stock", "etf"}:
        return answer
    market_bound = asset_class == "crypto"
    if market_bound and (type(setup_market_id) is not int or setup_market_id <= 0
                         or asset_rows[0].get("market_id") != setup_market_id
                         or str(asset_rows[0].get("pair") or "").upper() != pair):
        return answer
    if not market_bound and (setup_market_id is not None
                             or str(asset_rows[0].get("quote_currency") or "").upper() != quote):
        return answer
    scores = set()
    for call in tool_trace:
        selector_quote = str((call.get("inputs") or {}).get("quote_currency") or "").upper()
        for item in (call.get("result") or {}).get("results") or []:
            if (not isinstance(item, dict) or item.get("scope") != "read_asset_scores"
                    or item.get("status") != "completed" or not isinstance(item.get("data"), dict)):
                continue
            data = item["data"]
            typed_pair = str(data.get("pair") or data.get("trading_pair") or "").upper()
            typed_quote = str(data.get("quote_currency") or "").upper()
            score_market_id = data.get("market_id")
            if (str(data.get("symbol") or "").upper() != symbol
                    or selector_quote and selector_quote != quote
                    or typed_pair and typed_pair != pair
                    or typed_quote and typed_quote != quote
                    or market_bound and (score_market_id != setup_market_id
                                           or typed_pair != pair or typed_quote != quote)
                    or not market_bound and score_market_id is not None
                    or data.get("source_status") != "available"
                    or not (item.get("as_of") or data.get("as_of"))):
                continue
            value = data.get("benchmark_score")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                scores.add((float(value), str(item.get("as_of") or data.get("as_of"))))
    language = str(locale or "nl").split("-", 1)[0].lower()
    language = language if language in {"nl", "en", "de"} else "nl"
    risk_rows = [item["data"] for call in tool_trace
                 for item in (call.get("result") or {}).get("results") or []
                 if isinstance(item, dict) and item.get("scope") == "read_profile"
                 and item.get("status") == "completed" and isinstance(item.get("data"), dict)
                 and item["data"].get("has_profile") is True]
    raw_risks = ((risk_rows[0].get("trader_profile") or {}).get("risk_profiles")
                 if len(risk_rows) == 1 else None)
    risk_styles = (raw_risks if isinstance(raw_risks, list) and raw_risks
                   and all(isinstance(value, str) for value in raw_risks) else [])
    risk_labels = {
        "conservative": {"nl": "voorzichtig", "en": "conservative", "de": "vorsichtig"},
        "balanced": {"nl": "gebalanceerd", "en": "balanced", "de": "ausgewogen"},
        "aggressive": {"nl": "offensief", "en": "aggressive", "de": "offensiv"},
    }
    risk_requested = bool(re.search(r"\b(?:risicostijl|risk\s+style|risikostil)\b", question, re.I))
    if risk_requested and (not risk_styles or any(value not in risk_labels for value in risk_styles)):
        return answer
    profile_sentence = (
        {
            "nl": f"Je opgeslagen risicoprofiel noemt {', '.join(risk_labels[value]['nl'] for value in risk_styles)}.",
            "en": f"Your saved risk profile includes {', '.join(risk_labels[value]['en'] for value in risk_styles)}.",
            "de": f"Dein gespeichertes Risikoprofil nennt {', '.join(risk_labels[value]['de'] for value in risk_styles)}.",
        }[language] if risk_styles and all(value in risk_labels for value in risk_styles) else ""
    )
    strategy_requested = bool(re.search(r"\b(?:strateg\w*|strategy|strategie)\b", question, re.I))
    strategies = [item["data"] for call in tool_trace
                  for item in (call.get("result") or {}).get("results") or []
                  if isinstance(item, dict) and item.get("scope") == "read_linked_strategy"
                  and item.get("status") == "completed" and isinstance(item.get("data"), dict)
                  and item["data"].get("setup_id") == setup_id]
    if strategy_requested and (not strategies or any(row != strategies[0] for row in strategies[1:])):
        return answer
    strategy_name = str(strategies[0].get("name") or "").strip() if strategies else ""
    if strategy_requested and (not strategy_name or re.search(r"[\x00-\x1f\x7f]", strategy_name)):
        return answer
    strategy_sentence = (
        {"nl": f"Gekoppelde strategie: {strategy_name}.",
         "en": f"Linked strategy: {strategy_name}.",
         "de": f"Verknüpfte Strategie: {strategy_name}."}[language]
        if strategy_requested else ""
    )
    context = " ".join(part for part in (profile_sentence, strategy_sentence) if part)
    if len(scores) != 1:
        missing = {
            "nl": f"Voor je opgeslagen setup {name} ({pair}) kan ik de score nu niet aan dit handelspaar koppelen. Controleer eerst of de benchmark voor {pair} beschikbaar is.",
            "en": f"For your saved setup {name} ({pair}), I cannot verify a score for this market now. Check whether the benchmark for {pair} is available.",
            "de": f"Für dein gespeichertes Setup {name} ({pair}) kann ich derzeit keinen Score für diesen Markt bestätigen. Prüfe zuerst, ob die Benchmark für {pair} verfügbar ist.",
        }[language]
        return " ".join(part for part in (missing, context) if part)
    score = next(iter(scores))[0]
    lower = setup.get("min_benchmark_score")
    upper = setup.get("max_benchmark_score")
    if (not isinstance(lower, (int, float)) or isinstance(lower, bool) or not math.isfinite(lower)
            or upper is not None and (not isinstance(upper, (int, float))
                                      or isinstance(upper, bool) or not math.isfinite(upper))):
        return answer
    lower = float(lower)
    upper = float(upper) if upper is not None else None
    if score < lower:
        conclusion = {
            "nl": f"Dat ligt onder je opgeslagen ondergrens van {lower:g}. Controleer bij de volgende scoremeting of die grens is bereikt.",
            "en": f"That is below your saved lower bound of {lower:g}. Check at the next score update whether it has been reached.",
            "de": f"Das liegt unter deiner gespeicherten Untergrenze von {lower:g}. Prüfe beim nächsten Score-Update, ob diese Grenze erreicht ist.",
        }
    elif upper is not None and score > upper:
        conclusion = {
            "nl": f"Dat ligt boven je opgeslagen bovengrens van {upper:g}. Controleer bij de volgende scoremeting of de score weer binnen de band valt.",
            "en": f"That is above your saved upper bound of {upper:g}. Check at the next score update whether it returns to the band.",
            "de": f"Das liegt über deiner gespeicherten Obergrenze von {upper:g}. Prüfe beim nächsten Score-Update, ob der Wert wieder im Bereich liegt.",
        }
    else:
        conclusion = {
            "nl": "Dat voldoet aan de opgeslagen scoregrens. Controleer bij de volgende scoremeting of dit nog zo is.",
            "en": "That meets the saved score condition. Check at the next score update whether it still does.",
            "de": "Das erfüllt die gespeicherte Score-Bedingung. Prüfe beim nächsten Score-Update, ob das weiterhin gilt.",
        }
    opening = {
        "nl": f"Voor je opgeslagen setup {name} ({pair}) is de laatst beschikbare benchmarkscore {score:g}.",
        "en": f"For your saved setup {name} ({pair}), the latest available benchmark score is {score:g}.",
        "de": f"Für dein gespeichertes Setup {name} ({pair}) liegt der zuletzt verfügbare Benchmark-Score bei {score:g}.",
    }
    return " ".join(part for part in (opening[language], context, conclusion[language]) if part)
