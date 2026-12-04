"""Render a selected plan update only from its owner-bound setup read."""

from __future__ import annotations

import math
import re
from typing import Any


_STATUS = {
    "matches": (
        "voldoet nu aan de gemeten scorevoorwaarde",
        "currently meets the measured score condition",
        "erfüllt derzeit die gemessene Score-Bedingung",
    ),
    "outside_conditions": (
        "voldoet nu niet aan de opgeslagen scorevoorwaarde",
        "currently falls outside the saved score condition",
        "liegt derzeit außerhalb der gespeicherten Score-Bedingung",
    ),
    "insufficient_data": (
        "kan ik nu niet beoordelen omdat complete scores ontbreken",
        "cannot yet be fully assessed from the available scores",
        "kann ich mit den verfügbaren Scores noch nicht vollständig beurteilen",
    ),
    "not_assessed": (
        "kan ik nu niet beoordelen",
        "cannot be fully assessed right now",
        "kann ich derzeit nicht vollständig beurteilen",
    ),
    "unconfigured": (
        "heeft nog geen vastgelegde scorevoorwaarde",
        "has no saved score condition yet",
        "hat noch keine gespeicherte Score-Bedingung",
    ),
}

_NEXT_CHECK = {
    "matches": (
        "Controleer nu welke overige voorwaarden in je opgeslagen plan gelden voordat je een volgende stap kiest.",
        "Check the remaining conditions in your saved plan before choosing a next step.",
        "Prüfe jetzt die übrigen Bedingungen in deinem gespeicherten Plan, bevor du den nächsten Schritt wählst.",
    ),
    "outside_conditions": (
        "Controleer bij de volgende planbeoordeling welke scorevoorwaarde nog buiten je band valt.",
        "At the next plan review, check which score condition remains outside your range.",
        "Prüfe bei der nächsten Planbewertung, welche Score-Bedingung noch außerhalb deines Bereichs liegt.",
    ),
    "insufficient_data": (
        "Controleer welke scorebron ontbreekt en beoordeel de setup opnieuw zodra die is bijgewerkt.",
        "Check which score source is missing and review the setup again when it is updated.",
        "Prüfe, welche Score-Quelle fehlt, und bewerte das Setup nach der Aktualisierung erneut.",
    ),
    "not_assessed": (
        "Controleer de scorestatus en de opgeslagen voorwaarden bij de volgende planbeoordeling.",
        "Check the score status and saved conditions at the next plan review.",
        "Prüfe den Score-Status und die gespeicherten Bedingungen bei der nächsten Planbewertung.",
    ),
    "unconfigured": (
        "Bepaal eerst welke scoreband je voor deze setup wilt gebruiken; ik kan je daarbij helpen.",
        "First choose the score range you want for this setup; I can help you with that.",
        "Lege zuerst fest, welchen Score-Bereich du für dieses Setup möchtest; dabei kann ich dir helfen.",
    ),
}


def render_selected_plan_review_answer(
    tool_trace: tuple[dict[str, Any], ...],
    attestation: dict[str, Any] | None,
    locale: str | None,
) -> str | None:
    """Return a bounded answer when the selected feed setup has an exact read.

    The attestation is created only after the front door rereads the selected
    feed item for the owner. The verifier renders it again against the actual
    tool results, so an unavailable supplemental read cannot turn into a claim.
    """
    if not isinstance(attestation, dict) or attestation.get("owner_feed_bound") is not True:
        return None
    setup_id = attestation.get("setup_id")
    asset = attestation.get("asset")
    quote = attestation.get("quote")
    name = attestation.get("name")
    status = attestation.get("status")
    if (type(setup_id) is not int or setup_id <= 0
            or not isinstance(asset, str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,19}", asset)
            or not isinstance(quote, str) or not re.fullmatch(r"[A-Z]{2,12}", quote)
            or not isinstance(name, str) or not name or len(name) > 100
            or status not in _STATUS):
        return None
    pair = f"{asset}/{quote}"
    plan_calls = [call for call in tool_trace if isinstance(call, dict)
                  and call.get("name") == "get_active_plan_and_strategy"]
    verified = False
    for call in plan_calls:
        payload = call.get("result")
        rows = payload.get("results") if isinstance(payload, dict) else None
        setup_reads = [row for row in rows or [] if isinstance(row, dict)
                       and row.get("scope") == "read_active_setup"]
        if not setup_reads:
            continue
        if len(setup_reads) != 1:
            return None
        read = setup_reads[0]
        if read.get("status") != "completed":
            continue
        data = read.get("data")
        if (not isinstance(data, dict)
                or str(data.get("setup_id")) != str(setup_id)
                or str(data.get("pair") or "").upper() != pair
                or str(data.get("name") or "") != name):
            return None
        verified = True
    if not verified:
        return None

    language = str(locale or "nl").split("-")[0].lower()
    index = {"nl": 0, "en": 1, "de": 2}.get(language, 0)
    opening = (
        f"De geselecteerde setup voor {pair} {_STATUS[status][index]}." if index == 0 else
        f"The selected setup for {pair} {_STATUS[status][index]}." if index == 1 else
        f"Das ausgewählte Setup für {pair} {_STATUS[status][index]}."
    )
    position = ""
    position_reads: list[tuple[int, float]] = []
    for call in plan_calls:
        rows = (call.get("result") or {}).get("results") or []
        portfolio_reads = [row for row in rows if isinstance(row, dict)
                           and row.get("scope") == "read_portfolio"]
        if (len(portfolio_reads) != 1 or portfolio_reads[0].get("status") != "completed"
                or not isinstance(portfolio_reads[0].get("data"), dict)):
            break
        bots = portfolio_reads[0]["data"].get("bots")
        if not isinstance(bots, list):
            break
        linked = [bot for bot in bots if isinstance(bot, dict)
                  and str(bot.get("setup_id")) == str(setup_id)
                  and str(bot.get("symbol") or "").upper() == asset
                  and bot.get("is_live") is False
                  and bot.get("portfolio_initialized") is True]
        if len(linked) != 1:
            break
        bot_id, quantity = linked[0].get("bot_id"), linked[0].get("position_qty")
        if (type(bot_id) is not int or bot_id <= 0
                or type(quantity) not in {int, float} or not math.isfinite(quantity)
                or quantity < 0):
            break
        position_reads.append((bot_id, float(quantity)))
    if plan_calls and len(position_reads) == len(plan_calls) and len(set(position_reads)) == 1:
        quantity = position_reads[0][1]
        if index == 0:
            position = (f"Volgens je gekoppelde Paper-bot staat er {quantity:g} {asset} open. "
                        if quantity else f"Volgens je gekoppelde Paper-bot staat er geen {asset}-positie open. ")
        elif index == 1:
            position = (f"Your linked Paper bot has {quantity:g} {asset} open. "
                        if quantity else f"Your linked Paper bot has no open {asset} position. ")
        else:
            position = (f"Dein verknüpfter Paper-Bot hält {quantity:g} {asset}. "
                        if quantity else f"Dein verknüpfter Paper-Bot hält derzeit keine {asset}-Position. ")
    return f"{opening} {position}{_NEXT_CHECK[status][index]}"
