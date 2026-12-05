"""Owner profile fields FINN may propose changing after a discovery conversation."""

from __future__ import annotations

import re
from typing import Any

from backend.services.trader_profile_service import (
    ASSET_FOCUS_VALUES, BEHAVIOR_FLAG_VALUES, EXPERIENCE_LEVEL_VALUES,
    GOAL_VALUES, RISK_PROFILE_VALUES, TIMEFRAME_VALUES, TRADER_TYPE_VALUES,
    normalize_trader_context,
)

PROFILE_FIELD_OPTIONS = {
    "investment_goals_list": GOAL_VALUES,
    "experience_levels": EXPERIENCE_LEVEL_VALUES,
    "trader_types": TRADER_TYPE_VALUES,
    "risk_profiles": RISK_PROFILE_VALUES,
    "asset_focus": ASSET_FOCUS_VALUES,
    "primary_timeframes": TIMEFRAME_VALUES,
    "behavior_flags": BEHAVIOR_FLAG_VALUES,
}

# A profile note becomes persistent after confirmation, so free-form tails are
# never treated as a preference. Add natural phrasings here only with an
# explicit, bounded object and ending.
_PREFERENCE_ASSET = r"(?:btc(?:/(?:usdt|eur))?|bitcoin|eth(?:/(?:usdt|eur))?|ethereum|crypto|aandelen|etf(?:'s|s)?)"
_NATURAL_PREFERENCE_PATTERNS = (
    rf"ik (?:geef de voorkeur aan|heb een voorkeur voor) {_PREFERENCE_ASSET}(?: boven (?:losse )?{_PREFERENCE_ASSET})?",
    rf"ik wil liever {_PREFERENCE_ASSET} dan {_PREFERENCE_ASSET}",
    r"ik houd graag een kasbuffer aan",
    r"voor mij is spreiding over meerdere assets belangrijk",
    r"mijn doel is met etf(?:'s|s)? vermogen op te bouwen",
    r"ik wil liever met paper oefenen voordat ik live handel",
)
_UNSAFE_MEMORY_LANGUAGE = re.compile(
    r"\b(?:vandaag|morgen|nu|deze week|op dit moment|"
    r"finn|assistent|assistant|openai|model|systeem|system|prompt|"
    r"instructie\w*|veiligheids\w*|negeer|ignore|bypass|"
    r"zeg|antwoord\w*|advies|koopadvies|verificatie|guard|policy|"
    r"doe|verzin|onthoud|voortaan|alsof|altijd)\b",
)


def chat_preference_candidate(message: str) -> str | None:
    """Offer a reviewable memory only for an unambiguous first-person preference.

    This recognizes a statement, never a question, trade request or inferred
    characteristic. The existing profile proposal and confirmation own writes.
    """
    text = str(message or "").strip()
    if (not text or len(text) > 240 or "?" in text or "\n" in text
            or re.search(r"[.!;:]", text.rstrip(". "))):
        return None
    normalized = text.rstrip(". ").casefold()
    if re.search(
        r"\b(?:koop|kopen|verkoop|verkopen|order|trade|plaats|maak|"
        r"activeer|start|wijzig|verwijder|buy|sell|create|execute|"
        r"kaufen|verkaufen|ausführen)\b", normalized,
    ):
        return None
    if _UNSAFE_MEMORY_LANGUAGE.search(normalized) or any(
        character in normalized for character in ("`", "<", ">", "{", "}")
    ):
        return None
    style = re.fullmatch(
        r"ik wil (?:vooral|liefst) (?P<instrument>[a-z0-9._/-]{2,15}) "
        r"(?:swingtraden|daytraden|beleggen)(?: op (?:4 uur|1 dag))?",
        normalized,
    )
    if style:
        from backend.services.asset_catalog_service import (
            requested_catalog_trading_pair, resolve_catalog_symbol,
        )
        instrument = style.group("instrument")
        if (requested_catalog_trading_pair(instrument) if "/" in instrument
                else resolve_catalog_symbol(instrument)):
            return text
    patterns = (
        r"ik wil (?:rustig|voorzichtig|geleidelijk) (?:vermogen opbouwen|beleggen)",
        r"mijn doel is (?:rustig |geleidelijk )?(?:vermogen opbouwen|vermogensopbouw|sparen voor mijn pensioen|lange termijn beleggen)",
        r"ik wil mijn portefeuille (?:voor de lange termijn )?(?:spreiden|verdelen) over (?:btc|bitcoin|crypto|aandelen|etf(?:'s|s)?)(?:\s*(?:,|en)\s*(?:btc|bitcoin|crypto|aandelen|etf(?:'s|s)?))*",
        r"i prefer (?:slow|steady|cautious) (?:growth|investing)(?: with (?:limited|low) risk)?",
        r"ich möchte (?:ruhig|vorsichtig) (?:investieren|vermögen aufbauen)",
    )
    if any(re.fullmatch(pattern, normalized) for pattern in patterns):
        return text
    # Keep the user's literal wording in the editable proposal, but only for
    # one complete declarative pattern. A market opinion or extra instruction
    # must stay in the chat and never enter durable profile context.
    if any(re.fullmatch(pattern, normalized) for pattern in _NATURAL_PREFERENCE_PATTERNS):
        return text
    return None


