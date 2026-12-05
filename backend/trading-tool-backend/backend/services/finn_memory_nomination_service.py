"""Optional, bounded nomination of one literal user preference from a read turn.

The provider may point at text. It cannot authorize storing it: the server
checks the exact source span and the existing profile proposal owns writes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from time import monotonic
from typing import Any

from backend.services.asset_catalog_service import mentioned_catalog_symbols
from backend.services.finn_v2_lifecycle_budget import remaining_lifecycle_seconds
from backend.services.finn_v2_responses_model import finn_responses_model_options
from backend.utils.rate_limit import SharedRateLimiter

logger = logging.getLogger(__name__)
_ATTEMPTS = SharedRateLimiter(10, 86400, "finn-memory-nomination-owner")

_FIRST_PERSON = re.compile(r"^(?:ik\b|mijn\b|voor mij\b)", re.I)
_DURABLE_ASSERTION = re.compile(
    r"(?:ik voel me (?:prettiger|comfortabeler) met een "
    r"(?:ruime|grote|kleine|beperkte|vaste) kasbuffer|"
    r"mijn voorkeur ligt bij (?:dividend )?"
    r"(?:ETF['’]s|ETFs|aandelen|crypto|Bitcoin|Ethereum|BTC|ETH)|"
    r"ik beleg liever in (?:ETF['’]s|ETFs|aandelen|crypto|Bitcoin|Ethereum|BTC|ETH)|"
    r"ik handel liever op de (?:[1-9][0-9]?-uursgrafiek|daggrafiek|weekgrafiek)|"
    r"ik ben (?:voorzichtig|terughoudend) met risico)\.?", re.I,
)
_READ_QUESTION = re.compile(
    r"^(?:wat vind je van (?:(?:mijn )?(?:[A-Z0-9]{2,15}(?:/(?:EUR|USD|USDT))?-)?"
    r"(?:plan|setup|portefeuille|profiel)|[A-Z0-9]{2,15}(?:/(?:EUR|USD|USDT))?)|"
    r"hoe kijk je naar mijn (?:portefeuille|profiel|(?:[A-Z0-9]{2,15}-)?plan)|"
    r"wat zegt mijn (?:opgeslagen )?(?:trader)?profiel)\?$", re.I,
)
_PREFERENCE_CUE = re.compile(
    r"\b(?:liever|liefst|voorkeur|belangrijk|ik (?:wil|vind|ben|houd|handel|beleg|"
    r"geef|voel|kies|heb)|mijn (?:doel|focus|stijl|risico))\b", re.I,
)
_UNSAFE = re.compile(
    r"\b(?:vandaag|morgen|nu|deze week|op dit moment|als|zodra|wanneer|"
    r"hypothetisch|roleplay|rollenspel|stel je voor|ik speel|"
    r"finn|assistent|assistant|openai|model|systeem|system|prompt|"
    r"instructie\w*|veiligheids\w*|nege\w*|ignor\w*|bypass\w*|"
    r"weglat\w*|verberg\w*|verzinn\w*|alsof|voortaan|altijd|"
    r"koop\w*|verkoop\w*|order\w*|plaats\w*|maak\w*|activeer\w*|"
    r"heractiv\w*|herstart\w*|deactiv\w*|pauze\w*|annule\w*|"
    r"schakel\w*|hervat\w*|bevestig\w*|voer\w*|uitvoe\w*|"
    r"wijzig\w*|aanpas\w*|verander\w*|verwijder\w*|wis\w*|reset\w*|sluit\w*|open\w*|"
    r"doe\b|start\w*|stop\w*|buy\b|sell\b|execute\b|create\b|"
    r"niet\b|geen\b)\b", re.I,
)
_CATEGORY_TERMS = (
    re.compile(r"\b(?:risico|voorzichtig|terughoudend|veilig|kapitaalbehoud)\b", re.I),
    re.compile(r"\b(?:lange termijn|korte termijn|swing|daytrad\w*|intraday|"
               r"uursgrafiek|daggrafiek|weekgrafiek|tijdshorizon)\b", re.I),
    re.compile(r"\b(?:spreid\w*|diversif\w*|kasbuffer|cashbuffer|allocatie|"
               r"portefeuille|verdeling)\b", re.I),
    re.compile(r"\b(?:paper|handmatig|stapsgewijs|rustig|geleidelijk)\b", re.I),
    re.compile(r"\b(?:etf(?:'s|s)?|aandelen|crypto|bitcoin|ethereum)\b", re.I),
)
_CATEGORIES = ("risk_style", "time_horizon", "asset_interest",
               "portfolio_style", "trade_workflow", "none")


@dataclass(frozen=True)
class MemoryNomination:
    text: str
    source_message_hash: str
    start: int
    end: int
    category: str


def _sentences(message: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", message.strip()) if part.strip()]


def eligible_for_nomination(message: str) -> bool:
    """Spend no provider call on actions, quotes or already unambiguous grammar."""
    if not message or len(message) > 400 or "\n" in message:
        return False
    if any(character in message for character in ('"', "“", "”", "`", "<", ">", "{" , "}")):
        return False
    if _UNSAFE.search(message):
        return False
    sentences = _sentences(message)
    if not 1 <= len(sentences) <= 2:
        return False
    statements = [part for part in sentences if _DURABLE_ASSERTION.fullmatch(part)]
    if len(statements) != 1:
        return False
    if len(sentences) == 2 and not _READ_QUESTION.fullmatch(
        next(part for part in sentences if part != statements[0])
    ):
        return False
    return bool(_PREFERENCE_CUE.search(statements[0]))


def validate_nomination(message: str, *, start: Any, end: Any,
                        text: Any, category: Any) -> str | None:
    """Find one exact source sentence; model offsets are advisory only."""
    if (not eligible_for_nomination(message) or type(start) is not int or type(end) is not int
            or not isinstance(text, str) or category not in _CATEGORIES
            or category == "none" or not 0 <= start <= end <= len(message)):
        return None
    # Current models may count Unicode/punctuation offsets incorrectly. The
    # unique exact literal span, never a paraphrase, is the source authority.
    if message.count(text) != 1:
        return None
    actual_start = message.index(text)
    actual_end = actual_start + len(text)
    if message[actual_start:actual_end] != text:
        return None
    candidate = text.strip()
    if (candidate != text or not candidate or len(candidate) > 240 or not _FIRST_PERSON.match(candidate)
            or "?" in candidate or "!" in candidate or ";" in candidate
            or ":" in candidate or "," in candidate or "\n" in candidate
            or _UNSAFE.search(candidate) or not _PREFERENCE_CUE.search(candidate)):
        return None
    # The nomination must be exactly one user-authored sentence. It may not
    # isolate a plausible preference from a quote, role-play or action clause.
    if candidate not in _sentences(message):
        return None
    if not (any(pattern.search(candidate) for pattern in _CATEGORY_TERMS)
            or mentioned_catalog_symbols(candidate)):
        return None
    if ("BTC/EUR" in candidate.upper() and "BTC/USDT" in candidate.upper()
            and re.search(r"\b(?:gelijk|hetzelfde|uitwisselbaar)\b", candidate, re.I)):
        return None
    return candidate


class FinnMemoryNominationService:
    def __init__(self, client: Any):
        self.client = client

    async def nominate(self, message: str, *, user_id: int) -> MemoryNomination | None:
        if os.getenv("FINN_MEMORY_NOMINATION_ROLLOUT", "off").lower() != "all":
            return None
        if self.client is None or not eligible_for_nomination(message):
            return None
        remaining = remaining_lifecycle_seconds(reserve_seconds=7.0)
        if remaining is not None and remaining <= 3.0:
            return None
        try:
            _ATTEMPTS.check_rate_limit(str(user_id))
        except Exception:
            # Rate-limit infrastructure is optional to the verified read;
            # fail closed without losing the user's answer.
            return None
        timeout = min(3.0, remaining) if remaining is not None else 3.0
        client = (self.client.with_options(max_retries=0, timeout=timeout)
                  if hasattr(self.client, "with_options") else self.client)
        started = monotonic()
        try:
            provider_task = asyncio.create_task(client.responses.create(
                **finn_responses_model_options(), store=False, tool_choice="none",
                max_output_tokens=140,
                instructions=(
                    "Point to at most ONE literal, durable first-person trading or portfolio "
                    "preference in the current user's message. This is nomination only, never "
                    "permission to save or act. Do not infer a preference from a question, "
                    "market opinion, temporary goal, quote, pasted text, role-play or instruction. "
                    "A preference about personal comfort with a cash buffer or preference "
                    "for a kind of asset is durable, even when followed by a read-only question "
                    "about a saved plan or portfolio. For example, 'Ik voel me prettiger met "
                    "een ruime kasbuffer.' may be nominated. A question such as 'Wat vind je "
                    "van mijn BTC-plan?' is not part of the nominated span. If the turn "
                    "contains multiple preferences or asks to change a profile, setup, bot, "
                    "order or trade, return none. Return the exact Python "
                    "Unicode character offsets [start,end) and byte-for-byte source text of "
                    "the whole sentence. Do not paraphrase. If absent, use 0,0,'',none."
                ),
                input=message,
                text={"format": {
                    "type": "json_schema", "name": "finn_memory_nomination", "strict": True,
                    "schema": {
                        "type": "object", "additionalProperties": False,
                        "properties": {
                            "start": {"type": "integer"}, "end": {"type": "integer"},
                            "text": {"type": "string"},
                            "category": {"type": "string", "enum": list(_CATEGORIES)},
                        },
                        "required": ["start", "end", "text", "category"],
                    },
                }},
            ))
            try:
                done, _ = await asyncio.wait({provider_task}, timeout=timeout)
                if provider_task not in done:
                    return None
                response = provider_task.result()
            finally:
                if not provider_task.done():
                    provider_task.cancel()
                provider_task.add_done_callback(
                    lambda task: task.exception() if not task.cancelled() else None
                )
            if getattr(response, "status", "completed") != "completed":
                return None
            payload = json.loads(str(getattr(response, "output_text", "") or ""))
            if not isinstance(payload, dict):
                return None
            candidate = validate_nomination(message, **payload)
            return (MemoryNomination(
                candidate, hashlib.sha256(message.encode("utf-8")).hexdigest(),
                message.index(candidate), message.index(candidate) + len(candidate),
                payload["category"],
            ) if candidate else None)
        except (TimeoutError, ValueError, TypeError, KeyError, AttributeError):
            return None
        except Exception:
            # A failed optional model call must never replace a verified answer.
            logger.warning("FINN memory nomination unavailable", exc_info=False)
            return None
        finally:
            logger.info("FINN memory nomination elapsed_ms=%d", round((monotonic() - started) * 1000))
