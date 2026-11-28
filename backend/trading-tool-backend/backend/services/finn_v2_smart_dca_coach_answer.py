"""Explain one saved Smart DCA curve from coherent, owner-scoped read evidence."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.services.asset_catalog_service import mentioned_catalog_symbols


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _display(value: Decimal, *, money: bool = False) -> str:
    if money:
        value = value.quantize(Decimal("0.01"))
    return format(value.normalize(), "f").replace(".", ",")


def _moment(value: Any, user_time_zone: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        zone = ZoneInfo(user_time_zone) if user_time_zone else timezone.utc
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return None
    return parsed.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def smart_dca_identity_question(pair: str) -> str:
    return (
        f"Welke opgeslagen Smart DCA-setup voor {pair.upper()} bedoel je precies? "
        "Noem de setupnaam; dan lees ik de gekoppelde strategie, score en staffel opnieuw."
    )


def smart_dca_source_unavailable_text() -> str:
    return "Ik kan de actuele score, opgeslagen staffel of botkoppeling voor deze Smart DCA nu niet volledig verifiëren."


def render_asset_only_smart_dca_hypothetical_answer(
    tool_trace: tuple[dict[str, Any], ...], *, message: str, locale: str = "nl",
) -> str | None:
    """Calculate one hypothetical legacy curve without reusing model prose."""
    if not re.search(r"\bsmart[\s-]?dca\b", message, re.I):
        return None
    quoted_segments = re.findall(
        r"‘[^’]+’|“[^”]+”|'[^']+'|\"[^\"]+\"", message,
    )
    if (len(re.findall(r"\blees\s+mijn\b", message, re.I)) != 1
            or len(quoted_segments) > 1
            or re.search(r"\b(?:correctie|ik\s+bedoel)\b", message, re.I)):
        return None
    rows = [item for call in tool_trace if isinstance(call, dict)
            for item in (call.get("result") or {}).get("results") or []
            if isinstance(item, dict) and item.get("status") == "completed"
            and isinstance(item.get("data"), dict)]
    setups = [item["data"] for item in rows if item.get("scope") == "read_active_setup"]
    strategies = [item["data"] for item in rows if item.get("scope") == "read_linked_strategy"]
    if len(setups) != 1 or len(strategies) != 1:
        return None
    setup, strategy = setups[0], strategies[0]
    name = setup.get("name")
    quoted_name = re.search(
        r"\bmijn\s+opgeslagen\s+(?:setup\s+)?"
        r"(?:‘([^’]+)’|“([^”]+)”|'([^']+)'|\"([^\"]+)\")\s+terug\b",
        message, re.I,
    )
    if quoted_name:
        requested_name = next((part for part in quoted_name.groups() if part is not None), "").strip()
        selection_start = quoted_name.start()
        selection_end = quoted_name.end()
    elif re.search(r"\bmijn\s+opgeslagen\s+(?:setup\s+)?[‘'\"“]", message, re.I):
        requested_name = ""
        selection_start = 0
        selection_end = 0
    else:
        short_quoted = re.search(
            r"\blees\s+mijn\s+(?:‘([^’]+)’|“([^”]+)”|'([^']+)'|\"([^\"]+)\")\s*[.?!]",
            message, re.I,
        )
        if short_quoted:
            requested_name = next((part for part in short_quoted.groups() if part is not None), "").strip()
            selection_start = short_quoted.start()
            selection_end = short_quoted.end()
        elif re.search(r"\blees\s+mijn\s+[‘'\"“]", message, re.I):
            requested_name = ""
            selection_start = 0
            selection_end = 0
        else:
            requested_name_match = re.search(
                r"\bmijn\s+opgeslagen\s+(?:setup\s+)?([^.!?\n]+)\s+terug(?=[.!?\n]|$)",
                message, re.I,
            ) or re.search(r"\blees\s+mijn\s+(.+?)[.?!]", message, re.I)
            requested_name = (requested_name_match.group(1).strip(" \"'‘’“”")
                              if requested_name_match else "")
            selection_start = requested_name_match.start() if requested_name_match else 0
            selection_end = requested_name_match.end() if requested_name_match else 0
    allowed_prefix = message[:selection_start].strip().casefold() in {"", "lees"}
    remainder = message[selection_end:].lstrip(" .!?\t\n")
    allowed_followup = bool(re.fullmatch(
        r"(?:Wat is het geplande bedrag bij (?:een\s+)?(?:complete\s+)?"
        r"benchmarkscore(?:\s+van)?|Wat gebeurt bij benchmarkscore)\s+"
        r"\d+(?:[.,]\d+)?(?:,\s+en is er nu al een bot of aankoop actief)?\?",
        remainder, re.I,
    ))
    if (type(setup.get("setup_id")) is not int or setup["setup_id"] <= 0
            or strategy.get("setup_id") != setup["setup_id"]
            or not isinstance(name, str) or not name.strip()
            or requested_name.casefold() != name.strip().casefold()
            or not allowed_prefix
            or not allowed_followup
            or str(setup.get("setup_type") or "").lower() != "dca"
            or strategy.get("dca_amount_mode") != "score_bands"
            or strategy.get("score_source") != "benchmark_score"):
        return None
    symbol = str(setup.get("symbol") or "").upper()
    without_name = re.sub(re.escape(name), " ", message, count=1, flags=re.I)
    name_assets = mentioned_catalog_symbols(name)
    explicit_assets = mentioned_catalog_symbols(without_name)
    if (not symbol or not name_assets <= {symbol} or not explicit_assets <= {symbol}
            or symbol not in name_assets | explicit_assets):
        return None
    strategy_symbol = str(strategy.get("symbol") or "").upper()
    if strategy_symbol and strategy_symbol != symbol:
        return None
    setup_pair = str(setup.get("pair") or "").upper()
    strategy_pair = str(strategy.get("pair") or "").upper()
    if (strategy_pair and (strategy_pair.split("/", 1)[0] != symbol
                           or (setup_pair and strategy_pair != setup_pair))):
        return None
    scores = re.findall(
        r"\b(?:benchmarkscore|score)\s+(?:van\s+)?(\d+(?:[.,]\d+)?)\b",
        without_name, re.I,
    )
    score = _decimal(scores[0].replace(",", ".")) if len(scores) == 1 else None
    if score is None or not 0 <= score <= 100:
        return None
    bands = strategy.get("dca_score_bands")
    if not isinstance(bands, list) or not bands:
        return None
    matches: list[Decimal] = []
    previous_upper: Decimal | None = None
    for index, band in enumerate(bands):
        if not isinstance(band, dict) or band.get("amount_status") != "hypothetical_before_exposure_not_purchase":
            return None
        lower = _decimal(band.get("from_score_inclusive"))
        upper = _decimal(band.get("to_score_exclusive")) if band.get("to_score_exclusive") is not None else None
        amount = _decimal(band.get("planned_amount"))
        if (lower is None or amount is None or lower < 0 or amount < 0
                or (index == 0 and lower != 0)
                or (index > 0 and lower != previous_upper)
                or (upper is not None and upper <= lower)
                or (upper is None and index != len(bands) - 1)):
            return None
        previous_upper = upper
        if score >= lower and (upper is None or score < upper):
            matches.append(amount)
    if len(matches) != 1:
        return None
    amount_text = f"€{_display(matches[0], money=True)}"
    language = locale.split("-")[0].lower()
    if language == "en":
        return (f"At a hypothetical benchmark score of {_display(score)}, the saved curve "
                f"for {name} plans {amount_text} for Paper. This calculation does not "
                "confirm a purchase or an active bot.")
    if language == "de":
        return (f"Bei einem hypothetischen Benchmarkwert von {_display(score)} plant "
                f"die gespeicherte Staffel für {name} {amount_text} für Paper. Diese "
                "Berechnung bestätigt keinen Kauf und keinen aktiven Bot.")
    return (f"Bij een hypothetische benchmarkscore van {_display(score)} plant de opgeslagen "
            f"staffel van {name} {amount_text} voor Paper. Deze berekening bevestigt "
            "geen aankoop of actieve bot.")


def saved_smart_dca_identity_matched(
    tool_trace: tuple[dict[str, Any], ...], *, message: str, pair: str,
    selected_setup_name: str | None = None,
) -> bool:
    """Check only the named, owner-read setup and linked strategy identity."""
    setups = [item.get("data") for call in tool_trace if call.get("name") == "get_active_plan_and_strategy"
              for item in (call.get("result") or {}).get("results") or []
              if item.get("scope") == "read_active_setup" and item.get("status") == "completed"]
    strategies = [item.get("data") for call in tool_trace if call.get("name") == "get_active_plan_and_strategy"
                  for item in (call.get("result") or {}).get("results") or []
                  if item.get("scope") == "read_linked_strategy" and item.get("status") == "completed"]
    if len(setups) != 1 or len(strategies) != 1 or not all(isinstance(row, dict) for row in (*setups, *strategies)):
        return False
    setup, strategy = setups[0], strategies[0]
    setup_name = str(setup.get("name") or "").strip()
    strategy_name = str(strategy.get("name") or "").strip()
    symbol, quote = pair.upper().split("/", 1) if pair.count("/") == 1 else ("", "")
    quoted_names = re.findall(r"[‘“'\"]([^’”'\"]+)[’”'\"]", message)
    name_visible = (
        all(name.strip().casefold() == setup_name.casefold() for name in quoted_names)
        if quoted_names else bool(re.search(
            rf"(?<!\w){re.escape(setup_name)}(?=\s*(?:voor\b|op\b|en\b|met\b|welke\b|wat\b|terug\b|[.,!?;:]|$))",
            message, re.I,
        ))
    )
    if (not setup_name or not isinstance(setup.get("setup_id"), int)
            or setup.get("setup_id") != strategy.get("setup_id")
            or str(setup.get("pair") or "").upper() != pair.upper()
            or str(strategy.get("pair") or "").upper() != pair.upper()
            or not symbol or not quote
            or (setup.get("symbol") and str(setup["symbol"]).upper() != symbol)
            or (setup.get("quote_currency") and str(setup["quote_currency"]).upper() != quote)
            or (strategy.get("symbol") and str(strategy["symbol"]).upper() != symbol)
            or (strategy.get("quote_currency") and str(strategy["quote_currency"]).upper() != quote)
            or (strategy.get("market_id") is not None
                and strategy["market_id"] != setup.get("market_id"))
            or (selected_setup_name is not None and setup_name.casefold() != selected_setup_name.strip().casefold())
            or (selected_setup_name is None and not name_visible)
            or (quoted_names and not name_visible)):
        return False
    if (re.search(rf"\b(?:niet|not)\b.{{0,40}}(?<!\w){re.escape(setup_name)}(?!\w)", message, re.I)
            or re.search(r"\b(?:ander|andere|other)\s+(?:plan|setup|strategie|strategy)\b", message, re.I)
            or re.search(r"\b(?:gebruik(?:\s+(?:uitsluitend|alleen))?|ik\s+bedoel|"
                         r"bedoel|kies|neem|selecteer|pak)\s+"
                         r"(?:de\s+)?(?:setup|plan)\b", message, re.I)):
        return False
    explicit_strategy = re.search(
        r"\bstrategie\s+(?:genaamd\s+|met\s+de\s+naam\s+)?"
        r"(?!(?:is|heeft|kan|van|voor|met|die|en|zonder|bij|aan|wordt|welke)\b"
        r"|(?:al\s+)?(?:een\s+)?(?:(?:paper|live)[ -])?bot\b)([^.,;?]+)",
        message, re.I,
    )
    return not (explicit_strategy and strategy_name
                and not re.search(rf"(?<!\w){re.escape(strategy_name)}(?!\w)", explicit_strategy.group(1), re.I))


def _saved_curve_hypothetical_request(message: str) -> re.Match[str] | None:
    requested = re.search(
        r"\bbij\s+(?:een\s+)?benchmarkscore\s+(?:van\s+)?(\d{1,3}(?:[.,]\d+)?)\b",
        message, re.I,
    )
    if (not requested or re.search(r"\b(?:huidige|actuele|laatste)\s+benchmarkscore\b", message, re.I)
            or not re.search(r"\b(?:opgeslagen|bestaande)\b", message, re.I)
            or re.match(r"\s*(?:en|/|,\s*)\s*\d", message[requested.end():], re.I)
            or re.search(r"\bbot\s+(?:is\s+)?gekoppeld\b", message, re.I)):
        return None
    return requested


def _bounded_saved_hypothetical_request(message: str, pair: str) -> re.Match[str] | None:
    """Accept one complete named-plan question; do not ignore later corrections."""
    if pair.count("/") != 1:
        return None
    return re.fullmatch(
        r"\s*Lees\s+(?:alleen\s+)?mijn\s+opgeslagen\s+"
        + re.escape(pair) +
        r"\s+Smart[\s-]?DCA-(?:setup|plan)\s*[‘“'\"](?P<name>[^’”'\"]+)[’”'\"]\s*"
        r"(?:(?:en\s+gekoppelde\s+strategie|terug)\.\s*)?"
        r"(?:Welke\s+scorestaffels,\s*basisbedrag\s+en\s+hypothetische\s+"
        r"Paper-bedragen\s+zijn\s+opgeslagen\?\s*)?"
        r"Welke\s+(?:band|scorestaffel)\s+geldt\s+bij\s+benchmarkscore\s+"
        r"(?P<score>\d{1,3}(?:[.,]\d+)?)\?\s*"
        r"(?:Is\s+er\s+een\s+vaste\s+koopdag\s+opgeslagen\?\s*)?"
        r"(?:(?:Geen\s+voorstel,\s*bot\s+of\s+order;\s*wijzig\s+niets|"
        r"Geen\s+voorstel\s+of\s+order)\.\s*)?",
        message, re.I,
    )


def _saved_curve_hypothetical_answer(
    tool_trace: tuple[dict[str, Any], ...], *, message: str, pair: str,
    selected_setup_name: str | None,
) -> str | None:
    """Read a saved plan without treating a hypothetical score as a live score."""
    requested = _saved_curve_hypothetical_request(message)
    if requested is None:
        return None
    named_target = _bounded_saved_hypothetical_request(message, pair)
    if named_target is None:
        return None
    if not saved_smart_dca_identity_matched(
        tool_trace, message=message, pair=pair, selected_setup_name=selected_setup_name,
    ):
        return None
    rows: dict[str, dict[str, Any]] = {}
    for call in tool_trace:
        if not isinstance(call, dict) or call.get("name") != "get_active_plan_and_strategy":
            continue
        for item in (call.get("result") or {}).get("results") or []:
            if not isinstance(item, dict) or item.get("scope") not in {"read_active_setup", "read_linked_strategy"}:
                continue
            scope = item["scope"]
            if scope in rows and rows[scope] != item:
                return None
            rows[scope] = item
    if (set(rows) != {"read_active_setup", "read_linked_strategy"}
            or any(row.get("status") != "completed" or not isinstance(row.get("data"), dict)
                   for row in rows.values())):
        return None
    setup = rows["read_active_setup"]["data"]
    strategy = rows["read_linked_strategy"]["data"]
    if named_target.group("name").strip().casefold() != str(setup.get("name") or "").strip().casefold():
        return None
    question_without_name = re.sub(
        re.escape(str(setup.get("name") or "")), " ", message, count=1, flags=re.I,
    )
    all_requested_scores = list(re.finditer(
        r"\b(?:benchmarkscore|score)\s+(?:van\s+)?(\d{1,3}(?:[.,]\d+)?)\b",
        question_without_name, re.I,
    ))
    scores_outside_name = list(re.finditer(
        r"\bbij\s+(?:een\s+)?benchmarkscore\s+(?:van\s+)?(\d{1,3}(?:[.,]\d+)?)\b",
        question_without_name, re.I,
    ))
    substantive_question = re.sub(
        r"\b(?:geen\s+voorstel(?:\s*,?\s*(?:bot|order))*(?:\s+of\s+(?:bot|order))?|"
        r"(?:maak|start|activeer)\s+geen\s+(?:(?:paper|live)[ -])?bot|zonder\s+bot)\b",
        " ", question_without_name, flags=re.I,
    )
    asks_bot_status = re.search(r"\bbot(?:s|status)?\b", substantive_question, re.I)
    coordinated_second_score = re.search(
        r"\b(?:benchmarkscore|score)\s+(?:van\s+)?\d{1,3}(?:[.,]\d+)?"
        r"\s*(?:en|of|/|,\s+)\s*(?:bij\s+)?(?:benchmarkscore\s+|score\s+)?\d{1,3}(?:[.,]\d+)?\b",
        question_without_name, re.I,
    )
    if (len(scores_outside_name) != 1 or len(all_requested_scores) != 1
            or all_requested_scores[0].group(1) != scores_outside_name[0].group(1)
            or coordinated_second_score or asks_bot_status):
        return None
    hypothetical = _decimal(scores_outside_name[0].group(1).replace(",", "."))
    if hypothetical is None or not 0 <= hypothetical <= 100:
        return None
    setup_id, strategy_id = setup.get("setup_id"), strategy.get("strategy_id")
    base = _decimal(strategy.get("base_amount"))
    if (type(setup_id) is not int or setup_id <= 0 or type(strategy_id) is not int
            or strategy_id <= 0 or strategy.get("setup_id") != setup_id
            or str(setup.get("setup_type") or "").lower() != "dca"
            or setup.get("dca_trigger_mode") != "benchmark"
            or strategy.get("dca_amount_mode") != "score_bands"
            or strategy.get("score_source") != "benchmark_score"
            or str(strategy.get("currency") or "").upper() != "EUR"
            or base is None or base <= 0):
        return None
    bands = strategy.get("dca_score_bands")
    if not isinstance(bands, list) or not bands:
        return None
    previous_upper: Decimal | None = None
    matches: list[str] = []
    descriptions: list[str] = []
    for index, band in enumerate(bands):
        if not isinstance(band, dict) or band.get("amount_status") != "hypothetical_before_exposure_not_purchase":
            return None
        lower = _decimal(band.get("from_score_inclusive"))
        upper = _decimal(band.get("to_score_exclusive")) if band.get("to_score_exclusive") is not None else None
        percent = _decimal(band.get("percent_of_base"))
        amount = _decimal(band.get("planned_amount"))
        if (lower is None or percent is None or amount is None or lower < 0 or percent < 0
                or amount < 0 or (index == 0 and lower != 0)
                or (index > 0 and lower != previous_upper)
                or (upper is not None and upper <= lower)
                or (upper is None and index != len(bands) - 1)
                or abs(amount - base * percent / 100) > Decimal("0.01")):
            return None
        previous_upper = upper
        range_text = f"{_display(lower)}–<{_display(upper)}" if upper is not None else f"vanaf {_display(lower)}"
        description = f"{range_text}: {_display(percent)}% van €{_display(base, money=True)} = €{_display(amount, money=True)}"
        descriptions.append(description)
        if hypothetical >= lower and (upper is None or hypothetical < upper):
            matches.append(description)
    if len(matches) != 1:
        return None
    day = setup.get("dca_day")
    if day is not None and type(day) not in (str, int):
        return None
    day_text = ("Er is geen vaste koopdag opgeslagen; je plan gebruikt de score om het bedrag "
                "te bepalen." if day is None else
                f"Als vaste koopdag is {setup.get('dca_day_name') or day} opgeslagen.")
    return (
        f"Je Smart DCA {setup['name']} voor {pair.upper()} heeft een basisbedrag van "
        f"€{_display(base, money=True)}. De opgeslagen staffel is: {'; '.join(descriptions)}. "
        f"Bij een hypothetische benchmarkscore van {_display(hypothetical)} valt de score in "
        f"{matches[0]}. {day_text} Dit is een berekening van je plan; er is geen aankoop gedaan."
    )


def render_saved_smart_dca_coach_answer(
    tool_trace: tuple[dict[str, Any], ...], *, message: str, pair: str, locale: str,
    user_time_zone: str | None, selected_setup_name: str | None = None,
) -> str | None:
    """Return facts only when the selected setup, strategy, score and bot scope agree."""
    if not locale.lower().startswith("nl") or not pair:
        return None
    if _saved_curve_hypothetical_request(message):
        return _saved_curve_hypothetical_answer(
            tool_trace, message=message, pair=pair,
            selected_setup_name=selected_setup_name,
        )
    rows: dict[str, dict[str, Any]] = {}
    for call in tool_trace:
        if not isinstance(call, dict) or call.get("name") != "get_active_plan_and_strategy":
            continue
        for item in (call.get("result") or {}).get("results") or []:
            if not isinstance(item, dict) or item.get("scope") not in {
                "read_active_setup", "read_linked_strategy", "read_asset_scores",
                "read_linked_bot", "read_bot_status",
            }:
                continue
            scope = item["scope"]
            if scope in rows and rows[scope] != item:
                return None
            rows[scope] = item
    if not {"read_active_setup", "read_linked_strategy", "read_asset_scores"} <= rows.keys():
        return None
    if any(rows[scope].get("status") != "completed" for scope in (
        "read_active_setup", "read_linked_strategy", "read_asset_scores",
    )):
        return None
    setup, strategy, score = (rows[scope].get("data") for scope in (
        "read_active_setup", "read_linked_strategy", "read_asset_scores",
    ))
    if not all(isinstance(data, dict) for data in (setup, strategy, score)):
        return None
    setup_id = setup.get("setup_id")
    strategy_id = strategy.get("strategy_id")
    symbol, quote = pair.upper().split("/", 1) if pair.count("/") == 1 else ("", "")
    if (not isinstance(setup_id, int) or not isinstance(strategy_id, int)
            or setup_id <= 0 or strategy_id <= 0 or strategy.get("setup_id") != setup_id
            or str(setup.get("pair") or "").upper() != pair.upper()
            or str(strategy.get("pair") or "").upper() != pair.upper()
            or str(score.get("symbol") or "").upper() != symbol
            or str(score.get("quote_currency") or "").upper() != quote
            or score.get("market_id") != setup.get("market_id")
            or str(setup.get("setup_type") or "").lower() != "dca"
            or strategy.get("dca_amount_mode") != "score_bands"
            or strategy.get("score_source") != "benchmark_score"
            or str(strategy.get("currency") or "").upper() != "EUR"):
        return None
    setup_name = str(setup.get("name") or "").strip()
    if not saved_smart_dca_identity_matched(
        tool_trace, message=message, pair=pair, selected_setup_name=selected_setup_name,
    ):
        return None
    current = _decimal(score.get("benchmark_score"))
    base = _decimal(strategy.get("base_amount"))
    score_day = str(score.get("as_of") or "")
    requested_base = re.search(
        r"\b(?:op\s+basis\s+van|basisbedrag(?:\s+van)?)\s*€\s*(\d+(?:[.,]\d+)?)",
        message, re.I,
    )
    if requested_base and base is not None:
        user_base = _decimal(requested_base.group(1).replace(",", "."))
        if user_base is not None and user_base != base:
            return (
                f"Je noemt €{_display(user_base, money=True)} als basisbedrag, maar de "
                f"opgeslagen strategie bij {setup_name} voor {pair.upper()} gebruikt "
                f"€{_display(base, money=True)}. Ik reken de gevraagde scorevoorbeelden "
                "niet met een ander bedrag door. Bedoel je het opgeslagen basisbedrag "
                "of wil je een afzonderlijk wijzigingsvoorstel?"
            )
    if (score.get("source_status") != "available" or current is None or base is None
            or not 0 <= current <= 100 or base <= 0
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", score_day)):
        return None
    bands = strategy.get("dca_score_bands")
    if not isinstance(bands, list) or not bands:
        return None
    matching: list[tuple[Decimal, Decimal | None, Decimal, Decimal]] = []
    verified_bands: list[tuple[Decimal, Decimal | None, Decimal, Decimal]] = []
    previous_upper: Decimal | None = None
    percentages: list[Decimal] = []
    for index, band in enumerate(bands):
        if not isinstance(band, dict) or band.get("amount_status") != "hypothetical_before_exposure_not_purchase":
            return None
        lower = _decimal(band.get("from_score_inclusive"))
        upper = _decimal(band.get("to_score_exclusive")) if band.get("to_score_exclusive") is not None else None
        percent = _decimal(band.get("percent_of_base"))
        amount = _decimal(band.get("planned_amount"))
        if lower is None or percent is None or amount is None or lower < 0 or percent < 0 or amount < 0:
            return None
        if (index == 0 and lower != 0) or (index > 0 and lower != previous_upper):
            return None
        if upper is not None and upper <= lower:
            return None
        if upper is None and index != len(bands) - 1:
            return None
        previous_upper = upper
        percentages.append(percent)
        verified_bands.append((lower, upper, percent, amount))
        if (upper is None or current < upper) and current >= lower:
            matching.append((lower, upper, percent, amount))
    if len(matching) != 1:
        return None
    lower, upper, percent, amount = matching[0]
    # The saved curve engine rounds the planned amount; tolerate only cents.
    if abs(amount - base * percent / 100) > Decimal("0.01"):
        return None
    source = _moment(score.get("oldest_indicator_source_observed_at"), user_time_zone)
    if not source:
        return None
    bot_rows = [rows[key] for key in ("read_linked_bot", "read_bot_status") if key in rows]
    if len(bot_rows) != 2:
        return None
    if all(row.get("status") == "unavailable" and row.get("reason") == "bot_not_resolved" for row in bot_rows):
        bot_text = "Aan deze strategie is geen bot gekoppeld."
    elif all(row.get("status") == "completed" and isinstance(row.get("data"), dict) for row in bot_rows):
        linked_bot = rows["read_linked_bot"]["data"]
        bot_status = rows["read_bot_status"]["data"]
        linked_id = linked_bot.get("bot_id")
        if (linked_bot.get("strategy_id") != strategy_id
                or not isinstance(linked_id, int) or isinstance(linked_id, bool)
                or linked_id <= 0 or bot_status.get("bot_id") != linked_id):
            return None
        if (not isinstance(linked_bot.get("is_live"), bool)
                or bot_status.get("is_live") is not linked_bot["is_live"]):
            return None
        mode = "Live" if linked_bot["is_live"] else "Paper"
        bot_text = (f"Aan deze strategie is een bot gekoppeld ({mode}); controleer diens "
                    "afzonderlijke beslissing en uitvoeringsvoorwaarden.")
    else:
        return None
    range_text = f"{_display(lower)}–{_display(upper)}" if upper is not None else f"vanaf {_display(lower)}"
    if all(left >= right for left, right in zip(percentages, percentages[1:])) and percentages[0] > percentages[-1]:
        curve_direction = "De lage scorebanden hebben in deze curve een hoger percentage dan de hoge. "
    elif all(left <= right for left, right in zip(percentages, percentages[1:])) and percentages[0] < percentages[-1]:
        curve_direction = "De lage scorebanden hebben in deze curve een lager percentage dan de hoge. "
    else:
        curve_direction = "De opgeslagen percentages lopen niet overal in dezelfde richting. "
    hypothetical_text = ""
    score_question = re.search(
        r"\b(?:bij|voor)\s+(?:een\s+)?(?:hypothetische\s+)?"
        r"(?:benchmark(?:t)?scores?|scores?)\s+(?:van\s+)?"
        r"(\d{1,3}(?:[.,]\d+)?)(?:\s*(?:en|/|,\s+)\s*(?:van\s+)?(\d{1,3}(?:[.,]\d+)?))?\b",
        message, re.I,
    )
    if score_question:
        requested_scores = [Decimal(value.replace(",", ".")) for value in score_question.groups() if value is not None]
        if all(Decimal("0") <= requested <= Decimal("100") for requested in requested_scores):
            examples: list[str] = []
            for requested in dict.fromkeys(requested_scores):
                matching_bands = [band for band in verified_bands
                                  if requested >= band[0]
                                  and (band[1] is None or requested < band[1])]
                if len(matching_bands) != 1:
                    return None
                _, _, requested_percent, requested_amount = matching_bands[0]
                if abs(requested_amount - base * requested_percent / 100) > Decimal("0.01"):
                    return None
                examples.append(
                    f"score {_display(requested)}: {_display(requested_percent)}% van "
                    f"€{_display(base, money=True)} = hypothetisch "
                    f"€{_display(requested_amount, money=True)}"
                )
            hypothetical_text = "Bij de gevraagde benchmarkscores geldt " + "; ".join(examples) + ". "
    oversold_note = (
        "Een lage benchmarkscore is niet hetzelfde als een oversold RSI. Als je bij "
        "oversold extra wilt inzetten, kunnen we daarvoor apart een scoregrens en maximum bepalen. "
        if re.search(r"\boversold\b", message, re.I) else ""
    )
    next_step = (
        " Volgende stap: kies een budget en risicogrens als je deze staffel eerst met "
        "een Paper-bot wilt testen; dan kan ik een afzonderlijk voorstel voorbereiden."
        if "geen bot gekoppeld" in bot_text else
        f" Volgende stap: vergelijk de opgeslagen botvoorwaarden voor {pair.upper()} met deze staffel."
    )
    return (
        f"Voor je Smart DCA {setup_name} op {pair.upper()} is de laatste benchmarkscore "
        f"{_display(current)}/100 (rapport {score_day}; bron {source}). "
        f"Dat valt in jouw scoreband {range_text}: {_display(percent)}% van je "
        f"basisbedrag van €{_display(base, money=True)}. De staffel rekent "
        f"hypothetisch €{_display(amount, money=True)} voor Paper, vóór kas- en risicocontrole. "
        f"{hypothetical_text}{curve_direction}{oversold_note}"
        f"De koopfrequentie en risicogrenzen van je plan blijven gelden; dit is geen kooporder. "
        f"{bot_text}{next_step}"
    )