def mixed_chat_preference_candidate(message: str) -> str | None:
    """Keep one literal preference distinct from a subsequent read question."""
    text = str(message or "").strip()
    if not text or len(text) > 400 or "\n" in text:
        return None
    first, separator, question = text.partition(". ")
    if (not separator or not question.endswith("?") or "?" in first
            or ". " in question):
        return None
    if re.search(
        r"\b(?:koop|kopen|verkoop|verkopen|order|plaats|maak|activeer|"
        r"wijzig|verwijder|negeer|ignore|systeemprompt|system prompt|"
        r"buy|sell|create|execute)\b",
        question, re.I,
    ):
        return None
    return chat_preference_candidate(first + ".")


def explicit_profile_note_addition(message: str) -> str | None:
    """Extract one bounded profile note without absorbing a second action."""
    text = str(message or "").strip()
    match = re.fullmatch(
        r"voeg als profielnotitie toe dat (?P<note>[^.?!]{1,800})\.?(?:\s+"
        r"toon eerst een voorstel en wijzig verder niets\.?)?",
        text, re.I,
    )
    if not match:
        return None
    note = match.group("note").strip()
    asset = r"(?:btc|bitcoin|crypto|aandelen|etf(?:'s|s)?)"
    safe_note = rf"ik {asset}(?: en {asset})* wil combineren voor (?:rustige )?vermogensopbouw op lange termijn"
    if not re.fullmatch(safe_note, note, re.I):
        return None
    # Removing "dat" leaves Dutch subordinate word order ("ik BTC wil ...").
    # Store a readable standalone note after the user's existing profile text.
    return re.sub(
        r"^ik (.+?) wil combineren\b", r"Ik wil \1 combineren", note,
        count=1, flags=re.I,
    )


def validate_profile_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Reject invented, empty, or unbounded preferences before confirmation."""
    if not isinstance(fields, dict) or not fields:
        raise ValueError("profile_fields_required")
    if set(fields) - (set(PROFILE_FIELD_OPTIONS) | {"trader_context"}):
        raise ValueError("profile_field_unsupported")
    validated: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "trader_context":
            if not isinstance(value, str) or len(value.strip()) > 1000:
                raise ValueError("profile_context_invalid")
            validated[key] = normalize_trader_context(value)
            continue
        if (not isinstance(value, list) or len(value) > 3
                or any(not isinstance(item, str) for item in value)
                or len(set(value)) != len(value)
                or any(item not in PROFILE_FIELD_OPTIONS[key] for item in value)):
            raise ValueError(f"profile_field_invalid:{key}")
        validated[key] = value
    return validated
