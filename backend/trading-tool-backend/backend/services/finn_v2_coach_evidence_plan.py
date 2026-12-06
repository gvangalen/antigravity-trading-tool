"""Source and answer coverage for a named, read-only coach question.

The plan identifies requested source domains; it never chooses an action or
substitutes user-stated values for owner-scoped reads.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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
            *reads, "read_active_setup", "read_linked_strategy",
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
