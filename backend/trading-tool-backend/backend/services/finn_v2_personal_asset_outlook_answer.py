"""Short, pair-bound personal outlook from one completed owner read."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG


def _number(value: Any, places: int = 1) -> str | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite():
        return None
    quantized = number.quantize(Decimal(1).scaleb(-places))
    return format(quantized, "f").replace(".", ",")


def _moment(value: Any, user_time_zone: str | None) -> str | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    try:
        zone = ZoneInfo(user_time_zone) if user_time_zone else timezone.utc
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        zone = timezone.utc
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(zone).strftime("%d-%m-%Y %H:%M %Z")


def _score_day(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value[:10])
        except ValueError:
            return None
    if not isinstance(value, date):
        return None
    return value.strftime("%d-%m-%Y")


def _row(results: list[dict[str, Any]], scope: str) -> dict[str, Any] | None:
    rows = [item for item in results if isinstance(item, dict)
            and item.get("scope") == scope and item.get("status") == "completed"
            and isinstance(item.get("data"), dict)]
    return rows[0] if len(rows) == 1 else None


def _confirmed_asset_lesson(
    review_row: dict[str, Any] | None, *, asset: str, pair: str | None,
    user_time_zone: str | None, setups: list[dict[str, Any]] | None = None,
) -> str | None:
    data = (review_row or {}).get("data") or {}
    reviews = data.get("lessons") or data.get("closed_trades") or []
    if not isinstance(reviews, list):
        return None
    for review in reviews:
        if not isinstance(review, dict):
            continue
        symbol = str(review.get("symbol") or "").upper()
        # A crypto base alone cannot identify the EUR or USDT market.
        catalog = DEFAULT_ASSET_CATALOG.get(asset) or {}
        stock_base = (catalog.get("asset_class") in {"stock", "etf"}
                      and pair == f"{asset}/{catalog.get('quote_currency')}")
        if symbol != pair and not (symbol == asset and stock_base):
            bot_id = review.get("bot_id")
            linked_pairs = {
                setup.get("pair") for setup in setups or []
                if isinstance(setup, dict) and setup.get("symbol") == asset
                and isinstance(setup.get("pair"), str)
                and any(isinstance(bot, dict) and bot.get("bot_id") == bot_id
                        for bot in setup.get("linked_bots") or [])
            } if type(bot_id) is int else set()
            # A base-only crypto review is usable only through one verified
            # bot -> strategy -> setup market relation in this owner read.
            if symbol != asset or linked_pairs != {pair}:
                continue
        lesson = review.get("confirmed_lesson")
        if not isinstance(lesson, dict) or lesson.get("source") != "user_confirmed_reflection_not_trade_fact_or_original_plan":
            continue
        when = _moment(lesson.get("confirmed_at"), user_time_zone)
        words = re.sub(r"[\x00-\x1f\x7f]+", " ", str(lesson.get("lesson_text") or "")).strip()[:180]
        if when and words:
            return f"In je eigen bevestigde trade-reflectie van {when} noteerde je: ‘{words}’."
    return None


def render_personal_asset_outlook_answer(
    tool_trace: tuple[dict[str, Any], ...], *, asset: str,
    user_time_zone: str | None = None, locale: str = "nl", message: str = "",
) -> str | None:
    """Keep a saved plan's pair distinct from the assessed market's pair.

    The model may decide which read to request, but the final factual summary
    is composed from the same typed result so it cannot silently relabel a
    BTC/EUR plan as BTC/USDT or present undated prices as current.
    """
    if not locale.lower().startswith("nl"):
        return None
    for call in reversed(tool_trace):
        if not isinstance(call, dict) or call.get("name") != "get_personal_asset_outlook":
            continue
        result = call.get("result") or {}
        scope = result.get("personal_asset_scope") or {}
        if scope.get("asset") != asset or scope.get("market_scope") not in {"exact", "asset"}:
            return None
        pair = scope.get("pair")
        catalog = DEFAULT_ASSET_CATALOG.get(asset) or {}
        stock_quote = (str(catalog.get("quote_currency") or "").upper()
                       if catalog.get("asset_class") in {"stock", "etf"} else "")
        assessed_pair = pair or (f"{asset}/{stock_quote}" if stock_quote else None)
        label = pair if isinstance(pair, str) and pair.startswith(f"{asset}/") else asset
        rows = result.get("results") or []
        inventory = _row(rows, "read_saved_setup_inventory")
        if inventory is None or inventory["data"].get("complete") is not True:
            return None
        setups = inventory["data"].get("setups")
        if not isinstance(setups, list):
            return None
        def matches_assessed(item: dict[str, Any]) -> bool:
            if item.get("symbol") != asset:
                return False
            if item.get("pair") == assessed_pair:
                return True
            # Stock/ETF setups can be saved without a TradingMarket row. In
            # that case the catalog quote is their market identity; do not
            # treat a missing pair on a crypto or a conflicting quote as a
            # match.
            return bool(stock_quote and item.get("market_id") is None
                        and item.get("pair") is None
                        and item.get("quote_currency") in {None, stock_quote}
                        and assessed_pair == f"{asset}/{stock_quote}")

        same = [item for item in setups if isinstance(item, dict)
                and matches_assessed(item)]
        other = [item for item in setups if isinstance(item, dict)
                 and item.get("symbol") == asset and not matches_assessed(item)
                 and isinstance(item.get("pair"), str)]
        profile_row = _row(rows, "read_profile")
        portfolio_row = _row(rows, "read_portfolio")
        score_row = _row(rows, "read_asset_scores")
        quote_row = _row(rows, "read_market_snapshot")
        review_row = _row(rows, "read_confirmed_lessons") or _row(rows, "read_review_history")

        parts: list[str] = []
        profile = (profile_row or {}).get("data", {}).get("trader_profile") or {}
        if isinstance(profile, dict) and (profile_row or {}).get("data", {}).get("has_profile") is True:
            focus = profile.get("asset_focus") or []
            styles = profile.get("trader_types") or []
            if asset == "BTC" and "bitcoin" in focus:
                parts.append(f"Bitcoin is een focus in je profiel. Voor {label} kijk ik daarom naar je eigen plan en marktgegevens.")
            elif "dca_investor" in styles:
                parts.append(f"Je profiel noemt DCA als stijl. Voor {label} kijk ik naar je eigen plan en marktgegevens.")
        if not parts:
            parts.append(f"Voor {label} kijk ik naar je opgeslagen plan en marktgegevens.")

        if same:
            names = [str(item.get("name") or "").strip() for item in same]
            names = [name for name in names if name]
            if len(same) == 1 and names:
                parts.append(f"Je opgeslagen {label}-setup is ‘{names[0]}’.")
            elif len(same) == 1:
                parts.append(f"Je hebt een opgeslagen setup voor {label}.")
            else:
                parts.append(f"Je hebt {len(same)} opgeslagen setups voor {label}; ik kies er niet zomaar één.")
        else:
            parts.append(f"Ik zie geen opgeslagen setup voor {label}.")
        if other:
            other_pairs = ", ".join(sorted({str(item["pair"]) for item in other}))
            parts.append(f"Je hebt wel een {asset}-plan voor {other_pairs}; dat hoort bij een ander handelspaar.")

        score = (score_row or {}).get("data") or {}
        if (isinstance(score, dict) and score.get("source_status") == "available"
                and score.get("pair") == pair
                and score.get("symbol") == asset
                and (not stock_quote or score.get("quote_currency") == stock_quote)
                and _number(score.get("benchmark_score")) is not None
                and _score_day(score.get("as_of"))):
            parts.append(f"De benchmark voor {label} is {_number(score['benchmark_score'])}/100 (score van {_score_day(score['as_of'])}).")
        else:
            parts.append(f"Ik kan de benchmark voor {label} nu niet onderbouwd noemen.")

        quote = (quote_row or {}).get("data") or {}
        quote_moment = _moment(
            quote.get("source_observed_at_utc") or quote.get("source_observed_at"), user_time_zone,
        ) if isinstance(quote, dict) else None
        if (isinstance(quote, dict) and quote.get("pair") == pair
                and quote.get("symbol") == asset
                and quote_moment and _number(quote.get("price"), 2) is not None
                and quote.get("quote_currency") == (pair.split("/", 1)[1] if pair else stock_quote)):
            currency = quote["quote_currency"]
            parts.append(f"De laatst bekende koers voor {label} is {_number(quote['price'], 2)} {currency} (bronmoment {quote_moment}).")
        else:
            parts.append(f"Een gedateerde koers voor {label} is nu niet beschikbaar.")

        portfolio = (portfolio_row or {}).get("data") or {}
        if isinstance(portfolio, dict) and portfolio.get("environment") == "paper":
            global_data = portfolio.get("global") or {}
            invested = _number(global_data.get("invested_value"), 2) if isinstance(global_data, dict) else None
            cash = _number(global_data.get("cash_balance"), 2) if isinstance(global_data, dict) else None
            if invested is not None and cash is not None:
                parts.append(f"In je totale Paper-portefeuille is €{invested} belegd en staat €{cash} kas; een botbudget is geen belegde positie.")
            elif portfolio.get("valuation_status") == "empty":
                parts.append("Je Paper-portefeuille bevat nog geen belegde botpositie.")

        lesson = _confirmed_asset_lesson(
            review_row, asset=asset, pair=assessed_pair, user_time_zone=user_time_zone,
            setups=setups,
        )
        if lesson:
            parts.append(lesson)
        elif re.search(r"\b(?:trade[ -]?lessen?|lessen|les|lessons?|trade[ -]?reflecties?)\b", message, re.I):
            if review_row is None:
                parts.append(f"Je bevestigde tradelessen over {asset} kan ik nu niet controleren.")
            else:
                parts.append(
                    f"Ik zie in je recente bevestigde reflecties geen tradeles die ik aan {label} kan koppelen; "
                    "eerdere lessen zijn daarmee niet uitgesloten."
                )

        if len(same) == 1:
            parts.append(f"Zal ik de voorwaarden van je {label}-setup langs deze benchmark leggen en aangeven wat de volgende controle is?")
        elif not same:
            parts.append(f"Zal ik voor {label} een swing-setup, gewone DCA en Smart DCA naast elkaar zetten, passend bij je doel?")
        else:
            parts.append(f"Welke van je {label}-setups wil je als eerste laten beoordelen?")
        return " ".join(parts)
    return None
