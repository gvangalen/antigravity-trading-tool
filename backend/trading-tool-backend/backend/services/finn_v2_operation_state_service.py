"""Typed guided-operation state backed by the canonical conversation JSON."""
from __future__ import annotations

import json
import re
from typing import Dict, List, Mapping, Optional

from backend.domain.finn_v2_operation_registry import OperationContract
from backend.domain.finn_v2_setup_input_catalog import FinnV2SetupInputCatalog
from backend.domain.entry_signal import explicit_entry_signal_from_text, validate_entry_signal
from backend.domain.saved_setup_market_condition import explicit_benchmark_bounds
from backend.domain.technical_indicator_catalog import get_active_technical_indicator_definitions
from backend.domain.macro_indicator_catalog import get_active_macro_indicator_definitions
from backend.domain.market_indicator_catalog import get_active_market_indicator_definitions
from backend.services.asset_catalog_service import (
    requested_catalog_trading_pair, resolve_catalog_symbol_mention,
)
from backend.schemas.finn_v2_orchestrator_schema import FinnV2OperationState


class FinnV2OperationStateService:
    """Collect only explicit or verified operation inputs, one field at a time."""

    CONTEXT_STATE_VERSION = "finn_v2.conversation-contracts.v1"
    DCA_AMOUNT_FIELDS = frozenset({
        "dca_amount_mode", "base_amount", "score_source", "low_threshold",
        "high_threshold", "low_score_percent", "mid_score_percent", "high_score_percent",
    })

    @staticmethod
    def requests_smart_dca_ladder_suggestion(message: str) -> bool:
        text = str(message or "").casefold()
        return bool(
            re.search(r"\b(?:staffels?|scorebanden|scoregrenzen)\b", text)
            and re.search(
                r"\b(?:stel\s+(?:je\s+)?voor|voorstellen|suggest|propose|"
                r"kies\s+zelf|bedenk|raad\s+(?:je\s+)?aan)\b", text,
            )
        )

    @staticmethod
    def setup_only_intent(message: str) -> bool:
        """A user may save the setup now and choose its strategy in a later step."""
        text = str(message or "").casefold()
        # An explicit crypto quote is part of the asset name, not an extra
        # word between "alleen" and "setup" in the intent phrase.
        text = re.sub(r"\b([a-z]{2,10})/(?:eur|usdt)\b", r"\1", text)
        if re.search(r"\b(?:niet|not|nicht)\s+(?:alleen|only|nur)\b", text):
            return False
        if re.search(
            r"\bsetup\b.{0,40}\b(?:en|met|and|with|und|mit)\s+"
            r"(?:een\s+|a\s+|eine\s+)?(?:strategie|strategy)\b", text,
        ) and not re.search(r"\b(?:strategie|strategy)\b.{0,30}\b(?:later|später|afterwards)\b", text):
            # "Only a setup and strategy" limits the request to those two
            # objects; it does not defer the strategy itself.
            return False
        return bool(
            re.search(r"\b(?:alleen|enkel|uitsluitend|only|nur)\s+(?:een\s+|de\s+|the\s+|die\s+)?(?:[\w-]+\s+){0,3}(?:[\w]+-)?setup\b", text)
            or re.search(r"\bsetup\b.{0,100}\b(?:zonder|geen|without|ohne)\s+(?:een\s+|a\s+|eine\s+)?(?:strategie|strategy|betrag|bedrag|amount)\b", text)
            or re.search(r"\b(?:geen|zonder|without|ohne)\s+(?:een\s+|a\s+|eine\s+)?(?:strategie|strategy|bedrag|amount|betrag)(?:\s+of\s+(?:bedrag|amount|betrag))?\s+(?:nu|now|jetzt)\b", text)
            or re.search(r"\b(?:geen|zonder|without|ohne)\s+(?:een\s+|a\s+|eine\s+)?(?:strategie|strategy)\s+(?:of|or|oder)\s+(?:bedrag|amount|betrag)\b", text)
            or re.search(r"\b(?:geen|zonder|without|ohne)\s+(?:bedrag|amount|betrag)(?:smodus|mode)?\s+(?:nu|now|jetzt)\b", text)
            or re.search(r"\b(?:strategie|strategy|bedrag|amount|betrag)\s+(?:(?:bepaal|kies|maak|stel|voeg|choose|add|set)\s+(?:ik|we|i|wir)\s+)?(?:later|später|afterwards)\b", text)
            or re.search(r"\b(?:later|später|afterwards)\s+(?:in|bij|for|für)\s+(?:de\s+|the\s+|der\s+)?(?:strategie|strategy|bedrag|amount|betrag)\b", text)
            or (
                # An asset replacement that explicitly asks for a *new setup*
                # starts a setup draft.  Do not make an unrequested strategy's
                # amount mode a prerequisite for showing that card.
                re.search(r"\b(?:nieuwe?|new|neue[rs]?)\b.{0,80}\bsetup\b.{0,100}\b(?:in plaats van|instead of|anstatt)\b", text)
                and not re.search(
                    r"\b(?:strategie|strategy|bedrag|amount|betrag|base amount|smart\s*dca)\b"
                    r"|€|\beur\b|\b\d+(?:[.,]\d+)?\s+per\s+(?:aankoop|week|maand)\b",
                    text,
                )
            )
            or (
                # A direct request to create a new setup is complete as a
                # setup request when no strategy or investment amount is asked
                # for. The user can add a strategy in a later turn.
                re.search(r"\b(?:maak|create|erstelle)\b.{0,100}\b(?:nieuwe?|new|neue[rs]?)\b.{0,100}\b(?:[\w]+-)?setup\b", text)
                and not re.search(
                    r"\b(?:strategie|strategy|bedrag|amount|betrag|inleg|investment|smart\s*dca|plan)\b"
                    r"|€|\b\d+(?:[.,]\d+)?\s+per\s+(?:aankoop|week|maand)\b",
                    text,
                )
            )
        )

    @staticmethod
    def remove_setup_score_filter_intent(message: str) -> bool:
        """Apply the last unambiguous instruction about an open setup's score bounds."""
        text = str(message or "").casefold()
        removal = False
        for clause in re.split(r"[.;!?\n]+", text):
            if removal and (
                re.search(r"\b(?:nee|no|nein)\b.{0,25}\b(?:toch\s+)?(?:niet|not|nicht)\b", clause)
                or re.search(r"\b(?:behoud|bewaar|handhaaf|keep|retain|behalte)\b"
                             r".{0,20}\b(?:die|dat|deze|it|that)\b", clause)
                or re.search(r"\btoch\s+niet\b", clause)
            ):
                removal = False
                continue
            if re.search(
                r"\b(?:behoud|bewaar|handhaaf|keep|retain|behalte)\b.{0,100}"
                r"\b(?:scorefilter|scorevoorwaarde|benchmarkvoorwaarde|scoregrens|scorezone|koopzone)\b",
                clause,
            ) or re.search(
                r"\b(?:laat|leave|lass)\b.{0,40}\b(?:die|dat|deze|this)\b"
                r".{0,60}\b(?:staan|behouden|houden|stay|remain)\b", clause,
            ):
                removal = False
                continue
            # A negated removal can change bot eligibility. Leave the old
            # condition in place until the user gives an unambiguous change.
            if re.search(r"\b(?:niet|not|nicht)\b", clause):
                continue
            if re.search(
                r"\b(?:geen|zonder|no|without|ohne)\s+(?!extra\b)"
                r"(?:setupscorefilter|scorefilter|setupscorevoorwaarde|scorevoorwaarde|"
                r"benchmarkvoorwaarde|marktvoorwaarde)\b", clause,
            ):
                removal = True
            elif re.search(
                r"\b(?:haal|verwijder|schrap|wis|remove|delete|entferne)\b"
                r".{0,100}\b(?:benchmarkvoorwaarde|setupvoorwaarde|scorevoorwaarde|"
                r"scorefilter|scoregrens|scorezone|koopzone)\b", clause,
            ) or re.search(
                r"\b(?:laat|leave|lass)\b.{0,80}\b(?:benchmarkvoorwaarde|"
                r"scorevoorwaarde|scorefilter|scoregrens|scorezone|koopzone)\b"
                r".{0,30}\b(?:weg|uit|out)\b", clause,
            ):
                removal = True
        return removal

    @staticmethod
    def add_strategy_to_open_setup_intent(message: str) -> bool:
        """Recognize an explicit reversal before confirming a setup-only draft."""
        text = str(message or "").casefold()
        for clause in re.split(r"[.;!?\n]+", text):
            if re.search(r"\b(?:geen|zonder|niet|no|without|ohne|keine?)\b", clause):
                continue
            if re.search(
                r"\b(?:toch|alsnog|ook)\b.{0,80}\b(?:strategie|strategy)\b"
                r"|\b(?:strategie|strategy)\b.{0,40}\b(?:erbij|toevoegen|add|include)\b",
                clause,
            ):
                return True
        return False

    @staticmethod
    def _typed_numeric_value(value: object) -> object:
        """Parse user-facing NL/EN/DE numbers without losing thousands."""
        if not isinstance(value, str):
            return value
        raw_value = value.strip().casefold().rstrip(".,")
        word_numbers = {
            "honderd": 100, "duizend": 1000,
            "hundred": 100, "thousand": 1000,
            "hundert": 100, "tausend": 1000,
            "one hundred": 100, "one thousand": 1000,
            "een honderd": 100, "een duizend": 1000,
            "einhundert": 100, "eintausend": 1000,
        }
        currency_free = re.sub(r"\s*(?:€|eur|euro|euros)\s*$", "", raw_value).strip()
        if currency_free in word_numbers:
            return word_numbers[currency_free]
        normalized = re.sub(r"\s+", "", currency_free)
        if not re.fullmatch(r"\d+(?:[.,]\d+)*", normalized):
            return value
        if "." in normalized and "," in normalized:
            decimal_separator = "." if normalized.rfind(".") > normalized.rfind(",") else ","
            thousands_separator = "," if decimal_separator == "." else "."
            normalized = normalized.replace(thousands_separator, "").replace(decimal_separator, ".")
        elif re.fullmatch(r"[1-9]\d{0,2}(?:[.,]\d{3})+", normalized):
            normalized = normalized.replace(".", "").replace(",", "")
        else:
            normalized = normalized.replace(",", ".")
        number = float(normalized)
        return int(number) if number.is_integer() else number

    def resolve(
        self,
        *,
        contract: OperationContract,
        message: str,
        explicit_asset: Optional[str],
        conversation_context: Optional[Mapping[str, object]],
        supplied_inputs: Optional[Mapping[str, object]] = None,
        derived_inputs: Optional[Mapping[str, object]] = None,
        verified_action_inputs: Optional[Mapping[str, object]] = None,
        verified_target_inputs: Optional[Mapping[str, object]] = None,
        verified_watchlist_quote: Optional[str] = None,
        prior_explicit_quote: Optional[str] = None,
        model_tool_inputs: bool = False,
    ) -> FinnV2OperationState:
        existing = self._existing_state(contract, conversation_context or {})
        collected = self._canonicalize_inputs(
            dict(existing.collected_inputs), manual_trade=contract.operation_id == "create_manual_trade_plan",
        ) if existing is not None else {}
        inherited = dict(derived_inputs or {})
        prior_plan_scope = collected.get("plan_scope") or inherited.get("plan_scope")
        known_setup_type = str(collected.get("setup_type") or inherited.get("setup_type") or "") or None
        accepted_inputs = set(contract.input_fields)
        if contract.operation_id == "create_bot" and existing is not None and existing.target_choice_required:
            collected.pop("strategy_id", None)
        dca_strategy = (
            contract.operation_id == "create_strategy"
            and str((derived_inputs or {}).get("setup_type") or collected.get("setup_type") or "").lower() == "dca"
        )
        requested_slot = (
            existing.next_missing_input
            or next(iter(existing.missing_required_inputs or ()), None)
            if existing is not None
            else None
        )
        # A clarification reply belongs to the requested contract slot. Words
        # inside a setup name (for example "Sol") must not be reinterpreted as
        # a fresh asset and overwrite the persisted target.
        contract_asset = (
            explicit_asset
            if existing is None or requested_slot in {"asset", "symbol"}
            or (contract.operation_id == "create_setup" and "symbol" not in collected)
            else None
        )
        # Only values proven by request parsing may be promoted to supplied
        # inputs. Typed selector values are passed separately so a later
        # projection cannot silently overwrite a user-supplied slot.
        is_slot_turn = existing is not None and bool(requested_slot)
        is_correction = is_slot_turn and self._is_explicit_correction(message)
        if is_slot_turn and requested_slot == "name" and self._name_input_from_text(message):
            # A name may itself contain a word such as "Correctie". That is
            # still the answer to the pending name slot, not an instruction
            # to discard the slot in favor of a field-correction parser.
            explicit = {"name": self._requested_slot_value(
                field="name", text=message, contract=contract,
            )}
            # A named answer can also specify optional fields. They are still
            # part of this turn, even when the name was the requested slot.
            labelled = self.explicit_inputs(
                contract=contract, message=message, explicit_asset=contract_asset,
                known_setup_type=known_setup_type,
            )
            for key, value in labelled.items():
                if key in contract.input_fields and key not in collected and not self._is_missing(value):
                    explicit.setdefault(key, value)
        elif is_slot_turn and is_correction:
            explicit = self._explicit_correction_inputs(
                contract=contract, message=message, accepted_inputs=set(contract.input_fields)
            )
        elif is_slot_turn:
            score_percentages = (
                self._dca_score_percentages(message)
                if (contract.operation_id == "create_setup" or dca_strategy)
                and collected.get("dca_amount_mode") == "score_bands"
                else {}
            )
            slot_value = (
                contract_asset
                if requested_slot in {"asset", "symbol"} and contract_asset
                else score_percentages.get(str(requested_slot)) or self._requested_slot_value(
                    field=str(requested_slot), text=message, contract=contract
                )
            )
            explicit = {str(requested_slot): slot_value} if slot_value is not None else {}
            if (contract.operation_id == "create_strategy"
                    and requested_slot in {"entry", "stop_loss", "targets"}
                    and slot_value is not None):
                # A guided numeric reply bypasses explicit_inputs(...,
                # continuation=True). Preserve the currency attached to the
                # answered price instead of silently leaving the draft in its
                # default EUR unit.
                currency = self._explicit_trade_price_currency(message)
                if not currency and re.fullmatch(
                    r"\s*(?:(?:USDT|USD|EUR|[$€])\s*)?\d[\d.,]*\s*"
                    r"(?:(?:USDT|USD|EUR|[$€]))?\s*[.!]?\s*",
                    message, re.I,
                ):
                    currency = self._currency_token(message)
                if currency:
                    explicit["price_currency"] = currency
            # A guided reply can explicitly answer more than the requested
            # slot. Keep the active contract authoritative while retaining
            # both required and optional fields the user actually supplied.
            labelled = self.explicit_inputs(
                contract=contract,
                message=message,
                explicit_asset=contract_asset,
                known_setup_type=known_setup_type,
            )
            missing_fields = set(existing.missing_required_inputs)
            # A cadence answer can make its weekday/month-day required in the
            # same sentence. Accept that newly required, explicitly typed
            # value now instead of asking for it again on the next turn.
            newly_required = set(contract.required_inputs_for({**collected, **explicit, **labelled}))
            missing_fields.update(newly_required.difference(collected))
            for key, value in labelled.items():
                if key in accepted_inputs and (key not in collected or (
                    key == "name" and self._name_input_from_text(message) is not None
                ) or (
                    contract.operation_id == "create_setup"
                    and key in {"dca_amount_mode", "dca_trigger_mode"}
                    and (
                        self._is_explicit_correction(message)
                        or re.search(
                            r"\b(?:geen|zonder)\s+vaste\s+(?:week|koop)?dag\b",
                            message, re.I,
                        )
                    )
                )) and not self._is_missing(value):
                    explicit.setdefault(key, value)
            for key, value in score_percentages.items():
                if key in missing_fields:
                    explicit.setdefault(key, value)
        else:
            # Strategy price, target and risk fields have an existing
            # contract-bound extractor; its explicit values outrank a model
            # candidate that accidentally absorbs one field into another.
            explicit = (
                self.explicit_inputs(
                    contract=contract,
                    message=message,
                    explicit_asset=contract_asset,
                    continuation=existing is not None,
                    requested_slot=requested_slot,
                    known_setup_type=known_setup_type,
                )
                if contract.operation_id in {
                    "create_setup", "create_strategy", "create_indicator_configuration",
                    "update_indicator_configuration", "create_manual_trade_plan",
                } or not model_tool_inputs
                else {}
            )
        if (contract.operation_id == "save_trader_profile" and is_slot_turn
                and requested_slot == "profile_fields"
                and dict((conversation_context or {}).get("active_guided_operation") or {}).get(
                    "onboarding_profile_discovery"
                ) is True):
            # The onboarding question asks for one free-text addition. The
            # proposal selector derives this from the user's current answer;
            # model-suggested changes to saved profile categories never fill
            # this pending slot.
            candidate = self._canonical_input(
                "profile_fields", dict(supplied_inputs or {}).get("profile_fields")
            )
            if (isinstance(candidate, dict) and set(candidate) == {"trader_context"}
                    and candidate["trader_context"] == str(message or "").strip()):
                explicit["profile_fields"] = candidate
        if contract.operation_id == "create_setup" and prior_plan_scope == "setup_and_strategy":
            if not self._is_explicit_correction(message) and explicit.get("setup_type") == "dca":
                # "Check the daily candle" describes the signal cadence of
                # this Trade draft, not a request to turn it into daily DCA.
                explicit.pop("setup_type", None)
                explicit.pop("dca_frequency", None)
            # The active Trade-plan draft already carries its typed entry
            # signal. Later answers can supply several strategy fields at once
            # without repeating the signal in every message.
            for key, value in self._strategy_trade_inputs(message).items():
                if key in accepted_inputs and key not in collected and not self._is_missing(value):
                    explicit.setdefault(key, value)
            if "execution_mode" in accepted_inputs and "execution_mode" not in collected:
                if re.search(r"\b(?:vast(?:e)?|fixed)\s+(?:bedrag|uitvoering|aankoop|amount)\b", message, re.I):
                    explicit.setdefault("execution_mode", "fixed")
        if contract.operation_id == "create_setup":
            pair = requested_catalog_trading_pair(message)
            if pair is None and existing is not None and self._is_explicit_correction(message):
                # "ETH/EUR in plaats van BTC/EUR" names two markets, but the
                # first is the replacement. The general pair resolver must
                # stay conservative for ordinary multi-market questions.
                replacement_clause = re.split(
                    r"\b(?:in plaats van|instead of|anstatt)\b", message,
                    maxsplit=1, flags=re.I,
                )[0]
                if replacement_clause != message:
                    pair = requested_catalog_trading_pair(replacement_clause)
            if pair is not None:
                explicit["symbol"], explicit["quote_currency"] = pair
            elif existing is not None and self._is_explicit_correction(message):
                replacement = re.search(
                    r"\b(?:bedoel|naar|gebruik|use|mean|statt)\s+"
                    r"(?:een\s+|de\s+|het\s+)?([A-Z]{2,10})\b",
                    message, re.I,
                )
                if replacement:
                    symbol = resolve_catalog_symbol_mention(replacement.group(1))
                    if symbol is not None:
                        explicit["symbol"] = symbol
            if existing is not None and self._is_explicit_correction(message):
                corrected_type = FinnV2SetupInputCatalog.setup_type_from_text(message)
                if corrected_type and corrected_type != collected.get("setup_type"):
                    explicit["setup_type"] = corrected_type
            # A benchmark number is a score condition, never a currency amount.
            # Use only bounds stated by the user; a tool candidate cannot
            # invent or reinterpret either end of this eligibility range.
            explicit.update(explicit_benchmark_bounds(message))
            if self.setup_only_intent(message) and not (
                dict((conversation_context or {}).get("proposal_correction_result") or {}).get("status") == "cancelled"
                and inherited.get("base_amount") is not None
                and inherited.get("dca_amount_mode")
                and not re.search(
                    r"\b(?:alleen|enkel|uitsluitend|only|nur)\b|"
                    r"\b(?:zonder|geen|without|ohne)\b.{0,30}\b(?:strategie|strategy|bedrag|amount|betrag)\b|"
                    r"\b(?:strategie|strategy|bedrag|amount|betrag)\b.{0,30}\b(?:later|später|afterwards)\b",
                    message, re.I,
                )
            ):
                explicit["plan_scope"] = "setup_only"
            elif (
                prior_plan_scope == "setup_only"
                and ("dca_amount_mode" in explicit or "base_amount" in explicit
                     or self.add_strategy_to_open_setup_intent(message)
                     or re.search(r"\b(?:volledig|complete|vollständig)\b.{0,70}\b(?:dca[-\s]+)?plan\b", message, re.I))
            ):
                # A revision of the open proposal may add the strategy now.
                # Never let the old setup-only scope silently discard it.
                explicit["plan_scope"] = "setup_and_strategy"
        if contract.operation_id in {"watchlist_add", "watchlist_remove"}:
            from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
            from backend.services.watchlist_conversation_service import replacement_mentions

            replacement = replacement_mentions(message, DEFAULT_ASSET_CATALOG) if contract.operation_id == "watchlist_add" else None
            if replacement:
                target = replacement["target"]
                explicit["asset"] = target["symbol"]
                if target["quote_currency"]:
                    explicit["quote_currency"] = target["quote_currency"]
            else:
                pair = requested_catalog_trading_pair(message)
                if pair is not None:
                    explicit["asset"], explicit["quote_currency"] = pair
            if contract.operation_id == "watchlist_remove" and re.search(
                r"\b(?:oude\s+basisnotering|zonder\s+handelspaar|legacy\s+base\s+listing)\b",
                message, re.I,
            ):
                explicit["legacy_market_only"] = True
        if contract.operation_id == "create_manual_trade_plan":
            explicit.update(self._manual_trade_inputs(message))
            if any(field in explicit for field in ("entry_price", "quantity", "stop_loss", "targets")):
                explicit["proposal_mode"] = "user_stated"
            if "risk_budget_quote" in explicit:
                chosen_quote = str(explicit.get("quote_currency") or collected.get("quote_currency") or "").upper()
                if not chosen_quote:
                    from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG

                    listing = DEFAULT_ASSET_CATALOG.get(str(explicit.get("asset") or collected.get("asset") or "").upper()) or {}
                    if listing.get("asset_class") == "stock":
                        chosen_quote = str(listing.get("quote_currency") or "").upper()
                budget_clause = self._manual_field_clause(message, r"max(?:imaal|imum)?\s+verlies|risk\s+budget|maximum\s+loss|risicobedrag")
                if not chosen_quote or self._manual_budget_value(budget_clause if budget_clause is not None else message,
                                             quote_currency=chosen_quote or None) is None:
                    explicit.pop("risk_budget_quote", None)
            if explicit.get("entry_price") is not None and not re.search(r"\b(?:market|marktorder)\b", message, re.I):
                explicit["entry_type"] = "limit"
        if contract.operation_id == "update_indicator_configuration":
            pair = self._explicit_indicator_action_pair(message)
            if pair is not None:
                explicit["asset"], explicit["quote_currency"] = pair
        if dca_strategy:
            # The parent setup, not the model's phrasing, determines that
            # entry, stop and targets are inapplicable to this strategy.
            for field in ("entry", "stop_loss", "targets", "risk_profile"):
                explicit.pop(field, None)
            lowered = message.casefold()
            smart = bool(re.search(r"\b(?:smart\s*dca|score(?:s|gestuurd|afhankelijk)?|staffel|variab\w*)\b", lowered))
            # A fixed buying day is independent of the amount ladder. In
            # particular, "zonder vaste dag" must not turn a Smart DCA
            # follow-up into a fixed-amount calendar DCA.
            fixed = bool(re.search(
                r"\b(?:vast(?:e)?|fixed|exact)\b(?!\s+(?:(?:week|koop)?dag|(?:buying|purchase)\s+day)\b)",
                lowered,
            ))
            if fixed and self._negates_score_based_amount(lowered):
                smart = False
            if smart and not fixed:
                explicit["dca_amount_mode"] = "score_bands"
                explicit["score_source"] = "benchmark_score"
            elif fixed and not smart:
                explicit["dca_amount_mode"] = "fixed"
            if "base_amount" not in explicit and not re.search(r"\bminim(?:um|ale)\b", lowered):
                amounts = re.findall(
                    r"(?:(?<!\w)(?:€|eur)\s*(\d+(?:[.,]\d+)?)|"
                    r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro)(?!\w))",
                    lowered,
                )
                if len(amounts) == 1:
                    explicit["base_amount"] = self._numeric_value(amounts[0][0] or amounts[0][1])
            if collected.get("dca_amount_mode") == "score_bands" or explicit.get("dca_amount_mode") == "score_bands":
                explicit.update(self._dca_score_percentages(message))
        explicit_chart_timeframe = (
            FinnV2SetupInputCatalog.explicit_chart_timeframe_from_text(
                message, ignored_names=(
                    str(collected.get("name") or (derived_inputs or {}).get("name") or ""),
                    str(self._name_input_from_text(message) or ""),
                ),
            )
            if contract.operation_id == "create_setup" and model_tool_inputs and not is_slot_turn
            else None
        )
        if contract.operation_id == "create_setup" and model_tool_inputs and not is_slot_turn:
            explicit.pop("timeframe", None)
            if explicit_chart_timeframe:
                explicit["timeframe"] = explicit_chart_timeframe
            elif explicit.get("entry_signal") is not None:
                # The typed rule itself names the closed-candle interval.
                explicit["timeframe"] = explicit["entry_signal"]["timeframe"]
        if (
            contract.operation_id == "create_setup"
            and collected.get("setup_type") == "dca"
            and collected.get("dca_amount_mode") == "fixed"
            and "base_amount" not in explicit
            and not re.search(r"\bminim(?:um|ale)\b", message.casefold())
        ):
            amounts = re.findall(
                r"(?:(?<!\w)(?:€|eur)\s*(\d+(?:[.,]\d+)?)|"
                r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro)(?!\w))",
                message.casefold(),
            )
            if len(amounts) == 1:
                explicit["base_amount"] = self._numeric_value(amounts[0][0] or amounts[0][1])
        # Keep the literal spelling of a user-provided value. The semantic
        # projection may normalize an equivalent value for matching, but it
        # must not overwrite a typed setup name with that normalized form.
        permits_existing_field_changes = bool((conversation_context or {}).get("proposal_revision")) or self._is_explicit_correction(message)
        if contract.operation_id == "create_strategy":
            explicit = {
                key: canonical
                for key, value in explicit.items()
                if key in accepted_inputs
                for canonical in (self._canonical_input(key, value),)
                if not self._is_missing(canonical)
                and (not contract.allowed_values_for(key) or canonical in contract.allowed_values_for(key))
            }
        model_inputs = dict(supplied_inputs or {})
        if (
            contract.operation_id == "create_indicator_configuration"
            and model_tool_inputs
            and self._indicator_matches_in_text(message)
            and "indicator" not in explicit
        ):
            # Competing catalog names without a clear correction are not a
            # license for the model to pick one for a confirmable card.
            model_inputs.pop("indicator", None)
        for key, value in model_inputs.items():
            if is_slot_turn:
                continue
            if contract.operation_id == "create_strategy" and key == "price_currency" and key not in explicit:
                # A quote unit changes the meaning of every trade level. The
                # model cannot infer it from an asset or market snapshot.
                continue
            if contract.operation_id == "create_setup" and key == "quote_currency" and key not in explicit:
                # A quote cannot be inferred from a workspace default, an
                # amount written in euros, or the model's own suggestion.
                continue
            if contract.operation_id in {"watchlist_add", "watchlist_remove"} and key == "quote_currency" and key not in explicit:
                # A suggested quote cannot become a confirmable market choice.
                continue
            if contract.operation_id == "watchlist_remove" and key == "legacy_market_only" and key not in explicit:
                continue
            if contract.operation_id == "create_setup" and key in {
                "entry_signal", "execution_mode", "base_amount", "entry",
                "stop_loss", "targets", "risk_profile", "price_currency",
            } and key not in explicit:
                # A model candidate cannot supply execution terms for a
                # confirmable Trade plan. These must come from the user's
                # text or the owner-bound active draft.
                continue
            if contract.operation_id == "create_manual_trade_plan" and key in {
                "quote_currency", "direction", "entry_type", "entry_price",
                "quantity", "stop_loss", "targets", "proposal_mode", "risk_budget_quote",
                "level_source", "source_evidence",
            } and key not in explicit:
                # An AI candidate cannot choose financial terms for an
                # immutable, confirmable plan without the user's own values.
                continue
            if contract.operation_id == "update_indicator_configuration" and key == "quote_currency" and key not in explicit:
                # Never let a model choose the market for a financial edit.
                continue
            if (
                key == "name" and model_tool_inputs
                and contract.operation_id.startswith("create_")
                and self._requests_name_prompt(message)
            ):
                # A user's instruction to be asked for a name outranks a
                # model-generated name candidate for this draft.
                continue
            if contract.operation_id == "create_setup" and key in {
                "min_investment", "min_benchmark_score", "max_benchmark_score",
            } and key not in explicit:
                continue
            if contract.operation_id == "create_setup" and key == "plan_scope" and key not in explicit:
                continue
            if dca_strategy and key in {"entry", "stop_loss", "targets", "risk_profile", "setup_type"}:
                continue
            if (contract.operation_id == "create_setup" and (
                explicit.get("setup_type") == "dca" or collected.get("setup_type") == "dca"
            )) or dca_strategy:
                if key in {"dca_amount_mode", "score_source"} and key not in explicit:
                    continue
                if key == "min_investment" and "min_investment" not in explicit:
                    continue
                if key in {"base_amount", "low_score_percent", "mid_score_percent", "high_score_percent"} and key not in explicit:
                    continue
                if key in {"low_threshold", "high_threshold"}:
                    # Score boundaries must occur in the user's own text.
                    # Currency amounts do not count as boundary evidence.
                    without_currency = re.sub(
                        r"(?<!\w)(?:€|eur)\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*(?:€|eur|euros?|euro)(?!\w)",
                        " ", message.casefold(),
                    )
                    without_currency = re.sub(r"\d+(?:[.,]\d+)?\s*%", " ", without_currency)
                    number = self._typed_numeric_value(value)
                    if number is None or not any(
                        self._typed_numeric_value(token) == number
                        for token in re.findall(r"\d+(?:[.,]\d+)?", without_currency)
                    ):
                        continue
            if key == "timeframe" and contract.operation_id == "create_setup" and model_tool_inputs:
                continue
            if (
                existing is not None
                and requested_slot not in {"asset", "symbol"}
                and key in {"asset", "symbol"}
            ):
                continue
            if (
                existing is not None
                and key in collected
                and key != requested_slot
                and (
                    not permits_existing_field_changes
                    or (
                        contract.operation_id == "create_strategy"
                        and key in {"base_amount", "entry", "stop_loss", "targets", "price_currency"}
                        and key not in explicit
                    )
                )
            ):
                # The model output is a candidate extraction. During a typed
                # guided turn it cannot reinterpret a number for the pending
                # slot as a replacement for an existing financial field.
                # Even an explicit correction only changes the named fields.
                continue
            if key in accepted_inputs and not self._is_missing(value):
                canonical = self._canonical_input(key, value)
                if not self._is_missing(canonical) and (
                    not contract.allowed_values_for(key) or canonical in contract.allowed_values_for(key)
                ):
                    explicit.setdefault(key, canonical)
        if contract.operation_id == "create_setup":
            user_ladder = self._dca_score_percentages(message)
            legacy_ladder_in_draft = all(collected.get(key) is not None for key in (
                "low_threshold", "high_threshold", "low_score_percent",
                "mid_score_percent", "high_score_percent",
            ))
            if "benchmark_zone_percents" not in user_ladder and (user_ladder or legacy_ladder_in_draft):
                # The provider may fill the optional five-zone field by
                # guessing intermediate amounts from the user's three-band
                # request, including a later guided turn that only supplies
                # the plan name. The stated bands take precedence.
                explicit.pop("benchmark_zone_percents", None)
        if contract.operation_id == "create_bot" and explicit.get("name"):
            explicit["name"] = self._trim_linked_strategy_clause(str(explicit["name"]))
        sources = dict(existing.input_sources) if existing is not None else {}
        provenance = dict(existing.input_provenance) if existing is not None else {}
        target_field = "symbol" if contract.operation_id == "create_setup" else "asset"
        asset_changed = bool(
            contract.operation_id == "create_setup" and existing is not None
            and explicit.get("symbol") and explicit["symbol"] != collected.get("symbol")
        )
        manual_asset_changed = bool(
            contract.operation_id == "create_manual_trade_plan" and existing is not None
            and explicit.get("asset") and explicit["asset"] != collected.get("asset")
        )
        manual_quote_changed = bool(
            contract.operation_id == "create_manual_trade_plan" and existing is not None
            and explicit.get("quote_currency") and collected.get("quote_currency")
            and explicit["quote_currency"] != collected["quote_currency"]
        )
        manual_direction_changed = bool(
            contract.operation_id == "create_manual_trade_plan" and existing is not None
            and explicit.get("direction") and collected.get("direction")
            and explicit["direction"] != collected["direction"]
        )
        if manual_asset_changed or manual_quote_changed or manual_direction_changed:
            for field in ("direction", "entry_type", "entry_price", "quantity", "stop_loss", "targets"):
                if field == "direction" and not manual_direction_changed:
                    continue
                if manual_direction_changed and field in {"direction", "entry_type", "entry_price", "quantity"}:
                    continue
                collected.pop(field, None)
                sources.pop(field, None)
                provenance.pop(field, None)
            if manual_asset_changed or manual_quote_changed:
                for field in ("risk_budget_quote", "level_source", "source_evidence", "setup_id"):
                    collected.pop(field, None)
                    sources.pop(field, None)
                    provenance.pop(field, None)
            if manual_asset_changed:
                collected.pop("quote_currency", None)
                sources.pop("quote_currency", None)
                provenance.pop("quote_currency", None)
        pair_changed = bool(
            contract.operation_id == "create_setup" and existing is not None
            and explicit.get("quote_currency") and collected.get("quote_currency")
            and explicit["quote_currency"] != collected["quote_currency"]
        )
        type_changed = bool(
            contract.operation_id == "create_setup" and existing is not None
            and explicit.get("setup_type") and collected.get("setup_type")
            and explicit["setup_type"] != collected["setup_type"]
        )
        if asset_changed or pair_changed or type_changed:
            # An open proposal belongs to its original instrument and plan
            # type. Never carry financial terms or eligibility from that
            # instrument into a new confirmable card. Values explicitly
            # repeated in this turn are added below.
            invalidated = {
                "name", "entry_signal", "execution_mode", "base_amount",
                "entry", "stop_loss", "targets", "risk_profile",
                "price_currency", "min_benchmark_score", "max_benchmark_score",
                "dca_amount_mode", "dca_frequency", "dca_trigger_mode", "dca_day", "dca_month_day",
                "score_source", "low_threshold", "high_threshold",
                "low_score_percent", "mid_score_percent", "high_score_percent",
                "benchmark_zone_percents",
            }
            if contract.operation_id == "create_manual_trade_plan":
                invalidated.add("setup_id")
            if collected.get("setup_type") == "dca" and not type_changed:
                # An asset correction in a DCA draft keeps the schedule and
                # amount the user already chose. Trade entry levels and
                # signal rules belong to the old instrument and cannot move.
                invalidated.difference_update({
                    "execution_mode", "base_amount", "dca_amount_mode",
                    "dca_frequency", "dca_trigger_mode", "dca_day", "dca_month_day",
                    "score_source", "low_threshold", "high_threshold",
                    "low_score_percent", "mid_score_percent", "high_score_percent",
                    "benchmark_zone_percents",
                })
            if asset_changed or type_changed:
                invalidated.add("quote_currency")
            if type_changed:
                invalidated.add("plan_scope")
            for field in invalidated:
                collected.pop(field, None)
                sources.pop(field, None)
                provenance.pop(field, None)
        elif (contract.operation_id in {"create_setup", "update_indicator_configuration"} and existing is not None
                and explicit.get(target_field) and explicit[target_field] != collected.get(target_field)
                and "quote_currency" not in explicit):
            collected.pop("quote_currency", None)
            sources.pop("quote_currency", None)
            provenance.pop("quote_currency", None)
        if contract.operation_id == "create_setup" and user_ladder and "benchmark_zone_percents" not in user_ladder:
            collected.pop("benchmark_zone_percents", None)
            sources.pop("benchmark_zone_percents", None)
            provenance.pop("benchmark_zone_percents", None)
        collected.update(explicit)
        if explicit.get("benchmark_zone_percents") is not None:
            for legacy_field in ("low_threshold", "high_threshold", "low_score_percent",
                                 "mid_score_percent", "high_score_percent"):
                collected.pop(legacy_field, None)
                sources.pop(legacy_field, None)
                provenance.pop(legacy_field, None)
        if contract.operation_id == "create_manual_trade_plan" and collected.get("asset"):
            from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG

            catalog = DEFAULT_ASSET_CATALOG.get(str(collected["asset"]).upper()) or {}
            if catalog.get("asset_class") == "stock" and not collected.get("quote_currency"):
                collected["quote_currency"] = str(catalog.get("quote_currency") or "").upper()
                sources["quote_currency"] = "catalog_listing"
        sources.update({key: "explicit" for key in explicit})
        next_revision = (existing.state_revision + 1) if existing is not None else 1
        provenance.update({
            key: {"source": "explicit", "state_revision": next_revision}
            for key in explicit
        })
        if (contract.operation_id == "create_setup"
                and collected.get("setup_type") == "dca"
                and collected.get("dca_amount_mode") == "score_bands"
                and self.requests_smart_dca_ladder_suggestion(message)):
            suggested_ladder = (
                {"low_threshold": 26, "high_threshold": 76,
                 "low_score_percent": 150, "mid_score_percent": 100,
                 "high_score_percent": 50}
                if re.search(r"\b(?:drie|3|three|drei)\s+(?:staffels|schalen|scorebanden|bands|zones)\b", message, re.I)
                else {"benchmark_zone_percents": [150, 125, 100, 75, 50]}
            )
            if not any(field in collected for field in suggested_ladder):
                # Editable suggestion only; confirmation is still required.
                # A provider may have filled the other optional score-band
                # format before this requested suggestion was created. Keep
                # only the format the user asked FINN to suggest.
                conflicting_fields = (
                    ("benchmark_zone_percents",)
                    if "low_threshold" in suggested_ladder else
                    ("low_threshold", "high_threshold", "low_score_percent",
                     "mid_score_percent", "high_score_percent")
                )
                for field in conflicting_fields:
                    collected.pop(field, None)
                    sources.pop(field, None)
                    provenance.pop(field, None)
                collected.update(suggested_ladder)
                for field in suggested_ladder:
                    sources[field] = "requested_suggestion"
                    provenance[field] = {
                        "source": "requested_suggestion", "state_revision": next_revision,
                    }
        if "category" in accepted_inputs and collected.get("indicator"):
            definition = self._indicator_input_from_text(str(collected["indicator"]))
            if definition is not None:
                collected["indicator"] = definition["name"]
                collected["category"] = definition["category"]
                if "category" not in explicit and "category" not in sources:
                    sources["category"] = "default"
                    provenance["category"] = {"source": "default", "state_revision": next_revision}
        for key, value in (derived_inputs or {}).items():
            if (contract.operation_id == "create_manual_trade_plan"
                    and collected.get("proposal_mode") == "market_suggested"
                    and key in {"entry_type", "entry_price", "quantity", "stop_loss", "targets",
                                "level_source", "source_evidence"}
                    and key in accepted_inputs and not self._is_missing(value)):
                collected[key] = value
                sources[key] = "market_derived"
                provenance[key] = {"source": "market_derived", "state_revision": next_revision}
                continue
            if (
                contract.operation_id == "create_strategy"
                and (derived_inputs or {}).get("setup_id")
                and key in {"setup_id", "setup_type", "symbol", "timeframe"}
                and key in accepted_inputs and not self._is_missing(value)
            ):
                # The owner-scoped parent setup is the source of these fields.
                # A model must not turn a date in its name into a timeframe.
                collected[key] = self._canonical_input(key, value)
                sources[key] = "verified_parent_setup"
                provenance[key] = {"source": "verified_parent_setup", "state_revision": next_revision}
                continue
            if key in accepted_inputs and key not in collected and not self._is_missing(value) and not (
                contract.operation_id == "create_setup"
                and (asset_changed or pair_changed or type_changed)
                and key in invalidated and key not in explicit
            ):
                collected[key] = self._canonical_input(key, value)
                sources[key] = "default"
                provenance[key] = {"source": "default", "state_revision": next_revision}
        if (
            contract.operation_id == "create_setup"
            and not collected.get("quote_currency")
            and str(prior_explicit_quote or "").upper() in {"EUR", "USDT"}
        ):
            collected["quote_currency"] = str(prior_explicit_quote).upper()
            sources["quote_currency"] = "conversation_explicit"
            provenance["quote_currency"] = {
                "source": "conversation_explicit", "state_revision": next_revision,
            }
        if (
            contract.operation_id == "create_setup"
            and not collected.get("quote_currency")
            and str(verified_watchlist_quote or "").upper() in {"EUR", "USDT"}
        ):
            collected["quote_currency"] = str(verified_watchlist_quote).upper()
            sources["quote_currency"] = "verified_watchlist"
            provenance["quote_currency"] = {
                "source": "verified_watchlist", "state_revision": next_revision,
            }
        if contract.operation_id == "create_setup" and self.remove_setup_score_filter_intent(message):
            # A cancelled proposal can donate its old eligibility range via
            # derived_inputs. An explicit removal must clear that range before
            # the new proposal becomes confirmable.
            for key in ("min_benchmark_score", "max_benchmark_score"):
                collected.pop(key, None)
                sources.pop(key, None)
                provenance.pop(key, None)
        if contract.operation_id == "create_setup" and collected.get("entry_signal") is not None:
            # The requested rule is a strategy field, never setup-only.
            collected["setup_type"] = "trade"
            collected["plan_scope"] = "setup_and_strategy"
            sources["plan_scope"] = "entry_signal_contract"
            provenance["plan_scope"] = {"source": "entry_signal_contract", "state_revision": next_revision}
            for key in (
                "dca_frequency", "dca_trigger_mode", "dca_day", "dca_month_day", "dca_amount_mode",
                "score_source", "low_threshold", "high_threshold",
                "low_score_percent", "mid_score_percent", "high_score_percent",
            ):
                collected.pop(key, None)
                sources.pop(key, None)
                provenance.pop(key, None)
        if (contract.operation_id == "create_setup"
                and collected.get("setup_type") == "dca"
                and collected.get("dca_amount_mode") == "score_bands"
                and not collected.get("dca_trigger_mode")
                and not collected.get("dca_day")
                and not collected.get("dca_month_day")):
            # With no requested calendar day, Smart DCA follows the score.
            # Its frequency caps purchases per period; it does not select a
            # weekday. An explicit calendar choice remains authoritative.
            collected["dca_trigger_mode"] = "benchmark"
            sources["dca_trigger_mode"] = "default"
            provenance["dca_trigger_mode"] = {
                "source": "default", "state_revision": next_revision,
            }
        if contract.operation_id == "create_setup" and collected.get("dca_trigger_mode") == "benchmark":
            for key in ("dca_day", "dca_month_day"):
                collected.pop(key, None)
                sources.pop(key, None)
                provenance.pop(key, None)
        if contract.operation_id == "create_setup" and collected.get("plan_scope") == "setup_only":
            # A cancelled proposal may donate prior inputs through derived_inputs.
            # Apply the scope boundary after that merge so future strategy
            # amounts cannot return to a setup-only draft through correction.
            for key in self.DCA_AMOUNT_FIELDS:
                collected.pop(key, None)
                sources.pop(key, None)
                provenance.pop(key, None)
        if (contract.operation_id == "create_setup" and collected.get("setup_type") == "dca"
              and collected.get("dca_amount_mode") == "fixed"):
            collected.pop("dca_trigger_mode", None)
            sources.pop("dca_trigger_mode", None)
            provenance.pop("dca_trigger_mode", None)
            for key in ("score_source", "low_threshold", "high_threshold",
                        "low_score_percent", "mid_score_percent", "high_score_percent",
                        "benchmark_zone_percents"):
                collected.pop(key, None)
                sources.pop(key, None)
                provenance.pop(key, None)
        for key, value in (verified_target_inputs or {}).items():
            if key in {"setup_id", "strategy_id", "bot_id"} and key in accepted_inputs and not self._is_missing(value):
                collected[key] = self._canonical_input(key, value)
                sources[key] = "verified_owner_target"
                provenance[key] = {"source": "verified_owner_target", "state_revision": next_revision}
        context = conversation_context or {}
        verified_context = dict(context.get("last_verified_context") or {})
        resolved_context = dict(verified_context.get("resolved_entities") or {})
        operation_entity_type = next(
            (
                entity
                for entity in ("setup", "strategy", "bot")
                if contract.operation_id.endswith(entity)
            ),
            "",
        )
        recent_action_results = dict(context.get("recent_action_results") or {})
        action_result = dict(
            recent_action_results.get(operation_entity_type)
            or context.get("previous_action_result")
            or {}
        )
        action_entity_type = str(action_result.get("entity_type") or "")
        action_entity_id = action_result.get("entity_id")
        if action_entity_type == "setup" and action_entity_id is not None:
            resolved_context.setdefault("setup_id", action_entity_id)
        elif action_entity_type == "strategy" and action_entity_id is not None:
            resolved_context.setdefault("strategy_id", action_entity_id)
        elif action_entity_type == "bot" and action_entity_id is not None:
            resolved_context.setdefault("bot_id", action_entity_id)
        parent_entity_type = str(action_result.get("parent_entity_type") or "")
        parent_entity_id = action_result.get("parent_entity_id")
        if parent_entity_type == "setup" and parent_entity_id is not None:
            resolved_context.setdefault("setup_id", parent_entity_id)
        elif parent_entity_type == "strategy" and parent_entity_id is not None:
            resolved_context.setdefault("strategy_id", parent_entity_id)
        # Result lineage may only fill a slot exposed by this action contract.
        # This keeps required-input semantics registry-owned while allowing a
        # new natural-language turn to continue the immediately prior action.
        for field in ("setup_id", "strategy_id", "bot_id"):
            if (field in accepted_inputs and not self._is_missing(resolved_context.get(field))
                    and not (field == "strategy_id" and existing is not None and existing.target_choice_required)):
                collected.setdefault(field, resolved_context[field])
                sources.setdefault(field, "context")
        # A confirmed action result is stronger evidence than a selector's
        # extraction or an older guided draft. Restrict this override to the
        # linked strategy slot of bot creation.
        if contract.operation_id == "create_bot":
            value = (verified_action_inputs or {}).get("strategy_id")
            if "strategy_id" in accepted_inputs and not self._is_missing(value):
                collected["strategy_id"] = self._canonical_input("strategy_id", value)
                sources["strategy_id"] = "verified_action_result"
                provenance["strategy_id"] = {
                    "source": "verified_action_result", "state_revision": next_revision,
                }
        mixed_trade_currencies = (
            contract.operation_id == "create_strategy"
            and (
                self._explicit_trade_price_currency(message) == "MIXED"
                or (
                    explicit.get("price_currency") in {"EUR", "USD", "USDT"}
                    and existing is not None
                    and existing.collected_inputs.get("price_currency") in {"EUR", "USD", "USDT"}
                    and explicit["price_currency"] != existing.collected_inputs["price_currency"]
                )
            )
        )
        if mixed_trade_currencies:
            # Values from different quotes cannot share one strategy. Discard
            # all price levels and collect them again in one declared unit.
            for field in ("entry", "stop_loss", "targets", "price_currency"):
                collected.pop(field, None)
                sources.pop(field, None)
                provenance.pop(field, None)
        missing = [
            field
            for field in contract.required_inputs_for(collected)
            if self._is_missing(collected.get(field))
        ]
        is_canonical_context = context.get("conversation_state_version") == self.CONTEXT_STATE_VERSION
        resolved_entities = dict(existing.resolved_entities) if existing is not None else {}
        target_entities = dict(existing.target_entities) if existing is not None else {}
        resolved_entities.update(
            {
                key: value
                for key, value in {
                    "asset": contract_asset or resolved_context.get("asset") or (None if is_canonical_context else context.get("resolved_asset")),
                    "setup_id": resolved_context.get("setup_id") or (None if is_canonical_context else context.get("resolved_setup_id")),
                    "strategy_id": resolved_context.get("strategy_id") or (None if is_canonical_context else context.get("resolved_strategy_id")),
                    "bot_id": resolved_context.get("bot_id") or (None if is_canonical_context else context.get("resolved_bot_id")),
                }.items()
                if value is not None
            }
        )
        if contract.operation_id in {"watchlist_add", "watchlist_remove"}:
            target_asset = collected.get("asset")
            if target_asset:
                target_entities["asset"] = target_asset
        return FinnV2OperationState(
            operation_id=contract.operation_id,
            contract_version=contract.version,
            state_revision=next_revision,
            collected_inputs=collected,
            input_sources=sources,
            input_provenance=provenance,
            resolved_entities=resolved_entities,
            target_entities=target_entities,
            target_choice_required=bool(existing.target_choice_required) if existing is not None else False,
            setup_options=(list(existing.setup_options) if existing is not None
                           and not (manual_asset_changed or manual_quote_changed) else []),
            missing_required_inputs=missing,
            next_missing_input=missing[0] if missing else None,
            status="collecting" if missing else "complete",
            open_proposal_id=context.get("open_proposal_id"),
            previous_verified_response_id=(
                verified_context.get("verified_response_id")
                or (None if is_canonical_context else context.get("last_verified_response_id"))
            ),
            previous_verified_conclusion=(
                verified_context.get("conclusion")
                or (None if is_canonical_context else context.get("last_verified_conclusion"))
            ),
            previous_evidence_refs=list(
                verified_context.get("evidence_refs")
                or ([] if is_canonical_context else context.get("last_evidence_refs"))
                or []
            ),
        )

    @staticmethod
    def pending_operation_id(context: Mapping[str, object]) -> Optional[str]:
        # The typed state supersedes the legacy compatibility field for every
        # newly created conversation.  Historical contexts still fall back to
        # ``operation_state`` until they are naturally rewritten.
        raw = FinnV2OperationStateService._guided_state_payload(context)
        if not isinstance(raw, dict) or context.get("open_proposal_id"):
            return None
        try:
            state = FinnV2OperationState.parse_obj(raw)
        except (TypeError, ValueError):
            return None
        return state.operation_id if state.missing_required_inputs else None

    @staticmethod
    def clarification_choice_options(
        field: Optional[str], *, operation_id: Optional[str], locale: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Return bounded, server-approved replies for the question being asked.

        The visible response and its options share the same requested slot.
        Free text remains available; these are suggestions, not inputs or
        authorization to save a proposal.
        """
        if operation_id not in {"create_setup", "create_manual_trade_plan"}:
            return []
        language = str(locale or "nl").split("-")[0].lower()
        if field == "setup_type" and operation_id == "create_setup":
            return [{"label": value, "reply": value} for value in ("Trade", "DCA")]
        if field == "timeframe" and operation_id == "create_setup":
            return [{"label": value, "reply": value} for value in ("1D", "4H")]
        if field == "quote_currency":
            return [{"label": value, "reply": value} for value in ("EUR", "USDT")]
        if field == "dca_frequency" and operation_id == "create_setup":
            labels = {
                "nl": ("Dagelijks", "Wekelijks", "Maandelijks"),
                "en": ("Daily", "Weekly", "Monthly"),
                "de": ("Täglich", "Wöchentlich", "Monatlich"),
            }.get(language, ("Dagelijks", "Wekelijks", "Maandelijks"))
            return [{"label": value, "reply": value} for value in labels]
        return []

    @staticmethod
    def clarification_question(
        field: Optional[str], *, contract: Optional[OperationContract] = None,
        collected_inputs: Optional[Mapping[str, object]] = None, locale: Optional[str] = None,
    ) -> str:
        collected = collected_inputs or {}
        operation_id = contract.operation_id if contract is not None else None
        language = str(locale or "nl").split("-")[0].lower()
        if operation_id == "save_trader_profile" and field == "profile_fields":
            return {
                "nl": "Wat wil je naast je ingevulde keuzes aan je profiel toevoegen: rustig opbouwen, conservatief, of een maximale inzet per idee? Kies één antwoord, bijvoorbeeld 'maximaal 5% per idee'.",
                "en": "What would you add alongside the choices you already saved: build steadily, conservative, or a maximum amount per idea? Reply with one choice, for example 'at most 5% per idea'.",
                "de": "Was möchtest du zusätzlich zu deinen gespeicherten Angaben ergänzen: ruhig aufbauen, konservativ oder eine Obergrenze pro Idee? Antworte mit einer Wahl, zum Beispiel 'maximal 5% pro Idee'.",
            }.get(language, "Wat wil je naast je ingevulde keuzes aan je profiel toevoegen: rustig opbouwen, conservatief, of een maximale inzet per idee? Kies één antwoord, bijvoorbeeld 'maximaal 5% per idee'.")
        if operation_id == "create_manual_trade_plan":
            asset = str(collected.get("asset") or "").upper()
            manual_questions = {
                "asset": ("Voor welke asset wil je het handmatige tradeplan?", "Which asset is this manual trade plan for?", "Für welchen Vermögenswert ist der manuelle Tradeplan?"),
                "quote_currency": (f"Welke notering kies je voor {asset}: {asset}/EUR of {asset}/USDT?", f"Which {asset} pair do you choose: {asset}/EUR or {asset}/USDT?", f"Welches {asset}-Paar wählst du: {asset}/EUR oder {asset}/USDT?"),
                "direction": ("Is dit een long- of short-plan?", "Is this a long or short plan?", "Ist dies ein Long- oder Short-Plan?"),
                "entry_type": ("Wil je een geplande limietinstap?", "Do you want a planned limit entry?", "Möchtest du einen geplanten Limit-Einstieg?"),
                "entry_price": ("Bij welke koers wil je de limietinstap plannen?", "At which price do you plan the limit entry?", "Bei welchem Kurs planst du den Limit-Einstieg?"),
                "quantity": (f"Welke hoeveelheid {asset or 'van de asset'} wil je plannen?", f"What quantity of {asset or 'the asset'} do you plan?", f"Welche Menge {asset or 'des Vermögenswerts'} planst du?"),
                "stop_loss": ("Bij welke koers ligt de stoploss?", "At which price is the stop loss?", "Bei welchem Kurs liegt der Stop-Loss?"),
                "targets": ("Welke koersdoelen wil je opnemen?", "Which price targets do you want to include?", "Welche Kursziele möchtest du aufnehmen?"),
                "risk_budget_quote": ("Wat is je maximale geplande verlies voor deze trade, in de gekozen koersvaluta?", "What is your maximum planned loss for this trade in the selected quote currency?", "Wie hoch ist dein maximal geplanter Verlust für diesen Trade in der gewählten Kurswährung?"),
            }
            if field in manual_questions:
                return manual_questions[field][{"nl": 0, "en": 1, "de": 2}.get(language, 0)]
        if field == "quote_currency" and operation_id == "update_indicator_configuration":
            return {
                "en": "Which trading pair should this indicator change apply to: EUR or USDT?",
                "de": "Für welches Handelspaar gilt diese Indikatoränderung: EUR oder USDT?",
            }.get(language, "Voor welk handelspaar wil je deze indicator wijzigen: EUR of USDT?")
        if field == "quote_currency" and operation_id == "watchlist_add":
            asset = str(collected.get("asset") or "").upper()
            return {
                "en": f"Which {asset} listing should I add to your watchlist: {asset}/EUR or {asset}/USDT?",
                "de": f"Welche {asset}-Notierung soll ich zur Watchlist hinzufügen: {asset}/EUR oder {asset}/USDT?",
            }.get(language, f"Welke {asset}-notering wil je toevoegen aan je watchlist: {asset}/EUR of {asset}/USDT?")
        if language in {"en", "de"}:
            localized = {
                "en": {
                    "name": "What short name would you like to give this proposal?",
                    "symbol": "Which asset is this setup for?",
                    "quote_currency": "Which exact trading pair do you want for this crypto plan: EUR or USDT? This choice also sets its chart and price levels.",
                    "setup_type": "Would you like a trade setup or a DCA setup?",
                    "timeframe": "Which analysis timeframe should this setup use, for example 1D (daily chart) or 4H (four-hour chart)? This does not set how often DCA buys occur; I will ask that separately.",
                    "dca_frequency": "How often would you like to buy: daily, weekly or monthly?",
                    "dca_day": "On which weekday would you like to buy?",
                    "dca_trigger_mode": "Use a fixed buying day, or buy at most once per period when your complete benchmark score is available?",
                    "dca_month_day": "On which day of the month would you like to buy?",
                    "dca_amount_mode": "Should each scheduled purchase use the same amount, or should Smart DCA adjust it using your total benchmark score?",
                    "min_investment": "What minimum amount would you like to set for this setup?",
                    "score_source": "Should Smart DCA use your total market, macro and technical benchmark score?",
                    "low_threshold": "Below which total score does the low Smart DCA band apply?",
                    "high_threshold": "From which total score does the high Smart DCA band apply?",
                    "low_score_percent": "What percentage of the base amount applies at a low score?",
                    "mid_score_percent": "What percentage of the base amount applies at a middle score?",
                    "high_score_percent": "What percentage of the base amount applies at a high score?",
                    "setup_id": "Which existing setup do you mean?",
                    "strategy_id": "Which existing strategy do you mean?",
                    "bot_id": "Which existing Paper bot do you mean?",
                    "execution_mode": "Would you like a fixed amount or a custom curve?",
                    "price_currency": "Which currency are the entry, stop-loss and target prices in: EUR, USD or USDT?",
                    "base_amount": "What amount would you like to use per execution?",
                    "entry": "At what price would you enter?",
                    "stop_loss": "Where would you place the stop-loss?",
                    "targets": "Which price targets would you use?",
                    "risk_profile": "Which risk style would you use: cautious, balanced or aggressive?",
                    "budget_total_eur": "What total budget limit would you set for this Paper bot?",
                    "paper_initial_cash_eur": "How much separate virtual Paper starting capital would you set?",
                    "category": "Which category is this indicator in: market, macro or technical?",
                    "indicator": "Which indicator would you like to configure?",
                    "proposal_id": "Which exact proposal would you like to confirm or execute?",
                    "asset": "Which asset would you like to add to your watchlist?",
                    "requested_change": "What would you like to improve about your trading approach?",
                    "changed_fields": "What would you like to change in this saved item?",
                },
                "de": {
                    "name": "Welchen kurzen Namen soll dieser Vorschlag bekommen?",
                    "symbol": "Für welchen Vermögenswert ist dieses Setup gedacht?",
                    "quote_currency": "Welches genaue Handelspaar möchtest du für diesen Krypto-Plan: EUR oder USDT? Diese Wahl bestimmt auch Chart und Kursniveaus.",
                    "setup_type": "Möchtest du ein Trade- oder DCA-Setup erstellen?",
                    "timeframe": "Welches Analyse-Zeitfenster soll dieses Setup verwenden, zum Beispiel 1D (Tageschart) oder 4H (Vier-Stunden-Chart)? Das legt nicht fest, wie oft DCA kauft; danach frage ich getrennt.",
                    "dca_frequency": "Wie oft möchtest du kaufen: täglich, wöchentlich oder monatlich?",
                    "dca_day": "An welchem Wochentag möchtest du kaufen?",
                    "dca_trigger_mode": "Möchtest du einen festen Kauftag oder höchstens einen Kauf pro Zeitraum bei verfügbarem vollständigem Benchmark-Score?",
                    "dca_month_day": "An welchem Tag im Monat möchtest du kaufen?",
                    "dca_amount_mode": "Soll jeder geplante Kauf denselben Betrag verwenden oder soll Smart DCA ihn anhand deines gesamten Benchmark-Scores anpassen?",
                    "min_investment": "Welchen Mindestbetrag möchtest du für dieses Setup festlegen?",
                    "score_source": "Soll Smart DCA deinen gesamten Markt-, Makro- und Technik-Score verwenden?",
                    "low_threshold": "Unter welchem Gesamtscore gilt die niedrige Smart-DCA-Stufe?",
                    "high_threshold": "Ab welchem Gesamtscore gilt die hohe Smart-DCA-Stufe?",
                    "low_score_percent": "Welcher Prozentsatz des Basisbetrags gilt bei niedrigem Score?",
                    "mid_score_percent": "Welcher Prozentsatz des Basisbetrags gilt bei mittlerem Score?",
                    "high_score_percent": "Welcher Prozentsatz des Basisbetrags gilt bei hohem Score?",
                    "setup_id": "Welches bestehende Setup meinst du?",
                    "strategy_id": "Welche bestehende Strategie meinst du?",
                    "bot_id": "Welchen bestehenden Paper-Bot meinst du?",
                    "execution_mode": "Möchtest du einen festen Betrag oder eine eigene Kurve?",
                    "price_currency": "In welcher Währung gelten Einstieg, Stop-Loss und Kursziele: EUR, USD oder USDT?",
                    "base_amount": "Welchen Betrag möchtest du pro Ausführung einsetzen?",
                    "entry": "Bei welchem Kurs möchtest du einsteigen?",
                    "stop_loss": "Wo möchtest du den Stop-Loss setzen?",
                    "targets": "Welche Kursziele möchtest du verwenden?",
                    "risk_profile": "Welchen Risikostil möchtest du: vorsichtig, ausgewogen oder offensiv?",
                    "budget_total_eur": "Welche gesamte Budgetgrenze soll dieser Paper-Bot haben?",
                    "paper_initial_cash_eur": "Wie hoch soll das separate virtuelle Paper-Startkapital sein?",
                    "category": "Zu welcher Kategorie gehört dieser Indikator: Markt, Makro oder Technik?",
                    "indicator": "Welchen Indikator möchtest du einrichten?",
                    "proposal_id": "Welchen Vorschlag möchtest du genau bestätigen oder ausführen?",
                    "asset": "Welchen Vermögenswert möchtest du zur Watchlist hinzufügen?",
                    "requested_change": "Was möchtest du an deiner Handelsweise verbessern?",
                    "changed_fields": "Was möchtest du an diesem gespeicherten Eintrag ändern?",
                },
            }
            return localized[language].get(field or "", {
                "en": "Which detail would you like to set for this proposal?",
                "de": "Welches Detail möchtest du für diesen Vorschlag festlegen?",
            }[language])
        if field == "changed_fields":
            return {
                "update_setup": "Wat wil je aan deze setup wijzigen?",
                "update_strategy": "Wat wil je aan deze strategie wijzigen?",
                "update_bot": "Wat wil je aan deze paper-bot wijzigen?",
            }.get(operation_id, "Wat wil je precies wijzigen?")
        if field == "name":
            if operation_id == "create_bot":
                return "Welke korte naam wil je voor deze paper-bot gebruiken?"
            if operation_id == "create_strategy":
                return "Welke korte naam wil je voor deze strategie gebruiken?"
        questions = {
            "name": (
                f"Welke naam wil je deze {str(collected.get('symbol') or '').upper()}-setup geven?"
                if operation_id == "create_setup" and collected.get("symbol")
                else "Welke korte naam wil je voor deze setup gebruiken?"
            ),
            "symbol": "Voor welke asset wil je deze setup precies voorbereiden?",
            "quote_currency": "Welk handelspaar wil je voor dit cryptoplan gebruiken: EUR of USDT? Dit bepaalt ook de grafiek en de valuta van koersniveaus.",
            "setup_type": "Wil je een trade- of DCA-setup voorbereiden?",
            "timeframe": "Welk analysetijdsframe wil je voor deze setup gebruiken, bijvoorbeeld 1D (daggrafiek) of 4H (vieruursgrafiek)? Dit bepaalt niet hoe vaak je DCA koopt; dat vraag ik apart.",
            "dca_frequency": "Hoe vaak wil je volgens deze DCA-setup aankopen: dagelijks, wekelijks of maandelijks?",
            "dca_day": "Op welke weekdag wil je volgens deze DCA-setup aankopen?",
            "dca_trigger_mode": "Wil je een vaste koopdag, of maximaal één aankoop per periode zodra je volledige benchmarkscore beschikbaar is?",
            "dca_month_day": "Op welke dag van de maand wil je volgens deze DCA-setup aankopen?",
            "dca_amount_mode": "Wil je bij elke geplande aankoop hetzelfde bedrag, of Smart DCA waarbij je totale benchmarkscore het bedrag aanpast?",
            "min_investment": "Welk minimumbedrag wil je voor deze setup vastleggen?",
            "score_source": "Wil je je totale benchmarkscore van markt, macro en technisch als bron voor deze Smart DCA gebruiken?",
            "low_threshold": "Vanaf welke totaalscore begint de middelste Smart-DCA-band? Bijvoorbeeld 26 als de lage band 0–25 is.",
            "high_threshold": "Vanaf welke totaalscore geldt de hoge Smart-DCA-band?",
            "low_score_percent": "Welk percentage van het basisbedrag wil je bij een lage score gebruiken?",
            "mid_score_percent": "Welk percentage van het basisbedrag wil je bij een middenscore gebruiken?",
            "high_score_percent": "Welk percentage van het basisbedrag wil je bij een hoge score gebruiken?",
            "setup_id": "Welke bestaande setup bedoel je?",
            "strategy_id": "Welke bestaande strategie bedoel je?",
            "bot_id": "Welke bestaande paper-bot bedoel je?",
            "execution_mode": "Wil je bij elke aankoop een vast bedrag gebruiken, of een bedrag volgens een eigen curve?",
            "price_currency": "In welke valuta gelden je instapkoers, stop-loss en koersdoel: EUR, USD of USDT?",
            "base_amount": "Welk bedrag wil je per uitvoering inzetten?",
            "entry": "Bij welke koers wil je instappen?",
            "stop_loss": "Waar wil je je stop-loss zetten?",
            "targets": "Welke koersdoelen wil je gebruiken?",
            "risk_profile": "Welke risicostijl wil je gebruiken: voorzichtig, gebalanceerd of offensief?",
            "budget_total_eur": "Welke totale budgetlimiet wil je voor deze paper-bot instellen?",
            "paper_initial_cash_eur": "Hoeveel afzonderlijk virtueel Paper-startkapitaal wil je instellen?",
            "category": "In welke categorie hoort deze indicator: markt, macro of technisch?",
            "indicator": "Welke indicator wil je instellen?",
            "proposal_id": "Welk voorstel wil je precies bevestigen of uitvoeren?",
            "asset": "Welke asset wil je aan je watchlist toevoegen?",
            "requested_change": "Wat wil je precies aan je manier van handelen verbeteren?",
        }
        return questions.get(field or "", "Welk ontbrekend detail wil je voor dit voorstel vastleggen?")

    def cancel(
        self,
        *,
        operation_id: str,
        conversation_context: Optional[Mapping[str, object]],
    ) -> Optional[FinnV2OperationState]:
        """Return a terminal typed state without executing or deleting data."""
        try:
            contract = self._registry_contract(operation_id)
        except ValueError:
            return None
        existing = self._existing_state(contract, conversation_context or {})
        if existing is None:
            return None
        return existing.copy(
            update={
                "missing_required_inputs": [],
                "next_missing_input": None,
                "open_proposal_id": None,
                "status": "cancelled",
            }
        )

    @staticmethod
    def is_cancel_intent(message: str) -> bool:
        text = str(message or "").strip().casefold()
        if re.search(r"\bstop[- ]?loss\b", text):
            return False
        return bool(re.fullmatch(
            r"(?:annuleer|annuleren|cancel)(?:\s+(?:dit|deze|het|the|voorstel|proposal))*[.!?]?|"
            r"(?:stop|stoppen)(?:\s+(?:met\s+)?(?:dit|deze|hiermee|strategie|strategy|flow|maar|please|aub))*[.!?]?",
            text,
        ))

    @staticmethod
    def _registry_contract(operation_id: str) -> OperationContract:
        from backend.domain.finn_v2_operation_registry import FinnV2OperationRegistry

        return FinnV2OperationRegistry().require_supported(operation_id)

    def _existing_state(self, contract: OperationContract, context: Mapping[str, object]) -> Optional[FinnV2OperationState]:
        raw = self._guided_state_payload(context)
        if not isinstance(raw, dict):
            return None
        try:
            state = FinnV2OperationState.parse_obj(raw)
        except (TypeError, ValueError):
            return None
        if state.operation_id != contract.operation_id or state.contract_version != contract.version:
            return None
        # A completed/proposed action is historical context, not an active
        # guided draft. Reusing it made a fresh RSI request inherit an older
        # DXY proposal because both share the indicator operation contract.
        revision = dict(context.get("proposal_revision") or {})
        if (
            revision.get("proposal_id") == state.open_proposal_id
            and revision.get("operation_id") == contract.operation_id
            and state.status == "proposed"
            and not state.missing_required_inputs
        ):
            return state
        if not state.missing_required_inputs or state.status != "collecting":
            return None
        return state

    @classmethod
    def _guided_state_payload(cls, context: Mapping[str, object]) -> object:
        """Read the legacy field only from planless historical conversations."""
        if context.get("conversation_state_version") == cls.CONTEXT_STATE_VERSION:
            return context.get("active_guided_operation")
        return context.get("active_guided_operation") or context.get("operation_state")

    def explicit_inputs(
        self,
        *,
        contract: OperationContract,
        message: str,
        explicit_asset: Optional[str],
        continuation: bool = False,
        requested_slot: Optional[str] = None,
        known_setup_type: Optional[str] = None,
    ) -> dict[str, object]:
        text = str(message or "").strip()
        lowered = text.casefold()
        values: dict[str, object] = {}
        accepted_inputs = set(contract.input_fields)
        if "environment" in accepted_inputs:
            has_live = bool(re.search(r"\b(?:live|echte?\s+(?:broker|rekening|portfolio))\b", lowered))
            has_paper = bool(re.search(r"\b(?:paper|virtuele?\s+portfolio)\b", lowered))
            if has_live != has_paper:
                values["environment"] = "live" if has_live else "paper"
        # A short reply belongs to the one persisted requested slot. A setup
        # name has no keyword and must not be reclassified as a fresh request.
        if continuation and requested_slot in accepted_inputs and text:
            slot_value = self._requested_slot_value(
                field=str(requested_slot), text=text, contract=contract
            )
            if slot_value is not None:
                values[str(requested_slot)] = slot_value
                if self._is_short_slot_answer(text, requested_slot=str(requested_slot)):
                    if contract.operation_id == "create_strategy" and "price_currency" in accepted_inputs:
                        currency = self._explicit_trade_price_currency(text)
                        if not currency and requested_slot in {"entry", "stop_loss", "targets"}:
                            currency = self._currency_token(text)
                        if currency:
                            values["price_currency"] = currency
                    return values
        if contract.operation_id == "create_setup":
            pair = requested_catalog_trading_pair(text)
            if pair is not None:
                values["symbol"], values["quote_currency"] = pair
            elif market_variant := re.search(
                r"\b(?:euro|eur|usdt|tether)(?:[ -]?(?:variant|paar|pair|notering))\b|"
                r"\b(?:variant|paar|pair|notering)\s+(?:in\s+)?(?:euro|eur|usdt|tether)\b",
                text, re.IGNORECASE,
            ):
                # A named market variant is an explicit quote choice even if
                # the user does not spell the slash pair. A euro investment
                # amount alone is intentionally excluded.
                quote = self._requested_slot_value(
                    field="quote_currency", text=market_variant.group(0), contract=contract,
                )
                if quote is not None:
                    values["quote_currency"] = quote
        if contract.operation_id == "create_manual_trade_plan":
            values.update(self._manual_trade_inputs(text))
        if contract.operation_id in {"watchlist_add", "watchlist_remove"}:
            from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
            from backend.services.watchlist_conversation_service import replacement_mentions

            replacement = replacement_mentions(text, DEFAULT_ASSET_CATALOG) if contract.operation_id == "watchlist_add" else None
            if replacement:
                target = replacement["target"]
                values["asset"] = target["symbol"]
                if target["quote_currency"]:
                    values["quote_currency"] = target["quote_currency"]
            else:
                pair = requested_catalog_trading_pair(text)
                if pair is not None:
                    values["asset"], values["quote_currency"] = pair
            if contract.operation_id == "watchlist_remove" and re.search(
                r"\b(?:oude\s+basisnotering|zonder\s+handelspaar|legacy\s+base\s+listing)\b",
                text, re.I,
            ):
                values["legacy_market_only"] = True
        if contract.operation_id == "update_indicator_configuration":
            pair = self._explicit_indicator_action_pair(text)
            if pair is not None:
                values["asset"], values["quote_currency"] = pair
        if explicit_asset:
            for field in {"asset", "symbol"}.intersection(accepted_inputs):
                if field not in values:
                    values[field] = explicit_asset
        # Clarification owns a single free-text slot. Only a reply to an
        # existing clarification flow may fill it; the initial vague request
        # must remain eligible for the focused question.
        if continuation and "requested_change" in accepted_inputs and text:
            values["requested_change"] = text
        # A structured selector or a caller may provide a compact typed object
        # in a follow-up. Promote only fields already declared by this contract;
        # no operation-specific field list is maintained here.
        structured = self._structured_changed_fields(text)
        for field in accepted_inputs:
            if field in structured and not self._is_missing(structured[field]):
                values[field] = self._canonical_input(field, structured[field])
        for field in contract.required_inputs:
            if not field.endswith("_id") or field in values:
                continue
            label = re.escape(field[:-3]).replace("_", r"\s*")
            identifier = re.search(
                rf"\b{label}(?:\s*(?:id|nummer|number)\s*#?|\s*#)\s*((?!0\d)\d+)\b",
                text,
                re.IGNORECASE,
            )
            if identifier is None:
                identifier = re.fullmatch(
                    rf"(?:deactiveer|deactivate|deaktiviere|verwijder|delete|loesche|lösche|wijzig|update|"
                    rf"change|aktualisiere)\s+(?:de|het|the|den|die|das)?\s*{label}\s+((?!0\d)\d+)[.!?]?",
                    text.strip(),
                    re.IGNORECASE,
                )
            if identifier:
                values[field] = int(identifier.group(1))
        if {"indicator", "category"}.intersection(accepted_inputs):
            indicator = self._indicator_input_from_text(text)
            if indicator is not None:
                if "indicator" in accepted_inputs:
                    values.setdefault("indicator", indicator["name"])
                if "category" in accepted_inputs:
                    values.setdefault("category", indicator["category"])
        if "name" in accepted_inputs:
            named = self._name_input_from_text(text)
            if named:
                values.setdefault("name", named)
        if contract.operation_id == "explain_financial_concept" and "concept" in accepted_inputs:
            concepts = {
                "dollar cost averaging": "dollar cost averaging", "dca": "DCA",
                "relative strength index": "RSI", "rsi": "RSI", "macd": "MACD", "atr": "ATR",
            }
            normalized_concepts = lowered.replace("-", " ")
            for term, concept in concepts.items():
                if term in normalized_concepts:
                    values.setdefault("concept", concept)
                    break
        if "changed_fields" in accepted_inputs:
            changes = self._natural_changed_fields(text, contract=contract)
            if contract.operation_id == "update_indicator_configuration" and re.search(
                r"\b(?:deactivate|disable|turn\s+off|deaktiviere|deaktivier|ausschalt)\w*\b",
                lowered,
            ):
                changes = {"enabled": False}
            if changes:
                values.setdefault("changed_fields", changes)
        if contract.operation_id == "create_setup":
            dca_context = str(known_setup_type or "").casefold() == "dca"
            trade_context = str(known_setup_type or values.get("setup_type") or "").casefold() == "trade"
            if trade_context and "base_amount" in accepted_inputs and "base_amount" not in values:
                # A continuation may supply the amount without repeating the
                # crossing rule. Require an execution label so an SMA period
                # or a price level cannot become the purchase amount.
                trade_amount = re.search(
                    r"\b(?:vast(?:e)?|fixed)\s+(?:uitvoering|aankoop|execution|trade)\s+"
                    r"(?:van|of|voor|for)?\s*(?:€|eur)\s*(\d+(?:[.,]\d+)?)\b",
                    lowered,
                )
                if trade_amount:
                    values["base_amount"] = self._numeric_value(trade_amount.group(1))
                    values.setdefault("execution_mode", "fixed")
            recurring_schedule = re.search(
                r"\b(?:daily|dagelijks|iedere dag|elke dag|every day|jeden tag|taeglich|täglich|"
                r"weekly|wekelijks|iedere week|elke week|every week|jede woche|wöchentlich|woechentlich|"
                r"monthly|maandelijks|iedere maand|elke maand|every month|jeden monat|monatlich|"
                r"per\s+(?:dag|week|maand|day|month))\b",
                lowered,
            )
            recurring_investment = bool(recurring_schedule) and bool(re.search(
                r"\b(?:iedere|elke|every|jede|jeden|invest\w*|beleg\w*|aankop\w*|koop\w*|buy\w*|euro)\b|€",
                lowered,
            ))
            if "dca" in lowered or recurring_investment:
                values["setup_type"] = "dca"
            else:
                setup_type = FinnV2SetupInputCatalog.setup_type_from_text(text)
                if setup_type:
                    values["setup_type"] = setup_type
            # Keep multi-word locale introducers ahead of their shorter
            # components. Word boundaries prevent ``name`` matching inside
            # German ``namens`` or an unrelated user-supplied word.
            if values.get("name"):
                values["name"] = FinnV2SetupInputCatalog.display_name(
                    self._trim_setup_name_clause(str(values["name"]))
                )
            ignored_names = (str(values.get("name") or ""),)
            named_timeframe = FinnV2SetupInputCatalog.explicit_chart_timeframe_from_text(
                text, ignored_names=ignored_names,
            )
            timeframe = named_timeframe or FinnV2SetupInputCatalog.timeframe_from_text(
                text, ignored_names=ignored_names,
            )
            explicit_chart_timeframe = bool(named_timeframe)
            if (
                (values.get("setup_type") == "dca" or dca_context)
                and recurring_schedule
                and not explicit_chart_timeframe
            ):
                # Daily/weekly/monthly describes the DCA cadence unless the
                # user explicitly supplies a chart timeframe as well.
                timeframe = None
            if timeframe:
                values["timeframe"] = timeframe
            if "entry_signal" in accepted_inputs:
                signal = explicit_entry_signal_from_text(text)
                if signal is not None:
                    values["entry_signal"] = signal
                    values["setup_type"] = "trade"
                    values["plan_scope"] = "setup_and_strategy"
                    values.setdefault("timeframe", signal["timeframe"])
                    for key, value in self._strategy_trade_inputs(text).items():
                        if key in accepted_inputs:
                            values[key] = value
                    if re.search(r"\b(?:fixed|vast(?:e)?)\b", lowered):
                        values["execution_mode"] = "fixed"
                    if "base_amount" not in values:
                        amount = re.search(r"\b(?:koop|buy|kauf\w*)\s*(?:voor\s*)?(?:€|eur)\s*(\d+(?:[.,]\d+)?)", lowered)
                        if amount is None:
                            amount = re.search(r"(?:€|eur)\s*(\d+(?:[.,]\d+)?)\s+per\s+(?:aankoop|uitvoering|trade)", lowered)
                        if amount:
                            values["base_amount"] = self._numeric_value(amount.group(1))
                            if not re.search(r"\b(?:variabel|variable|custom|afhankelijk van (?:de )?score)\b", lowered):
                                values.setdefault("execution_mode", "fixed")
                    currency = self._explicit_trade_price_currency(text)
                    if currency and currency != "MIXED":
                        values["price_currency"] = currency
            # The registry exposes this conditional slot for create_setup, but
            # cadence words are inputs only after the user selected a DCA
            # setup. A market's daily trend must not become a DCA schedule.
            if (values.get("setup_type") == "dca" or dca_context) and "dca_frequency" in accepted_inputs:
                frequency = next(
                    (
                        canonical
                        for token, canonical in (
                            ("daily", "daily"), ("dagelijks", "daily"), ("dagelijkse", "daily"),
                            ("every day", "daily"), ("iedere dag", "daily"), ("elke dag", "daily"),
                            ("jeden tag", "daily"),
                            ("taeglich", "daily"), ("taegliche", "daily"), ("taegliches", "daily"),
                            ("täglich", "daily"),
                            ("weekly", "weekly"), ("wekelijks", "weekly"), ("wekelijkse", "weekly"),
                            ("every week", "weekly"), ("iedere week", "weekly"), ("elke week", "weekly"),
                            ("jede woche", "weekly"),
                            ("wöchentlich", "weekly"), ("woechentlich", "weekly"),
                            ("monthly", "monthly"), ("maandelijks", "monthly"),
                            ("every month", "monthly"), ("iedere maand", "monthly"), ("elke maand", "monthly"),
                            ("jeden monat", "monthly"),
                            ("monatlich", "monthly"),
                        )
                        if re.search(rf"\b{token}\b", lowered)
                    ),
                    None,
                )
                if frequency:
                    values["dca_frequency"] = frequency
                if not frequency:
                    period = re.search(
                        r"\b(?:aanko\w*|koop\w*|buy\w*|purchase\w*|keer|times?|mal)\b"
                        r"[^.!?;]{0,45}\bper\s+(dag|week|maand|day|month)\b",
                        lowered,
                    )
                    if period:
                        values["dca_frequency"] = {
                            "dag": "daily", "day": "daily", "week": "weekly",
                            "maand": "monthly", "month": "monthly",
                        }[period.group(1)]
                weekday_match = re.search(
                    r"\b(monday|maandag|montag|tuesday|dinsdag|dienstag|wednesday|woensdag|mittwoch|"
                    r"thursday|donderdag|donnerstag|friday|vrijdag|freitag|saturday|zaterdag|samstag|"
                    r"sunday|zondag|sonntag)(?:s)?\b",
                    lowered,
                )
                if weekday_match and "dca_day" in accepted_inputs:
                    values["dca_day"] = self._requested_slot_value(
                        field="dca_day", text=weekday_match.group(1), contract=contract
                    )
                    values.setdefault("dca_frequency", "weekly")
                month_day_match = re.search(
                    r"\b(?:day|dag|tag)\s+(?:of\s+the\s+month|van\s+de\s+maand|des\s+monats)?\s*(\d{1,2})\b",
                    lowered,
                )
                if month_day_match is None:
                    month_day_match = re.search(
                        r"\b(?:elke|iedere|every)\s+(\d{1,2})(?:e|ste|de|st|nd|rd|th)\b"
                        r"(?:\s+van\s+de\s+maand|\s+of\s+the\s+month)?",
                        lowered,
                    )
                if month_day_match and "dca_month_day" in accepted_inputs:
                    values["dca_month_day"] = self._requested_slot_value(
                        field="dca_month_day", text=month_day_match.group(1), contract=contract
                    )
                    values.setdefault("dca_frequency", "monthly")
            if values.get("setup_type") == "dca" or dca_context:
                # A plan name such as "BTC Staffel Later" is an identity,
                # not an instruction to select Smart DCA.
                amount_text = lowered
                explicit_name = self._name_input_from_text(text)
                if explicit_name:
                    amount_text = re.sub(
                        rf"(?<!\w){re.escape(explicit_name.casefold())}(?!\w)",
                        " ", amount_text, count=1,
                    )
                ladder_rejected = self._rejects_smart_dca_ladder(amount_text)
                smart_amount = not ladder_rejected and bool(re.search(r"\b(?:smart(?:\s*dca)?|score(?:s|gestuurd|afhankelijk)?|staffel|score\s*bands?|scorebanden|scoregrenzen|variab\w*)\b", amount_text))
                smart_amount = smart_amount or (not ladder_rejected and bool(self._dca_inclusive_score_ranges(amount_text)))
                if not ladder_rejected and self._dca_score_percentages(amount_text) and re.search(r"\bbenchmark(?:t)?\b", amount_text):
                    # A follow-up can state the complete score ladder
                    # without repeating the word Smart or score.
                    smart_amount = True
                fixed_amount = bool(re.search(
                    r"\b(?:vast(?:e)?|fixed|exact|fest(?:er|es|em|en)?)\b(?!\s+(?:(?:week|koop)?dag|(?:buying|purchase)\s+day)\b)",
                    amount_text,
                ))
                if fixed_amount and self._negates_score_based_amount(amount_text):
                    smart_amount = False
                if smart_amount and not fixed_amount:
                    values["dca_amount_mode"] = "score_bands"
                elif fixed_amount and not smart_amount:
                    values["dca_amount_mode"] = "fixed"
                if "dca_trigger_mode" in accepted_inputs:
                    trigger = None
                    if requested_slot == "dca_trigger_mode" or re.search(
                        r"\b(?:geen|zonder)\s+vaste\s+(?:week|koop)?dag\b"
                        r"|\b(?:maakt\s+(?:me\s+)?niet\s+uit|licht|ligt)\b.{0,50}\b(?:benchmark(?:t)?score|benchmark(?:t)?|score)\b"
                        r"|\b(?:wanneer|zodra|als|ligt\s+aan)\b.{0,90}"
                        r"\b(?:benchmark(?:t)?score|benchmark(?:t)?|score)\b.{0,90}\b(?:kopen|koop|buy)\b"
                        r"|\b(?:ligt\s+aan|afhankelijk\s+van)\b.{0,60}\b(?:benchmark(?:t)?score|benchmark(?:t)?|score)\b"
                        r"|\bkoopmoment\b.{0,60}\b(?:benchmark(?:t)?score|benchmark(?:t)?|score)\b",
                        amount_text,
                    ):
                        trigger = self._requested_slot_value(
                            field="dca_trigger_mode", text=amount_text, contract=contract,
                        )
                    elif values.get("dca_day") or values.get("dca_month_day"):
                        trigger = "calendar"
                    if trigger:
                        values["dca_trigger_mode"] = trigger
                inverse_ladder = bool(
                    re.search(r"\b(?:(?:meer|more|mehr)\s+(?:kopen|koop|buy|investeren|invest)|(?:koop|buy|invest)\s+(?:meer|more|mehr))\b", amount_text)
                    and re.search(r"\b(?:minder|less|weniger)(?:\s+(?:kopen|koop|buy|investeren|invest))?\b", amount_text)
                    and re.search(r"\b(?:oversold|overbought|druk|zwak|sterk|scores?|benchmark|lage|hoge)\b", amount_text)
                )
                if not ladder_rejected and inverse_ladder and not self._dca_score_percentages(amount_text):
                    # Product suggestion only: the visible proposal still
                    # needs explicit user confirmation before any save.
                    values.update({
                        "dca_amount_mode": "score_bands", "score_source": "benchmark_score",
                        "benchmark_zone_percents": [150, 125, 100, 75, 50],
                    })
                if smart_amount:
                    market_only = re.search(
                        r"\b(?:alleen|uitsluitend|only)\s+(?:de\s+)?(?:markt\s*score|marktscore|market\s*score)\b",
                        amount_text,
                    )
                    if not market_only:
                        values["score_source"] = "benchmark_score"
                amounts = re.findall(
                    r"(?:(?<!\w)(?:€|eur)\s*(\d+(?:[.,]\d+)?)|"
                    r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro)(?!\w))",
                    amount_text,
                )
                euro_amounts = [self._numeric_value(a or b) for a, b in amounts]
                named_base = re.search(
                    r"\b(?:basisbedrag|basisinleg|base\s*amount|basisbetrag)\s*"
                    r"(?:van|is|of|:|=)?\s*(?:€|eur)\s*(\d+(?:[.,]\d+)?)",
                    amount_text,
                )
                if named_base:
                    values["base_amount"] = self._numeric_value(named_base.group(1))
                one_amount = bool(euro_amounts) and len(set(euro_amounts)) == 1
                if one_amount and not re.search(r"\bminim(?:um|ale)\b", amount_text):
                    values.setdefault("base_amount", euro_amounts[0])
                if not smart_amount and one_amount and not re.search(r"\bminim(?:um|ale)\b", amount_text):
                    values["dca_amount_mode"] = "fixed"
                if smart_amount:
                    values.update(self._dca_score_percentages(amount_text))
                    # The contract stores the first score of the middle band,
                    # whereas users often give three inclusive integer ranges.
                    # Keep score 25 in 0–25 by storing 26 as the boundary.
                    inclusive_ranges = self._dca_inclusive_score_ranges(amount_text)
                    values.update(inclusive_ranges)
                    low_boundary = re.search(r"(?<!tot )\b(?:onder|below|unter)\s+(?:score\s+)?(\d{1,3})\b", amount_text)
                    high_boundary = re.search(r"\b(?:vanaf|from|ab)\s+(\d{1,3})\b", amount_text)
                    if low_boundary and not inclusive_ranges:
                        values["low_threshold"] = int(low_boundary.group(1))
                    if high_boundary and not inclusive_ranges:
                        values["high_threshold"] = int(high_boundary.group(1))
            if "min_investment" in accepted_inputs:
                investment = re.search(
                    r"\bminim(?:um|ale)\s*(?:investering|inleg|bedrag)?\s*(?:van|is|:|=)?\s*"
                    r"(?:(?<!\w)(?:€|eur)\s*(\d+(?:[.,]\d+)?)|"
                    r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro)(?!\w))",
                    lowered,
                )
                if investment:
                    raw_investment = next(group for group in investment.groups() if group)
                    values["min_investment"] = self._numeric_value(raw_investment)
            values.update(explicit_benchmark_bounds(text))
            if any(token in lowered for token in ("daily trend", "dagtrend", "uptrend", "downtrend")):
                values["market_condition"] = "trend_defined"
        elif contract.operation_id in {"watchlist_add", "watchlist_remove"} and explicit_asset:
            values["asset"] = explicit_asset
        elif contract.operation_id == "create_strategy":
            mode_match = re.search(
                r"\b(fixed|vast(?:e)?|standaard|manual|handmatig|automatic|automatis\w*|fest(?:e)?|"
                r"custom|aangepast|individuell|benutzerdefiniert)\b",
                lowered,
            )
            if mode_match:
                mode = mode_match.group(1)
                values["execution_mode"] = {
                    "vast": "fixed", "vaste": "fixed", "standaard": "fixed", "manual": "fixed",
                    "handmatig": "fixed", "automatic": "fixed",
                    "fest": "fixed", "feste": "fixed",
                    "aangepast": "custom", "individuell": "custom",
                    "benutzerdefiniert": "custom",
                }.get(mode, mode)
            amount_match = re.search(
                r"\b(?:base\s*amount|basisinleg|basis\s*bedrag|basisbetrag|grundbetrag|bedrag|inleg|amount)\s*(?:is|:|=|van|von|of|naar|to|auf)?\s*(?:€|eur|euros?|euro|\$)?\s*(\d+(?:[.,]\d+)?)",
                lowered,
            )
            if amount_match is None:
                amount_match = re.search(
                    r"\b(?:fixed|vast|standaard|manual|handmatig|fest(?:e)?|custom|aangepast|"
                    r"individuell|benutzerdefiniert)\s*(?:met|with|mit)?\s*(?:€|eur|euros?|euro|\$)?\s*"
                    r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro|\$)?\s*"
                    r"(?:per\s+(?:uitvoering|execution|ausf.hrung)|each|je)?",
                    lowered,
                )
            if amount_match is None:
                amount_match = re.search(
                    r"\b(?:vast(?:e)?|fixed|fest(?:e)?)\s+"
                    r"(?:uitvoering|aankoop|execution|trade|ausf.hrung)\s+"
                    r"(?:van|of|von|voor|for)?\s*(?:€|eur|euros?|euro|\$)?\s*"
                    r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro|\$)?",
                    lowered,
                )
            if amount_match is None:
                amount_match = re.search(
                    r"(?:€|eur)\s*(\d+(?:[.,]\d+)?)\s*per\s+(?:uitvoering|aankoop|trade)",
                    lowered,
                )
            if amount_match is None:
                amount_match = re.search(
                    r"(?:€|eur)\s*(\d+(?:[.,]\d+)?)\s+"
                    r"(?:vast|fixed)\s+per\s+(?:uitvoering|aankoop|trade|execution)",
                    lowered,
                )
            # A bare currency amount next to entry/stop/target is a price
            # level, not evidence for the strategy's EUR execution amount.
            # Preserve a prior base amount during corrections; ask for it on
            # new drafts if the user did not label it.
            trade_price_fields = self._strategy_trade_inputs(text)
            if amount_match is None and not any(
                field in trade_price_fields for field in ("entry", "stop_loss", "targets")
            ):
                amount_match = re.search(
                    r"(?:\b(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro|\$)\b|"
                    r"(?:€|\$)\s*(\d+(?:[.,]\d+)?))",
                    lowered,
                )
            if amount_match:
                raw_amount = next((group for group in amount_match.groups() if group), None)
                if raw_amount:
                    values["base_amount"] = self._numeric_value(raw_amount)
            if str(values.get("execution_mode") or "").startswith("automatis"):
                values["execution_mode"] = "fixed"
            if "name" not in values:
                natural_name = re.search(
                    r"\b(?:strategie|strategy)\s+[\"']?(.{2,80}?)[\"']?\s+"
                    r"(?:voor|for|f.r)\s+(?:de\s+|the\s+|die\s+)?setup\b",
                    text,
                    re.IGNORECASE,
                )
                if natural_name:
                    values["name"] = natural_name.group(1).strip(" .\"'")
            strategy_values = self._strategy_trade_inputs(text)
            values.update({key: value for key, value in strategy_values.items() if key in accepted_inputs})
            if "entry_signal" in accepted_inputs:
                signal = explicit_entry_signal_from_text(text)
                if signal is not None:
                    values["entry_signal"] = signal
            if "price_currency" in accepted_inputs:
                currency = self._explicit_trade_price_currency(text)
                if currency:
                    values["price_currency"] = currency
        elif contract.operation_id == "create_bot" and "budget_total_eur" in accepted_inputs:
            if "name" not in values:
                natural_name = re.search(
                    r"\b(?:paper[- ]?bot|bot)\s+[\"']?(.{2,80}?)[\"']?\s+"
                    r"(?:voor|for|f.r)\s+(?:de\s+|the\s+|die\s+)?(?:strategie|strategy)\b",
                    text,
                    re.IGNORECASE,
                )
                if natural_name:
                    values["name"] = natural_name.group(1).strip(" .\"'")
            budget = re.search(
                r"\b(?:(?:paper[- ]?)?bot\s*)?(?:totaal\s*)?budget(?:\s*limiet)?\s*"
                r"(?:is|:|=|van|of|von|naar|to|auf)?\s*(?:€|eur|euros?|euro)?\s*(\d+(?:[.,]\d+)?)"
                r"|\b(?:total\s+budget|gesamtbudget)\s*"
                r"(?:is|:|=|van|of|von|naar|to|auf)?\s*(?:€|eur|euros?|euro)?\s*(\d+(?:[.,]\d+)?)",
                text,
                re.IGNORECASE,
            )
            if budget:
                values["budget_total_eur"] = float(next(group for group in budget.groups() if group).replace(",", "."))
        elif contract.operation_id in {"update_setup", "update_strategy"}:
            entity = "setup" if contract.operation_id == "update_setup" else "strategy"
            identifier = re.search(
                rf"\b{entity}(?:\s*(?:id|nummer|number)\s*#?|\s*#)\s*((?!0\d)\d+)\b",
                text,
                re.IGNORECASE,
            )
            if identifier:
                values[f"{entity}_id"] = int(identifier.group(1))
            changes = self._structured_changed_fields(text)
            if changes:
                values["changed_fields"] = changes
        return values

    @staticmethod
    def _negates_score_based_amount(text: str) -> bool:
        """Keep an explicitly fixed amount when score adjustment is rejected."""
        return bool(re.search(
            r"\b(?:niet|geen|zonder)\s+(?:(?:op\s+basis\s+van|met)\s+)?"
            r"(?:een\s+)?(?:score\w*|benchmarkscore\w*|smart\s*dca|variab\w*)\b"
            r"|\bongeacht\b.{0,90}\b(?:score\w*|benchmarkscore\w*)\b",
            text.casefold(),
        ))

    @staticmethod
    def _rejects_smart_dca_ladder(text: str) -> bool:
        """A negated score ladder is not positive amount-rule evidence."""
        return bool(re.search(
            r"\b(?:geen|zonder|niet|no|without|keine?)\s+(?:een\s+)?"
            r"(?:scorebanden|scoregrenzen|scoregestuurde?\s+bedragen?|benchmarkgestuurde?)\b",
            str(text or ""), re.I,
        ))

    @classmethod
    def _dca_score_percentages(cls, text: str) -> dict[str, object]:
        """Extract an explicit five-zone ladder or a legacy three-band ladder.

        A reference such as "basisbedrag €100 is 100%" is excluded only when
        the percentage directly describes that reference. A later "koop 100%"
        still belongs to the score ladder.
        """
        band_text = re.sub(
            r"\b(?:basisbedrag|base\s*amount|basisbetrag)\s*"
            r"(?:van|is|of|:|=)?\s*(?:€|eur)?\s*\d+(?:[.,]\d+)?\s*"
            r"(?:is|=|equals|entspricht)\s*100\s*%",
            " ", str(text or "").casefold(), count=1,
        )
        matches = list(re.finditer(r"(\d+(?:[.,]\d+)?)\s*%", band_text))
        if len(matches) == 5:
            return {"benchmark_zone_percents": [cls._numeric_value(match.group(1))
                                                 for match in matches]}
        if len(matches) != 3:
            return {}
        if re.search(
            r"(?<!\d)\d{1,3}\s*(?:[-–—]|\btot(?:\s+en\s+met)?\b)\s*\d{1,3}"
            r"\s*(?::\s*|\s+krijgt\s+)\d{1,3}\s*%",
            band_text,
        ) and not cls._dca_inclusive_score_ranges(text):
            # Three priced or ambiguous ranges cannot donate score amounts.
            return {}
        fields = ("low_score_percent", "mid_score_percent", "high_score_percent")
        labels = re.compile(
            r"\b(lage|zwakke|low|weak|normale|neutrale|middelste|mid|"
            r"hoge|sterke|high|strong)\s+(?:markt\s*)?score\b"
        )
        labeled: dict[str, object] = {}
        for match in matches:
            preceding = band_text[max(0, match.start() - 80):match.start()]
            nearest = list(labels.finditer(preceding))
            if nearest:
                label = nearest[-1].group(1)
                field = (fields[0] if label in {"lage", "zwakke", "low", "weak"}
                         else fields[1] if label in {"normale", "neutrale", "middelste", "mid"}
                         else fields[2])
                labeled[field] = cls._numeric_value(match.group(1))
        if len(labeled) == 3:
            return labeled
        return dict(zip(fields, (cls._numeric_value(match.group(1)) for match in matches)))

    @staticmethod
    def _dca_inclusive_score_ranges(text: str) -> dict[str, int]:
        """Convert three user-labeled score/percent ranges to exclusive bounds."""
        value = str(text or "")
        matches = list(re.finditer(
            r"(?<!\d)(\d{1,3})\s*(?:[-–—]|\btot(?:\s+en\s+met)?\b)\s*"
            r"(\d{1,3})\s*(?::\s*|\s+krijgt\s+)(\d{1,3})\s*%",
            value, re.I,
        ))
        if len(matches) != 3:
            return {}
        # "Smart DCA" elsewhere in a message does not make price or budget
        # ranges into score bands. The clause introducing the actual ladder
        # must name its score source, and no range may carry a currency.
        lead_in = re.split(r"[.;\n]", value[:matches[0].start()])[-1]
        if not re.search(r"\b(?:benchmarkscore|score|scorebanden|scoregrenzen)\b", lead_in, re.I):
            return {}
        if FinnV2OperationStateService._rejects_smart_dca_ladder(lead_in):
            return {}
        if re.search(r"\b(?:prijs\w*|koers\w*|risicobudget|budget\w*|kas\w*)\b", lead_in, re.I):
            return {}
        if any(re.search(r"(?:€|\$|\b(?:eur|euro|usd|usdt))\s*$", value[:match.start()], re.I)
               for match in matches):
            return {}
        ranges = [(int(match.group(1)), int(match.group(2))) for match in matches]
        (low_start, low_end), (mid_start, mid_end), (high_start, high_end) = ranges
        if not (low_start == 0 and high_end == 100
                and 0 <= low_end < mid_start <= mid_end < high_start <= 100
                and mid_start == low_end + 1 and high_start == mid_end + 1):
            return {}
        return {"low_threshold": mid_start, "high_threshold": high_start}

    @staticmethod
    def _is_short_slot_answer(text: str, *, requested_slot: str) -> bool:
        """Keep a focused clarification answer inside its requested slot.

        Longer turns with explicit field labels remain eligible for multi-slot
        extraction and corrections.
        """
        words = re.findall(r"\w+", str(text or ""), re.UNICODE)
        if len(words) > 8:
            return False
        field_markers = {
            "entry": ("entry", "instap", "einstieg"),
            "stop_loss": ("stop", "invalidatie", "invalidation", "invalidierung"),
            "targets": ("target", "doel", "take profit", "ziel"),
            "risk_profile": ("risk", "risico", "risiko"),
            "base_amount": ("bedrag", "inleg", "amount", "betrag"),
        }
        lowered = str(text or "").casefold()
        mentioned = {
            field
            for field, markers in field_markers.items()
            if any(marker in lowered for marker in markers)
        }
        if requested_slot in {"dca_amount_mode", "execution_mode"} and not re.search(r"\d", lowered):
            mentioned.discard("base_amount")
        return not mentioned or mentioned == {requested_slot}

    @staticmethod
    def is_name_suggestion_request(text: str) -> bool:
        """A request for a name is not itself a name, even without punctuation."""
        value = re.sub(r"[?.!]+$", "", str(text or "").strip().casefold())
        if re.match(r"^(?:wat|welke|heb|kun|kan|what|which|could|can|was|welchen|welche|hast|kannst)\b", value) and re.search(
            r"\b(?:naam|name|namen|naamidee|suggest\w*|voorstel\w*|aanraad\w*|kiezen|idee|call|nenn\w*)\b"
            r"|\bstel\b.+\bvoor\b|\bschl[aä]gst\b.+\bvor\b",
            value,
        ):
            return True
        if re.fullmatch(r"(?:welke|wat\s+voor\s+een)\s+naam\s+(?:past|zou\s+passen)(?:\s+(?:erbij|hierbij))?", value):
            return True
        return bool(re.fullmatch(
            r"(?:wat\s+(?:stel\s+je\s+voor|raad\s+je\s+aan)|"
            r"wat\s+zou\s+(?:je|jij)\s+(?:voorstellen|aanraden|kiezen)|"
            r"(?:welke|wat\s+voor\s+een)\s+naam\s+(?:stel\s+je\s+voor|raad\s+je\s+aan)|"
            r"heb\s+je\s+(?:een\s+)?(?:naamidee|suggestie\s+voor\s+(?:een\s+)?naam)|"
            r"(?:kun|kan)\s+je\s+(?:een\s+)?naam\s+(?:voorstellen|bedenken)|"
            r"what\s+do\s+you\s+suggest|what\s+would\s+you\s+call\s+it|"
            r"(?:can\s+you\s+)?suggest\s+(?:a\s+)?name|"
            r"was\s+schl[aä]gst\s+du\s+vor|(?:welchen|was\s+f[uü]r\s+einen)\s+namen\s+schl[aä]gst\s+du\s+vor)",
            value,
        ))

    @staticmethod
    def is_name_suggestion_acceptance(text: str) -> bool:
        """Only a clear acceptance can select the immediately prior suggestion."""
        value = re.sub(r"[.!]+$", "", str(text or "").strip().casefold())
        value = re.sub(r"\s*,\s*", " ", value)
        return value in {
            "ja", "ja graag", "ja doe maar", "ja gebruik die naam", "gebruik die naam",
            "die naam is goed", "die is goed", "yes", "yes please", "use that name",
            "that name works", "ja bitte", "nimm diesen namen", "der name passt",
        }

    @staticmethod
    def is_scheduled_dca_plan_phrase(message: str) -> bool:
        """Recognize an exact recurring schedule and amount, never an immediate order."""
        return bool(re.fullmatch(
            r"\s*(?:koop|buy|kaufe)\s+(?:elke|iedere|every|jeden?)\s+"
            r"(?:dag|week|maand|maandag|dinsdag|woensdag|donderdag|vrijdag|"
            r"zaterdag|zondag|monday|tuesday|wednesday|thursday|friday|"
            r"saturday|sunday)\s+(?:voor|for|f[uü]r)\s+"
            r"(?:€\s*)?\d+(?:[.,]\d{1,2})?\s*(?:euro|eur|usdt|€)?\s*[.!]?\s*",
            message, re.I,
        ))

    @staticmethod
    def _is_explicit_correction(text: str) -> bool:
        # A negated instruction in a read-only question is not a request to
        # supersede an actionable proposal.
        if re.match(r"\s*(?:lees|toon|controleer|beschrijf|read|show|check)\b", str(text or ""), re.I) and re.search(
            r"\b(?:verander|wijzig|bevestig|pas\s+aan|change|confirm)\b"
            r"[^.!?\n]{0,90}\b(?:niet|niets|not|nothing)\b",
            str(text or "").casefold(),
        ):
            return False
        return bool(re.search(
            r"\b(?:corrigeer|correct|correctie|wijzig|verander|pas\s+aan|update|change|"
            r"ändern|aendere|korrigiere|aktualisiere)\b|"
            # A correction can name a long saved setup and strategy before
            # "aan". A character cap made those owner-scoped corrections
            # look like fresh requests and could leave an old card actionable.
            r"\bpas\b[^.!?\n]*\baan\b|\bmaak\b.+\btoch\b",
            str(text or "").casefold(),
        ))

    @classmethod
    def explicit_open_dca_strategy_amount_correction(cls, message: str) -> Optional[float]:
        """A single currency amount revises the only amount on an open DCA strategy.

        The caller must verify that the owner has an open DCA strategy proposal.
        Trade strategies may have several price fields and must not use this
        shorthand without naming the field.
        """
        if not cls._is_explicit_correction(message) or "?" in message:
            return None
        if re.search(r"\b(?:entry|instap|einstieg|stop|target|doel|ziel|minim\w*)\b", message, re.I):
            return None
        amounts = re.findall(
            r"(?:(?<!\w)(?:€|eur)\s*(\d+(?:[.,]\d+)?)|"
            r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|euros?|euro)(?!\w))",
            message.casefold(),
        )
        if len(amounts) != 1:
            return None
        value = cls._numeric_value(amounts[0][0] or amounts[0][1])
        return value if value is not None and value > 0 else None

    @classmethod
    def _explicit_correction_inputs(
        cls, *, contract: OperationContract, message: str, accepted_inputs: set[str]
    ) -> dict[str, object]:
        text = str(message or "")
        aliases = (
            ("base_amount", r"(?:basisinleg|basisbedrag|bedrag|inleg|amount|betrag)"),
            ("entry", r"(?:entry|instap|einstieg)"),
            ("stop_loss", r"(?:stop[- ]?loss|invalidatie|invalidation|invalidierung)"),
            ("targets", r"(?:targets?|doelen?|take[- ]?profit|ziele?)"),
            ("risk_profile", r"(?:risico|risk|risiko)"),
        )
        for field, alias in aliases:
            if field not in accepted_inputs or not re.search(rf"\b{alias}\b", text, re.IGNORECASE):
                continue
            if field == "targets":
                numbers = re.findall(r"\d+(?:[.,]\d+)?", text)
                return {field: [float(number.replace(",", ".")) for number in numbers]} if numbers else {}
            if field == "risk_profile":
                tail = re.split(alias, text, maxsplit=1, flags=re.IGNORECASE)[-1].strip(" .,:;-")
                canonical = cls._canonical_risk_profile(tail) if tail else None
                return {field: canonical} if canonical else {}
            number = re.search(r"\d+(?:[.,]\d+)?", text)
            return {field: float(number.group(0).replace(",", "."))} if number else {}
        return {}

    def _requested_slot_value(self, *, field: str, text: str, contract: OperationContract) -> Optional[object]:
        """Canonicalize only the registry slot that the user was asked for."""
        value = str(text or "").strip()
        if not value:
            return None
        if field == "benchmark_zone_percents":
            return self._dca_score_percentages(value).get(field)
        if field == "name":
            if self.is_name_suggestion_request(value) or self.is_name_suggestion_acceptance(value):
                return None
            if re.match(
                r"^(?:wat|welke|heb|kan|kun|hoe|what|which|could|can|do|"
                r"was|welchen|welche|hast|kannst)\b",
                value, re.IGNORECASE,
            ):
                return None
            named = self._name_input_from_text(value)
            if named is None:
                # The pending question asks for a name. A reply may start
                # with that name and then give other fields in a new sentence.
                first_clause = re.match(
                    r"^([^.!?\n]{2,80})[.]\s+(?:gebruik|use|verwende|nutze|zet|set)\b",
                    value, re.IGNORECASE,
                )
                if first_clause and not re.search(
                    r"\b(?:maak|create|erstelle|wijzig|change|corrigeer|correct)\b",
                    first_clause.group(1), re.IGNORECASE,
                ):
                    named = first_clause.group(1).strip(" .\"'“”‘’")
            if named is None:
                # A bare reply can fill a requested name. A second command
                # such as "toon de kaart, bevestig niets" cannot be a name.
                if (
                    not self._is_short_slot_answer(value, requested_slot="name")
                    or "," in value
                    or re.search(r"\b(?:koop|buy|kaufe)\b", value, re.I)
                    or re.search(r"\b(?:toon|show|zeige|bevestig|confirm|bestätige|sla\s+op|save|speicher|"
                                 r"maak|create|erstelle|wijzig|change|ändere)\b", value, re.I)
                    or re.search(r"[;!?\n]", value)
                ):
                    return None
                named = value.strip(" .\"'“”‘’")
            return FinnV2SetupInputCatalog.display_name(named) if contract.operation_id == "create_setup" else named
        if field in {"asset", "symbol"}:
            return resolve_catalog_symbol_mention(value)
        if field == "quote_currency":
            normalized = value.strip().upper()
            if normalized in ({"EUR", "USDT", "USD"} if contract.operation_id == "create_manual_trade_plan" else {"EUR", "USDT"}):
                return normalized
            # This is the answer to an explicit market question. People often
            # say "de eurovariant" rather than spelling the exchange symbol.
            # Keep amount-only replies out of this path: euros used for the
            # investment amount do not establish a trading market.
            if not re.search(r"\d|[€$]", normalized):
                natural_quotes = set()
                if re.search(r"\b(?:EUR|EURO(?:'S|S)?|EUROVARIANT)\b", normalized):
                    natural_quotes.add("EUR")
                if re.search(r"\b(?:USDT|TETHER|TETHERUS|DOLLARVARIANT)\b", normalized):
                    natural_quotes.add("USDT")
                if len(natural_quotes) == 1:
                    return next(iter(natural_quotes))
            # A guided answer may restate the selected pair and label its
            # quote. Accept only one unambiguous quote; never guess between
            # two different currencies mentioned in the same reply.
            quotes = set(re.findall(r"(?<![A-Z])(?:EUR|USDT)(?![A-Z])", normalized))
            return next(iter(quotes)) if len(quotes) == 1 else None
        if field == "dca_frequency":
            return self._canonical_dca_frequency(value)
        if field == "dca_trigger_mode":
            lowered = value.casefold()
            if re.search(r"\b(?:geen|zonder)\s+vaste\s+(?:week|koop)?dag\b", lowered) or re.search(
                r"\b(?:maakt\s+(?:me\s+)?niet\s+uit|licht|ligt)\b.{0,50}"
                r"\b(?:benchmark(?:t)?score|benchmark(?:t)?|score)\b", lowered,
            ):
                return "benchmark"
            if re.search(r"\b(?:vaste\s+(?:dag|weekdag)|fixed\s+day|kalender|calendar)\b", lowered):
                return "calendar"
            if re.search(r"\b(?:benchmark(?:t)?score|benchmark(?:t)?|score|flexibel)\b", lowered):
                return "benchmark"
            return None
        if field == "dca_day":
            return self._canonical_dca_day(value)
        if field == "dca_month_day":
            match = re.fullmatch(r"(?:dag\s*)?(\d{1,2})(?:e|ste|de|st|nd|rd|th)?", value.casefold())
            if match is None:
                match = re.search(
                    r"\b(?:dag\s+|elke\s+|iedere\s+|every\s+)"
                    r"(\d{1,2})(?:e|ste|de|st|nd|rd|th)?\b",
                    value.casefold(),
                )
            if match and 1 <= int(match.group(1)) <= 28:
                return str(int(match.group(1)))
            return None
        if field == "timeframe":
            return FinnV2SetupInputCatalog.timeframe_from_text(value)
        if field == "setup_type":
            return FinnV2SetupInputCatalog.setup_type_from_text(value)
        if field == "dca_amount_mode":
            lowered = value.casefold()
            if self._negates_score_based_amount(lowered) and re.search(
                r"\b(?:fixed|vast|vaste|exact|fest(?:e|er|es)?)\b", lowered,
            ):
                return "fixed"
            if re.search(r"\b(?:smart|score|staffel|variab|custom)\w*\b", lowered):
                return "score_bands"
            if re.search(r"\b(?:fixed|vast|vaste|exact|fest(?:e|er|es)?)\b", lowered):
                return "fixed"
            return None
        if field == "score_source":
            lowered = value.casefold().replace(" ", "_")
            for source, aliases in {
                "benchmark_score": ("benchmark_score", "benchmarkscore", "benchmark", "gecombineerde_score", "combined_score"),
                "technical_score": ("technical_score", "technische_score", "technischescore"),
                "macro_score": ("macro_score", "macroscore", "macro_score"),
                "setup_score": ("setup_score", "setupscore", "setup_score"),
            }.items():
                if any(alias in lowered for alias in aliases):
                    return source
            return None
        if field == "category":
            return self._canonical_category(value)
        if field in {"base_amount", "low_score_percent", "mid_score_percent", "high_score_percent", "low_threshold", "high_threshold"}:
            if field == "base_amount" and re.search(r"\b(?:SMA|EMA|MA)\s*\d+\b", value, re.I):
                # An indicator period in a clarification is not a purchase
                # amount. Accept only a separately identified amount here.
                amount = re.search(
                    r"(?:\b(?:bedrag|inleg|amount)\s*(?:van|of|is|:)?\s*(?:€|eur)?\s*(\d+(?:[.,]\d+)?)"
                    r"|(?:€|eur)\s*(\d+(?:[.,]\d+)?)\s+per\s+(?:aankoop|uitvoering|trade))",
                    value, re.I,
                )
                return self._numeric_value(amount.group(1) or amount.group(2)) if amount else None
            number = re.search(r"\d+(?:[.,]\d+)?", value)
            return self._numeric_value(number.group(0)) if number else None
        if field == "execution_mode":
            return self._canonical_execution_mode(value)
        if field == "price_currency" and contract.operation_id == "create_strategy":
            if re.fullmatch(r"\s*(?:EUR|USD|USDT)\s*[.!]?\s*", value, re.I):
                return value.strip().rstrip(".!").upper()
            return self._explicit_trade_price_currency(value)
        if contract.operation_id == "create_manual_trade_plan":
            if field == "risk_budget_quote":
                clause = self._manual_field_clause(value, r"max(?:imaal|imum)?\s+verlies|risk\s+budget|maximum\s+loss|risicobedrag")
                return self._manual_budget_value(clause if clause is not None else value)
            if field in {"entry_price", "quantity", "stop_loss"}:
                label = {
                    "entry_price": r"entry|instap(?:prijs|niveau)?|einstieg(?:spreis)?",
                    "quantity": r"hoeveelheid|aantal|quantity|qty|stücke?|shares?|coins?",
                    "stop_loss": r"stop[- ]?loss|stop|invalidatie|invalidation|invalidierung",
                }[field]
                clause = self._manual_field_clause(value, label)
                return self._manual_numeric_value(clause if clause is not None else value.strip().rstrip("."))
            if field == "targets":
                clause = self._manual_field_clause(value, r"targets?|koersdoel(?:en)?|doel(?:en)?|take[- ]?profits?|ziele?n?", list_values=True)
                clause = clause if clause is not None else value.strip().rstrip(".")
                if re.search(r"\d+,\d{4,}", clause):
                    return None
                tokens = re.split(r"\s+(?:en|and|und)\s+|,\s+", clause, flags=re.I)
                parsed = [self._manual_numeric_value(token) for token in tokens]
                return parsed if parsed and all(number is not None for number in parsed) else None
            if field == "direction":
                return self._manual_trade_inputs(value).get("direction")
            if field == "entry_type":
                return "limit" if re.search(r"\b(?:limiet(?:instap|order)?|limit(?:\s+(?:entry|order))?)\b", value, re.I) else None
        if field == "changed_fields":
            changes = self._natural_changed_fields(value, contract=contract)
            return changes or None
        if field == "requested_change":
            return value
        if contract.operation_id == "create_strategy":
            parsed = self._strategy_trade_inputs(value, requested_field=field)
            if field in parsed:
                return parsed[field]
            if field in {"entry", "stop_loss", "base_amount"}:
                number = re.search(r"-?\d+(?:[.,]\d+)?", value)
                return self._numeric_value(number.group(0)) if number else None
            if field == "targets":
                numbers = re.findall(r"\d+(?:[.,]\d+)?", value)
                return [self._numeric_value(number) for number in numbers] or None
            if field == "risk_profile":
                return self._canonical_risk_profile(value)
        return None

    @staticmethod
    def _canonical_risk_profile(value: str) -> Optional[str]:
        normalized = FinnV2SetupInputCatalog._comparison_text(value).strip(" .,:;!?\"'")
        aliases = {
            "conservative": "conservative",
            "cautious": "conservative",
            "voorzichtig": "conservative",
            "defensief": "conservative",
            "defensive": "conservative",
            "defensiv": "conservative",
            "vorsichtig": "conservative",
            "balanced": "balanced",
            "gebalanceerd": "balanced",
            "evenwichtig": "balanced",
            "ausgewogen": "balanced",
            "aggressive": "aggressive",
            "offensief": "aggressive",
            "agressief": "aggressive",
            "offensiv": "aggressive",
        }
        return aliases.get(normalized)

    @staticmethod
    def _numeric_value(value: str) -> float:
        """Parse a human-entered decimal or locale thousands separator."""
        raw = str(value or "").strip().replace(" ", "")
        if "," in raw and "." in raw:
            decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
            grouping = "." if decimal == "," else ","
            raw = raw.replace(grouping, "").replace(decimal, ".")
        elif raw.count(".") > 1:
            raw = raw.replace(".", "")
        elif raw.count(",") > 1:
            raw = raw.replace(",", "")
        elif re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", raw):
            raw = raw.replace(".", "").replace(",", "")
        else:
            raw = raw.replace(",", ".")
        return float(raw)

    @classmethod
    def _manual_numeric_value(cls, value: str) -> str | None:
        raw = str(value).strip()
        if len(raw) > 32:
            return None
        # A lone 1.234/1,234 could be a decimal or a grouped integer.
        # Financial size and prices must be clarified rather than guessed.
        if re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", raw):
            return None
        if not (re.fullmatch(r"\d{1,12}(?:[.,]\d{1,12})?", raw)
                or re.fullmatch(r"\d{1,3}(?:\.\d{3})+[,]\d{1,12}", raw)
                or re.fullmatch(r"\d{1,3}(?:,\d{3})+[.]\d{1,12}", raw)):
            return None
        if "." in raw and "," in raw:
            decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
            grouping = "." if decimal == "," else ","
            raw = raw.replace(grouping, "").replace(decimal, ".")
        else:
            raw = raw.replace(",", ".")
        return raw

    @classmethod
    def _manual_budget_value(cls, value: str, *, quote_currency: str | None = None) -> str | None:
        raw = str(value).strip().rstrip(".")
        match = re.fullmatch(
            r"(?:(€|\$)\s*)?(\d[\d.,]*)(?:\s*(EUR|USDT|USD|€|\$))?",
            raw, re.I,
        )
        if not match:
            return None
        units = [{"€": "EUR", "$": "USD"}.get(unit.upper(), unit.upper())
                 for unit in (match.group(1), match.group(3)) if unit]
        if len(set(units)) > 1 or (quote_currency and units and units[0] != quote_currency.upper()):
            return None
        return cls._manual_numeric_value(match.group(2))

    @staticmethod
    def _manual_field_clause(text: str, label: str, *, list_values: bool = False) -> str | None:
        match = re.search(rf"\b(?:{label})\b\s*(?:is|zijn|are|ist|sind|:|=|op|at|bei|van|of)?\s*", text, re.I)
        if not match:
            return None
        tail = text[match.end():]
        # Comma plus whitespace separates fields; a comma inside a locale
        # decimal has no following whitespace. Other field labels do likewise.
        boundary = ("" if list_values else r",\s+|") + (
            r"[;!?\n]|\.(?:\s|$)|\s+\b(?:entry|instap|stop|targets?|koersdoel(?:en)?|"
            r"hoeveelheid|aantal|quantity|qty|risk|risico)\b"
        )
        return re.split(
            boundary,
            tail, maxsplit=1, flags=re.I,
        )[0].strip().rstrip(".,").strip()

    @classmethod
    def _manual_trade_inputs(cls, text: str) -> dict[str, object]:
        """Only collect levels and size actually named by the owner."""
        values: dict[str, object] = {}
        pairs = {(match.group(1).upper(), match.group(2).upper()) for match in re.finditer(
            r"(?<![A-Za-z0-9])([A-Za-z0-9]{2,10})/(EUR|USDT|USD)(?![A-Za-z0-9])",
            text, re.I,
        )}
        if len(pairs) == 1:
            asset, quote = next(iter(pairs))
            if resolve_catalog_symbol_mention(asset):
                values.update({"asset": asset, "quote_currency": quote})
        lowered = text.casefold()
        budget = cls._manual_field_clause(text, r"max(?:imaal|imum)?\s+verlies|risk\s+budget|maximum\s+loss|risicobedrag")
        if budget:
            parsed_budget = cls._manual_budget_value(budget)
            if parsed_budget is not None:
                values["risk_budget_quote"] = parsed_budget
        long_requested = bool(re.search(r"\b(?:long|koop|buy|kopen)\b", lowered))
        short_requested = bool(re.search(r"\b(?:short|shorten)\b", lowered))
        if long_requested != short_requested:
            values["direction"] = "long" if long_requested else "short"
        if re.search(r"\b(?:limiet(?:instap|order)?|limit(?:\s+(?:entry|order))?)\b", lowered):
            values["entry_type"] = "limit"
        for field, label in {
            "entry_price": r"entry|instap(?:prijs|niveau)?|einstieg(?:spreis)?",
            "stop_loss": r"stop[- ]?loss|stop|invalidatie|invalidation|invalidierung",
        }.items():
            clause = cls._manual_field_clause(text, label)
            if clause:
                parsed = cls._manual_numeric_value(clause)
                if parsed is not None:
                    values[field] = parsed
        target_clause = cls._manual_field_clause(
            text, r"targets?|koersdoel(?:en)?|doel(?:en)?|take[- ]?profits?|ziele?n?",
            list_values=True,
        )
        if target_clause:
            tokens = re.split(r"\s+(?:en|and|und)\s+|,\s+", target_clause, flags=re.I)
            # Two adjacent large numbers after one comma are ambiguous with
            # a decimal and must not silently become one target.
            parsed_targets = [cls._manual_numeric_value(token) for token in tokens]
            if (not re.search(r"\d+,\d{4,}", target_clause)
                    and all(number is not None for number in parsed_targets)):
                values["targets"] = parsed_targets
        if values.get("entry_price") is not None and not re.search(r"\b(?:market|marktorder)\b", lowered):
            values["entry_type"] = "limit"
        quantity = cls._manual_field_clause(text, r"hoeveelheid|aantal|quantity|qty|stücke?|shares?|coins?")
        if quantity:
            parsed = cls._manual_numeric_value(quantity)
            if parsed is not None:
                values["quantity"] = parsed
        if (not re.search(r"\bhandmatig(?:e)?\s+tradevoorstel\b", lowered)
                and not any(field in values for field in ("entry_price", "quantity", "stop_loss", "targets"))
                and re.search(r"\b(?:stel\s+(?:een\s+)?(?:trade|plan)\s+voor|(?:trade)?voorstel|suggest|propose|schlage\s+vor|"
                              r"zet\b[^.!?\n]{0,60}\btrade\b[^.!?\n]{0,40}\bklaar|"
                              r"\btrade\b[^.!?\n]{0,70}\bklaarzetten|prepare\b[^.!?\n]{0,60}\btrade)\b", lowered)):
            values["proposal_mode"] = "market_suggested"
        return values

    @classmethod
    def _strategy_trade_inputs(
        cls,
        text: str,
        *,
        requested_field: Optional[str] = None,
    ) -> dict[str, object]:
        """Extract only explicitly stated strategy contract fields."""
        values: dict[str, object] = {}
        patterns = {
            "entry": r"\b(?:entry|instap(?:prijs|niveau)?|einstieg(?:spreis)?)\s*(?:is|:|=|op|at|bei|rond|around|ongeveer|ungefähr|ca\.?)?\s*(?:€|eur|\$)?\s*(\d+(?:[.,]\d+)?)",
            "stop_loss": r"\b(?:stop[- ]?loss|stop|invalidatie|invalidation|invalidierung)\s*(?:is|:|=|op|at|bei)?\s*(?:€|eur|\$)?\s*(\d+(?:[.,]\d+)?)",
            "base_amount": r"\b(?:base\s*amount|basisinleg|basis\s*bedrag|basisbetrag|grundbetrag|bedrag)\s*(?:is|:|=|van|of|von|naar|to|auf)?\s*(?:€|eur)?\s*(\d+(?:[.,]\d+)?)",
        }
        for field, pattern in patterns.items():
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                values[field] = cls._numeric_value(match.group(1))
        targets = re.search(
            r"\b(?:targets?|koersdoel(?:en)?|doel(?:en)?|take[- ]?profits?|ziele?n?)\s*"
            r"(?:zijn|is|are|sind|ist|:|=|op|at)?\s*"
            r"(\[?\s*(?:€|\$|eur|usd)?\s*\d+(?:[.,]\d+)?(?:\.(?!\s|$)|[^.!?\n])*?)"
            r"(?=,?\s+(?:(?:and|en|und)\s+)?(?:(?:maximaal|max(?:imum)?|maximum|höchstens)\s+"
            r"\d+(?:[.,]\d+)?\s*(?:procent|percent|%|prozent)\s+)?(?:risk(?:\s*profile|\s*style)?|"
            r"risico(?:profiel|stijl|regel)?|risikoprofil|risikostil|"
            r"basis(?:bedrag|inleg)|base\s*amount|grundbetrag|betrag|bedrag)\b|"
            r"[!?\n]|\.(?:\s|$)|$)",
            text,
            re.IGNORECASE,
        )
        if targets:
            numbers = re.findall(r"\d+(?:[.,]\d+)?", targets.group(1))
            if numbers:
                values["targets"] = [cls._numeric_value(number) for number in numbers]
        # In a correction, numbers before "naar" identify the old target or
        # even the draft name (for example "44B"). They are not new targets.
        # The owner's explicit replacement must win over that broad initial
        # extraction, including a follow-up that says "only this target".
        replacement = re.search(
            r"\b(?:target|koersdoel|take[- ]?profit|ziel)\b[^!?\n]{0,180}?"
            r"\b(?:van|from|von)\s*\d+(?:[.,]\d+)?\s*(?:usd|eur|€|\$)?\s+"
            r"(?:naar|to|auf)\s*(?:€|\$|eur|usd)?\s*(\d+(?:[.,]\d+)?)",
            text, re.IGNORECASE,
        )
        if replacement is None:
            replacement = re.search(
                r"\b(?:vervang|replace|ersetze)\s+(?:het\s+|the\s+|das\s+)?"
                r"(?:target|koersdoel|take[- ]?profit|ziel)\s+"
                r"\d+(?:[.,]\d+)?\s*(?:usd|eur|€|\$)?\s+"
                r"(?:door|with|durch)\s*(?:€|\$|eur|usd)?\s*"
                r"(\d+(?:[.,]\d+)?)",
                text, re.IGNORECASE,
            )
        only_target = re.search(
            r"\b(?:uitsluitend|alleen|only|nur)\s*(\d+(?:[.,]\d+)?)"
            r"\s*(?:usd|eur|€|\$)?\s+(?:als\s+)?(?:enig|enige|sole|only|einziges?)\s+"
            r"(?:target|koersdoel|take[- ]?profit|ziel)",
            text, re.IGNORECASE,
        )
        chosen_target = only_target or replacement
        if chosen_target:
            values["targets"] = [cls._numeric_value(chosen_target.group(1))]
        elif cls._is_explicit_correction(text):
            direct_target_change = re.search(
                r"\b(?:target|koersdoel|take[- ]?profit|ziel)\b"
                r"[^.!?\n]{0,45}\b(?:aan\s+)?(?:naar|to|auf)\s*"
                r"(?:€|\$|eur|usd)?\s*(\d+(?:[.,]\d+)?)\b",
                text, re.IGNORECASE,
            )
            if direct_target_change:
                values["targets"] = [cls._numeric_value(direct_target_change.group(1))]
        risk_prefix = re.search(
            r"\b((?:maximaal|max(?:imum)?|maximum|höchstens)\s+\d+(?:[.,]\d+)?\s*"
            r"(?:procent|percent|%|prozent))\s+(?:risk|risico|risiko)\b",
            text,
            re.IGNORECASE,
        )
        risk = re.search(
            r"\b(?:risk(?:\s*profile|\s*rule|\s*style)?|risico(?:profiel|regel|stijl)?|risikoprofil|risikostil)\s*(?:is|:|=)?\s*"
            r"([^,.!?\n]+?)(?=\s+(?:and|en|und)\s+(?:(?:the|de|dem)\s+)?(?:name|naam|namen)|[,.!?\n]|$)",
            text,
            re.IGNORECASE,
        )
        if risk_prefix:
            values["risk_profile"] = risk_prefix.group(1).strip()
        elif risk:
            values["risk_profile"] = risk.group(1).strip()
        if "risk_profile" not in values or not cls._canonical_risk_profile(str(values["risk_profile"])):
            natural_risk = re.search(
                r"\b(conservative|cautious|voorzichtig|defensief|defensive|defensiv|vorsichtig|"
                r"balanced|gebalanceerd|evenwichtig|ausgewogen|aggressive|offensief|agressief|"
                r"offensiv)\s+(?:risk(?:\s*profile|\s*style)?|risico(?:profiel|stijl)?|risikoprofil|risikostil)\b",
                text,
                re.IGNORECASE,
            )
            if natural_risk:
                values["risk_profile"] = natural_risk.group(1).strip()
        if "risk_profile" in values:
            canonical_risk = cls._canonical_risk_profile(str(values["risk_profile"]))
            if canonical_risk:
                values["risk_profile"] = canonical_risk
            else:
                values.pop("risk_profile", None)
        if requested_field == "name" and text.strip():
            values["name"] = cls._name_input_from_text(text) or text.strip(" .\"'")
        return values

    @staticmethod
    def _explicit_trade_price_currency(text: str) -> Optional[str]:
        """Read currency attached to a trade level, never the EUR base amount."""
        level = re.compile(
            r"\b(?:entry|instap(?:prijs)?|einstieg(?:spreis)?|stop(?:[- ]?loss)?|"
            r"invalidatie|invalidation|invalidierung|targets?|koersdoel(?:en)?|"
            r"take[- ]?profits?|ziele?n?)\b\s*(?:is|zijn|are|sind|:|=|op|at|bei|rond|around)?\s*"
            r"(?P<before>\$|€|usdt|usd|eur|dollars?|euros?)?\s*"
            r"\d[\d.,]*(?:\s*(?:and|en|und|,|\/|&|\+)\s*\d[\d.,]*)*\s*"
            r"(?P<after>usdt|usd|eur|dollars?|euros?|\$|€)?",
            re.IGNORECASE,
        )
        currencies = set()
        global_quote = re.search(
            r"\b(?:alle|all|sämtliche)?\s*(?:koersniveaus|prijsniveaus|prijzen|"
            r"price\s+levels|prices|trade\s+levels|kursniveaus|preise)\b"
            r"[^.!?\n]{0,35}?\b(?:in|zijn\s+in|are\s+in|sind\s+in)\s*"
            r"(USDT|USD|EUR|dollars?|euros?|\$|€)(?!\w)",
            text, re.IGNORECASE,
        )
        if global_quote:
            currencies.add(FinnV2OperationStateService._currency_token(global_quote.group(1)))
        # An owner may correct an open card by naming the new quote and the
        # rejected old quote without repeating a price level. The negated
        # quote describes the previous draft; it is not a second requested
        # unit. A later labelled level is still checked below for conflict.
        contrast_quote = re.search(
            r"\b(?:alle|all|sämtliche)?\s*(?:koersniveaus|prijsniveaus|prijzen|"
            r"price\s+levels|prices|trade\s+levels|kursniveaus|preise)\b"
            r"[^.!?\n]{0,35}?\b(?:moeten|must|sollen|should|zijn|are|sind)\s*"
            r"(?P<desired>USDT|USD|EUR)\s*(?:zijn|be|sein)?\s*[,;]?\s*"
            r"(?:niet|not|nicht|in\s+plaats\s+van|instead\s+of|statt)\s*"
            r"(?P<old>USDT|USD|EUR)\b",
            text, re.IGNORECASE,
        )
        if contrast_quote and contrast_quote.group("desired").upper() != contrast_quote.group("old").upper():
            currencies.add(contrast_quote.group("desired").upper())
        for match in level.finditer(text):
            token = match.group("before") or match.group("after")
            if token:
                currencies.add(FinnV2OperationStateService._currency_token(token))
        # A target correction carries both an old and a new price. Inspect
        # both quotes; otherwise "target van 93.000 USD naar 92.400 EUR"
        # can silently keep USD while accepting the EUR number as USD.
        replacement = re.compile(
            r"\b(?:targets?|koersdoel(?:en)?|take[- ]?profits?|ziele?n?)\b[^.!?\n]{0,180}?"
            r"\b(?:van|from|von)\s*(?:€|\$|usdt|usd|eur)?\s*\d[\d.,]*\s*(?:usdt|usd|eur|dollars?|euros?|€|\$)?\s+"
            r"(?:naar|to|auf)\s*(?:€|\$|usdt|usd|eur)?\s*\d[\d.,]*\s*(?:usdt|usd|eur|dollars?|euros?|€|\$)?",
            re.IGNORECASE,
        )
        for match in replacement.finditer(text):
            for token in re.findall(r"\b(?:usdt|usd|eur|dollars?|euros?)\b|[$€]", match.group(0), re.IGNORECASE):
                currencies.add(FinnV2OperationStateService._currency_token(token))
        direct_replacement = re.compile(
            r"\b(?:vervang|replace|ersetze)\s+(?:het\s+|the\s+|das\s+)?"
            r"(?:target|koersdoel|take[- ]?profit|ziel)\s+"
            r"\d[\d.,]*\s*(?:usdt|usd|eur|€|\$)?\s+"
            r"(?:door|with|durch)\s*(?:€|\$|eur|usdt|usd)?\s*"
            r"\d[\d.,]*\s*(?:usdt|usd|eur|€|\$)?",
            re.IGNORECASE,
        )
        for match in direct_replacement.finditer(text):
            for token in re.findall(r"\b(?:usdt|usd|eur|dollars?|euros?)\b|[$€]", match.group(0), re.IGNORECASE):
                currencies.add(FinnV2OperationStateService._currency_token(token))
        # "Pas het target aan naar 93.000 EUR" is a direct correction, not
        # the older "target van X naar Y" form. Keep its quote so a EUR
        # replacement can never silently inherit an open USD draft.
        direct_change = re.compile(
            r"\b(?:targets?|koersdoel(?:en)?|take[- ]?profits?|ziele?n?)\b"
            r"[^.!?\n]{0,45}\b(?:aan\s+)?(?:naar|to|auf)\s*"
            r"(?P<before>€|\$|eur|usdt|usd)?\s*\d[\d.,]*\s*"
            r"(?P<after>usdt|usd|eur|dollars?|euros?|\$|€)?(?=\W|$)",
            re.IGNORECASE,
        )
        for match in direct_change.finditer(text):
            for token in (match.group("before"), match.group("after")):
                if token:
                    currencies.add(FinnV2OperationStateService._currency_token(token))
        # A card correction may quote a new target and describe unchanged
        # entry/stop units without repeating their numbers. Both units still
        # belong to the proposed strategy and must not become a card.
        target_correction = re.search(
            r"\b(?:target|doel|koersdoel)\b[^.!?\n]{0,65}?\bnaar\s*"
            r"\d[\d.,]*\s*(?P<unit>usdt|usd|eur|dollars?|euros?|\$|€)(?=\W|$)",
            text, re.IGNORECASE,
        )
        if target_correction:
            currencies.add(FinnV2OperationStateService._currency_token(
                target_correction.group("unit"),
            ))
        unchanged_levels = re.search(
            r"\b(?:entry|instap(?:prijs)?)\s+en\s+stop(?:-loss)?\b"
            r"[^.!?\n]{0,35}?\b(?:in|op)\s+(?P<unit>usdt|usd|eur)\b",
            text, re.IGNORECASE,
        )
        if unchanged_levels:
            currencies.add(unchanged_levels.group("unit").upper())
        return "MIXED" if len(currencies) > 1 else next(iter(currencies)) if currencies else None

    @staticmethod
    def _currency_token(text: str) -> Optional[str]:
        token = re.search(r"(?:\b(?:USDT|USD|EUR|dollars?|euros?)\b|[$€])", text, re.I)
        if not token:
            return None
        unit = token.group(0).casefold()
        if unit == "usdt":
            return "USDT"
        return "USD" if unit.startswith(("usd", "dollar", "$")) else "EUR"

    @staticmethod
    def _structured_changed_fields(text: str) -> dict[str, object]:
        """Collect an explicit typed update object without inventing fields.

        The action contract exposes one ``changed_fields`` slot. Its accepted
        field names and value validation stay with SetupService or
        StrategyService; this collector merely accepts a user-provided JSON
        object for that typed slot and never turns ordinary prose into a write
        payload.
        """
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            raw = json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            return {}
        if not isinstance(raw, dict) or not raw:
            return {}
        if not all(isinstance(key, str) and key.strip() for key in raw):
            return {}
        return dict(raw)

    @staticmethod
    def _requests_name_prompt(text: str) -> bool:
        return bool(re.search(r"\b(?:de\s+)?naam\s+(?:geef|kies|bepaal)\s+ik\s+(?:later|zo|straks)\b", text, re.I)) or bool(re.search(
            r"\b(?:welke|wat\s+voor\s+een)\s+naam\s+(?:raad\s+je\s+aan|stel\s+je\s+voor|zou\s+je\s+(?:kiezen|voorstellen))\b",
            text, re.I,
        )) or bool(re.search(
            r"(?:^|[.!?]\s*|\b(?:en|and|und)\s+)"
            r"(?:vraag|ask|frag(?:e)?)\s+(?:mij|me|mich)?\s*"
            r"(?:eerst\s+|first\s+|zuerst\s+)?"
            r"(?:om|for|nach)\s+(?:(?:de|een|the|a|den|einen)\s+)?"
            r"(?:naam|name|namen)\b",
            text, re.IGNORECASE,
        ))

    @staticmethod
    def _name_input_from_text(text: str) -> Optional[str]:
        # An instruction to ask for a name does not supply one. In particular,
        # "vraag mij om de naam en sla niets op" must not turn the conjunction
        # after "naam" into a user-chosen title.
        if FinnV2OperationStateService._requests_name_prompt(text):
            return None
        prior_name_reference = re.search(
            r"\b(?:de\s+)?naam\s+staat\s+in\s+(?:mijn\s+)?(?:vorige|vorig)\s+bericht\b",
            text, re.IGNORECASE,
        )
        if prior_name_reference:
            explicit_after_colon = re.match(
                r"\s*:\s*([^.!?\n]{2,80})", text[prior_name_reference.end():],
            )
            if explicit_after_colon:
                return explicit_after_colon.group(1).strip(" .\"'“”‘’") or None
            return None
        named_correction = re.search(
            r"\b(?:conceptnaam|naam|name)\s+(?:exact\s+)?(?:naar|to)\s*[\"'“‘]([^\"'”’]{2,80})[\"'”’]",
            text, re.IGNORECASE,
        )
        if named_correction:
            return named_correction.group(1).strip() or None
        direct_correction = re.search(
            r"\b(?:conceptnaam\s+exact\s+naar|de\s+nieuwe\s+naam\s+is\s+exact)\s+"
            r"[\"'“‘]?([\w .-]{2,80}?)[\"'”’]?"
            r"(?=\s+en\s+(?:het\s+)?target\b|[.!?]|$)",
            text, re.IGNORECASE,
        )
        if direct_correction:
            return direct_correction.group(1).strip(" .\"'“”‘’") or None
        named_proposal = re.search(
            r"^\s*(?:maak|create|erstelle)\s+(?:het\s+|the\s+|den\s+)?"
            r"(?:voorstel|proposal|entwurf)\s+(?:voor|for|für)\s+"
            r"([^,.!?\n]{2,80}?)\s+(?:bij|for|bei)\s+setup\b",
            text, re.IGNORECASE,
        )
        if named_proposal:
            return named_proposal.group(1).strip(" .\"'“”‘’") or None
        named_strategy = re.search(
            r"\b(?:strategie|strategy)\s*:\s*([^,.!?\n]{2,80}?)\s+"
            r"(?:voor|for|für)\s+(?:mijn|my|mein(?:e|en)?)\s+"
            r"(?:(?:opgeslagen|saved|gespeicherte[nr]?)\s+)?setup\b",
            text, re.IGNORECASE,
        )
        if named_strategy:
            return named_strategy.group(1).strip(" .\"'“”‘’") or None
        natural_title = re.search(
            r"\b(?:(?:de\s+)?(?:nieuwe\s+)?(?:strategie|setup|plan|bot)\s+heet|"
            r"(?:de\s+)?naam\s+wordt)\s+[\"'“‘]?([\w .-]{2,80}?)"
            r"(?=\s+(?:met|voor|en)\s+(?:een\s+)?(?:vast|basis|bedrag|budget|"
            r"entry|instap|stop|target|koersdoel|risico)\b|[\"'”’]?[,:;.!?\n]|$)",
            text, re.IGNORECASE,
        )
        if natural_title:
            return natural_title.group(1).strip(" .\"'“”‘’") or None
        quoted = re.search(
            r"\b(?:met\s+(?:de\s+)?naam|naam|name|named|called|"
            r"noem\s+(?:hem|haar|het|(?:deze|dit|die|de|het|een)\s+(?:nieuwe?\s+)?(?:setup|strategie|plan|bot)))"
            r"\s*(?:exact\s+)?(?:is|:|=)?\s*([\"'“‘])([\w .-]{2,80})[\"'”’]",
            text, re.IGNORECASE,
        )
        if quoted:
            return quoted.group(2).strip() or None
        named = re.search(
            r"\b(?:mit\s+dem\s+namen|unter\s+dem\s+namen|dem\s+namen|met\s+de\s+naam|namens|genannt|"
            r"genaamd|named|called|call\s+it|nenne\s+(?:ihn|sie|es)|"
            r"noem\s+(?:hem|haar|het|(?:deze|dit|die|de|het|een)\s+(?:(?:nieuw|nieuwe)\s+)?(?:setup|strategie|plan|bot)|deze|dit)|"
            r"ik\s+noem\s+(?:hem|haar|het|deze|dit)|"
            r"hij\s+heet|het\s+heet|naam\s+van\s+(?:alleen\s+)?(?:dit|deze)\s+concept|"
            r"(?:conceptnaam|naam|name|titel|title))\b"
            r"\s*(?:exact\s+)?(?:is|:|=)?\s*(?:(?:alleen|only|slechts|just)\s+)?[\"'“‘]?([\w .-]{2,80}?)"
            r"(?=\s+(?:voor|for|für)\s+[\w-]+\b|\s+(?:op|on|auf)\s+(?:timeframe\s+)?\d|"
            r"\s+(?:en|and|und)\s+(?:de\s+|het\s+|the\s+)?(?:grafiek|chart|timeframe)\b|"
            r"\s+en\s+(?:een\s+)?(?:€\s*\d+(?:[,.]\d+)?\s*)?budget\b|"
            r"\s+(?:en|and|und)\s+(?:zet|set|gebruik|use|verwende|nutze|stel|setze)\b|"
            r"\s+(?:en|and|und)\s+(?:risico|risk|risiko)\b|"
            r"\s+(?:en|and|und)\s+(?:(?:de|het|mijn|bestaande|existing|die)\s+)*(?:scorevoorwaarde|setupscorefilter|scorefilter|benchmarkvoorwaarde)\b|"
            r"\s+(?:en|and|und)\s+(?:geen|zonder|no|without|ohne)\s+(?:extra\s+)?(?:setupscorefilter|scorefilter|setupvoorwaarde|benchmarkvoorwaarde)\b|"
            r"[\"'”’]?[:,;.!?\n]|[\"'”’]?$)",
            text,
            re.IGNORECASE,
        )
        if not named:
            return None
        value = named.group(1).strip(" .\"'“”‘’")
        if re.fullmatch(r"(?:nog\s+)?niet\s+(?:gekozen|bepaald|ingevuld)|not\s+(?:chosen|decided|entered)", value, re.I):
            return None
        if re.fullmatch(r"(?:gelijk|hetzelfde|ongewijzigd|same|unchanged|unverändert)(?:\s+(?:houden|laten|keep|behouden))?", value, re.I):
            return None
        return value or None

    @classmethod
    def explicit_draft_rename(cls, text: str) -> Optional[str]:
        """A typed name correction to an open draft, never a read question."""
        message = str(text or "")
        if "?" in message or re.search(r"\b(?:maak|create|erstelle)\b.+\b(?:nieuw|nieuwe|new|andere|another)\b", message, re.I):
            return None
        if not re.search(
            r"\b(?:noem\s+(?:de|het|een)\s+(?:setup|strategie|plan|bot)|"
            r"noem\s+(?:deze|dit)\s+(?:nieuwe?\s+)?(?:setup|strategie|plan|bot)|"
            r"naam\s+van\s+(?:alleen\s+)?(?:dit|deze)\s+concept|"
            r"(?:wijzig|verander|pas)\b.{0,120}\b(?:conceptnaam|naam)\s+(?:exact\s+)?naar|"
            r"(?:de|the)\s+nieuwe\s+(?:conceptnaam|naam)\s+is|"
            r"(?:de|the)\s+(?:naam|name)\s+(?:is|moet|should)|"
            r"(?:corrigeer|correct|correctie)\s+(?:de|the)?\s*(?:naam|name))\b",
            message, re.I,
        ):
            return None
        return cls._name_input_from_text(message)

    @classmethod
    def _explicit_indicator_action_pair(cls, text: str) -> tuple[str, str] | None:
        # An explicit exclusion is not a second target market. Without such
        # an exclusion, two different pairs remain ambiguous and no pair is
        # promoted into a confirmable financial action.
        target_text = re.sub(
            r"\b(?:laat|leave|lass)\s+[A-Za-z0-9]{2,10}/[A-Za-z0-9]{2,10}"
            r"\s+(?:ongemoeid|unchanged|in\s+ruhe)\b",
            " ", text, flags=re.IGNORECASE,
        )
        return requested_catalog_trading_pair(target_text)

    @classmethod
    def explicit_weekly_dca_day_update(cls, text: str) -> dict[str, object]:
        """A named weekday on an existing DCA setup changes its trigger too."""
        message = str(text or "").casefold()
        if not re.search(r"\b(?:setup|set-up|dca)\b", message):
            return {}
        if not re.search(
            r"\b(?:voeg|toevoeg\w*|zet|stel|instell\w*|wijzig|verander|pas|"
            r"add|set|change|update|füge|hinzufüg\w*|setze|ändere)\b", message,
        ):
            return {}
        if re.search(r"\b(?:voeg|zet|stel|wijzig|verander|pas|add|set|change|update)\b"
                     r"[^.!?\n]{0,35}\bniet\b[^.!?\n]{0,35}\btoe\b", message):
            return {}
        weekdays = {
            cls._canonical_dca_day(match.group(0))
            for match in re.finditer(
                r"\b(?:maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|"
                r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
                r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)\b",
                message,
            )
        }
        if len(weekdays) != 1:
            return {}
        return {"dca_trigger_mode": "calendar", "dca_day": weekdays.pop()}

    @classmethod
    def _natural_changed_fields(cls, text: str, *, contract: OperationContract) -> dict[str, object]:
        """Capture one explicit natural-language change for a typed update slot.

        The action contract deliberately exposes ``changed_fields`` as one
        typed object; the downstream adapter remains the authority for which
        fields it accepts.  This parser only serializes an explicitly stated
        ``field -> value`` pair and does not infer a change from prose.
        """
        structured = cls._structured_changed_fields(text)
        if structured:
            return structured
        changes: dict[str, object] = {}
        if contract.operation_id == "update_setup":
            weekday_change = cls.explicit_weekly_dca_day_update(text)
            if weekday_change:
                return weekday_change
        if contract.operation_id == "update_indicator_configuration":
            weight = re.search(
                r"\b(?:weging|gewicht|weight|gewichtung)\b[^.;\n]{0,100}?"
                r"\b(?:naar|to|auf)\s+(laag|low|niedrig|normaal|normal|hoch|hoog|high)\b",
                text, re.IGNORECASE,
            )
            if weight:
                changes["weight"] = {
                    "laag": 0.6, "low": 0.6, "niedrig": 0.6,
                    "normaal": 1.0, "normal": 1.0,
                    "hoog": 2.0, "high": 2.0, "hoch": 2.0,
                }[weight.group(1).casefold()]
                return changes
        if contract.operation_id == "update_strategy":
            mode = re.search(
                r"\b(?:naar|to|auf)\s+(manual|handmatig|automatic|automatis\w*|fest(?:e)?|"
                r"fixed|vast|custom|aangepast|individuell|benutzerdefiniert)\b",
                text,
                re.IGNORECASE,
            )
            if mode:
                raw_mode = mode.group(1).casefold()
                canonical_mode = {
                    "handmatig": "fixed", "manual": "fixed", "fixed": "fixed", "vast": "fixed",
                    "fest": "fixed", "feste": "fixed", "automatic": "automatic",
                    "aangepast": "custom", "individuell": "custom", "benutzerdefiniert": "custom",
                }.get(raw_mode, "automatic" if raw_mode.startswith("automatis") else raw_mode)
                changes["execution_mode"] = canonical_mode
            changes.update(cls._strategy_trade_inputs(text))
            amount_transition = re.search(
                r"\b(?:base\s*amount|amount|basisinleg|basis\s*bedrag|basisbetrag|grundbetrag|bedrag|betrag)\b"
                r"[^\n]{0,160}?\b(?:naar|to|auf|op|at|setze\s+auf)\s+"
                r"(?:€|eur|euro)?\s*([0-9][0-9.,]*|honderd|duizend|hundred|thousand|hundert|tausend)"
                r"(?:\s*(?:€|eur|euro|euros))?\b",
                text,
                re.IGNORECASE,
            )
            if amount_transition:
                changes["base_amount"] = cls._typed_numeric_value(amount_transition.group(1))
            amount_per_execution = re.search(
                r"\b(?:naar|to|auf|op|at)\s+"
                r"(?:€|eur|euro)?\s*([0-9][0-9.,]*|honderd|duizend|hundred|thousand|hundert|tausend)"
                r"(?:\s*(?:€|eur|euro|euros))?\s+"
                r"(?:per\s+(?:uitvoering|keer|trade)|per\s+execution|je\s+ausf[uü]hrung)\b",
                text,
                re.IGNORECASE,
            )
            if amount_per_execution:
                changes["base_amount"] = cls._typed_numeric_value(amount_per_execution.group(1))
        # The action contract deliberately has one ``changed_fields`` slot,
        # while the owning domain services keep their field allowlists.  Parse
        # common natural-language update clauses into those canonical domain
        # keys before the generic field/value parser sees possessives such as
        # "its timeframe" or a German object name.
        domain_fields = {
            "update_setup": {"timeframe"},
            "update_strategy": {"base_amount"},
            "update_bot": {"budget_total_eur"},
        }.get(contract.operation_id, set())

        if contract.operation_id == "update_bot":
            budget_transition = re.search(
                r"\b(?:budget|totaalbudget|total\s+budget|gesamtbudget)\b"
                r"[^\n]{0,160}?\b(?:naar|to|auf|op|at|setze\s+auf)\s+"
                r"(?:€|eur|euro)?\s*([0-9][0-9.,]*|honderd|duizend|hundred|thousand|hundert|tausend)"
                r"(?:\s*(?:€|eur|euro|euros))?\b",
                text,
                re.IGNORECASE,
            )
            if budget_transition:
                changes["budget_total_eur"] = cls._typed_numeric_value(
                    budget_transition.group(1)
                )

        # Natural update requests often describe both the old and new value:
        # "Wijzig deze setup van timeframe 4H naar 1D."  The old value is
        # context, not another mutation. Bind only the final value to the
        # registry-owned changed_fields slot.
        if contract.operation_id == "update_setup":
            timeframe_transition = re.search(
                r"\b(?:wijzig|verander|change|update|aktualisiere|ändere)\b"
                r"[^,.!?\n]{0,100}?\b(?:van|from|von)\s+"
                r"(?:(?:timeframe|time\s*frame|tijdframe|zeitrahmen)\s+)?"
                r"[\w-]+\s+(?:naar|to|auf)\s+([\w-]+)",
                text,
                re.IGNORECASE,
            )
            if timeframe_transition:
                changes["timeframe"] = FinnV2SetupInputCatalog.canonical_input(
                    "timeframe", timeframe_transition.group(1)
                )
            if "timeframe" not in changes:
                # A correction may refer to the selected object as "die" or
                # "that one". The explicit new timeframe still belongs to
                # changed_fields even when the noun "timeframe" is omitted.
                short_transition = re.search(
                    r"\b(?:naar|to|auf)\s+([0-9]+\s*(?:m|min|h|d|w|mo))\b",
                    text, re.IGNORECASE,
                )
                if short_transition:
                    changes["timeframe"] = FinnV2SetupInputCatalog.canonical_input(
                        "timeframe", short_transition.group(1)
                    )
        canonical_clauses = (
            ("timeframe", r"(?:its\s+)?(?:timeframe|time\s*frame|tijdframe|zeitrahmen)"),
            ("base_amount", r"(?:the\s+)?(?:base\s*amount|basisinleg|basis\s*bedrag|basisbetrag|grundbetrag)"),
            ("budget_total_eur", r"(?:the\s+)?(?:total\s+budget|budget|totaalbudget|gesamtbudget)"),
        )
        for field, aliases in canonical_clauses:
            if field not in domain_fields:
                continue
            if field in changes:
                continue
            natural = re.search(
                rf"\b(?:zet|set|setze|wijzig|verander|change|aktualisiere)\s+"
                rf"(?:mijn|my|de|het|the|den|die|das)?\s*{aliases}\s+"
                r"(?:naar|to|auf|als|op|on)\s+[\"']?([^,.!?\n]{1,80})",
                text,
                re.IGNORECASE,
            )
            if natural:
                value = natural.group(1).strip(" .\"'")
                if value:
                    value = re.sub(r"\s*(?:eur|euro|€)\s*$", "", value, flags=re.IGNORECASE).strip()
                    value = cls._typed_numeric_value(value)
                    changes[field] = FinnV2SetupInputCatalog.canonical_input(field, value)
            if field in changes:
                continue
            field_then_object = re.search(
                rf"\b(?:zet|set|setze|wijzig|verander|change|aktualisiere)\s+"
                rf"(?:mijn|my|de|het|the|den|die|das)?\s*{aliases}\b"
                r"[^,.!?\n]{0,120}?\s+(?:naar|to|auf|als|op|on)\s+"
                r"(?:€|eur|euro)?\s*[\"']?([^,.!?\n]{1,80})",
                text,
                re.IGNORECASE,
            )
            if field_then_object:
                value = field_then_object.group(1).strip(" .\"'")
                value = re.sub(r"\s*(?:eur|euro|€)\s*$", "", value, flags=re.IGNORECASE).strip()
                value = cls._typed_numeric_value(value)
                changes[field] = FinnV2SetupInputCatalog.canonical_input(field, value)
            if field in changes:
                continue
            # Users often name the object before the requested field, for
            # example: "Wijzig setup My Plan naar timeframe 1D". Keep the
            # owner-scoped object reference separate and bind only the
            # canonical field/value tail to changed_fields.
            object_then_field = re.search(
                rf"\b(?:wijzig|verander|change|update|aktualisiere|pas)\s+"
                rf"(?:mijn|my|deze|dit|this|het|the|den|die|das|dieses|de)?\s*{re.escape(contract.domain)}\b"
                rf"[^,.!?\n]{{0,80}}?(?:\s+aan)?\s+(?:naar|to|auf|als|op|on)\s+{aliases}\s+"
                r"(?:naar|to|auf|als|op|on)?\s*[\"']?([^,.!?\n]{1,80})",
                text,
                re.IGNORECASE,
            )
            if object_then_field:
                value = object_then_field.group(1).strip(" .\"'")
                if value:
                    changes[field] = FinnV2SetupInputCatalog.canonical_input(field, value)
        if changes:
            return changes
        # Prefer the final imperative in a natural update sentence. Object
        # names can themselves contain words such as "Update", which must
        # never become a changed-field name.
        match = re.search(
            r"\b(?:zet|set|setze|ändere)\s+"
            r"(?:mijn|my|deze|dit|this|het|the|den|die|das|dieses|de)?\s*([\w -]{2,48}?)\s+"
            r"(?:naar|to|auf|als|op|on)\s+[\"']?([^,.!?\n]{1,80})",
            text,
            re.IGNORECASE,
        )
        if not match:
            # In a compound request, the initial update verb describes the
            # object ("update that setup") while the later change clause
            # owns the field/value pair. Prefer that explicit clause so it
            # cannot be serialized as a synthetic field name.
            match = re.search(
                r"\b(?:wijzig|verander|change|aktualisiere)\s+"
                r"(?:mijn|my|deze|dit|this|het|the|den|die|das|dieses|de)?\s*([\w -]{2,48}?)\s+"
                r"(?:naar|to|auf|als|op|on)\s+[\"']?([^,.!?\n]{1,80})",
                text,
                re.IGNORECASE,
            )
        if not match:
            match = re.search(
                r"\b(?:wijzig|verander|change|update|aktualisiere)\s+"
            r"(?:mijn|my|deze|dit|this|het|the|den|die|das|dieses|de)?\s*([\w -]{2,48}?)\s+"
            r"(?:naar|to|auf|als|op|on)\s+[\"']?([^,.!?\n]{1,80})",
            text,
            re.IGNORECASE,
            )
        if not match:
            # Natural action requests commonly attach a typed update after the
            # object reference ("werk ... bij met timeframe 1 uur"). This is
            # still an explicit field/value pair, not inferred state.
            match = re.search(
                r"\b(?:met|with|en\s+zet|and\s+set|und\s+setze)\s+"
                r"(?:deze|dit|this|het|the|den|die|das|dieses|de)?\s*([\w -]{2,48}?)\s+"
                r"(?:(?:naar|to|auf|als|op|on)\s+)?[\"']?([^,.!?\n]{1,80})",
                text,
                re.IGNORECASE,
            )
        if not match:
            return {}
        field = re.sub(r"\s+", "_", match.group(1).strip().casefold())
        # Object names are supplied by the selected registry contract; remove
        # only that object prefix, never a domain-specific list of fields.
        domain_prefix = f"{contract.domain}_"
        if field.startswith(domain_prefix):
            field = field[len(domain_prefix):]
        field = re.sub(r"^\d+_", "", field)
        field = {
            "naam": "name",
            "namen": "name",
            "titel": "name",
            "tijdframe": "timeframe",
            "time_frame": "timeframe",
            "periode": "period",
            "basisinleg": "base_amount",
            "basis_bedrag": "base_amount",
            "bedrag": "base_amount",
        }.get(field, field)
        value = match.group(2).strip(" .\"'")
        if not field or not value:
            return {}
        # The domain services remain the sole authority for mutable fields.
        # A broad natural-language fallback must never turn an object name
        # (for example "deze strategie terug") into a synthetic JSON key that
        # reaches proposal validation and crashes the lifecycle.
        from backend.schemas.bot_schema import BotConfigUpdateSchema
        from backend.services.setup_service import SetupService
        from backend.services.strategy_service import StrategyService

        allowed_fields = {
            "update_setup": SetupService.UPDATE_ALLOWED_FIELDS,
            "update_strategy": StrategyService.UPDATE_ALLOWED_FIELDS,
            "update_bot": frozenset(BotConfigUpdateSchema.__fields__) | {"budget"},
        }.get(contract.operation_id)
        if allowed_fields is not None and field not in allowed_fields:
            return {}
        # Currency is presentation around an otherwise explicit numeric action
        # value; preserve the number's type instead of sending a prose value to
        # the action adapter.
        value = re.sub(r"^\s*(?:eur|euro|€)\s*", "", value, flags=re.IGNORECASE)
        value = re.sub(r"\s*(?:eur|euro|€)\s*$", "", value, flags=re.IGNORECASE).strip()
        lowered = value.casefold()
        if lowered in {"true", "waar", "ja", "yes"}:
            typed_value: object = True
        elif lowered in {"false", "onwaar", "nee", "no"}:
            typed_value = False
        elif re.fullmatch(r"\d+(?:[.,]\d+)*", value):
            typed_value = cls._typed_numeric_value(value)
        else:
            typed_value = value
        return {field: FinnV2SetupInputCatalog.canonical_input(field, typed_value)}

    @staticmethod
    def _indicator_matches_in_text(text: str) -> list[dict[str, object]]:
        """Find distinct catalog identities with their positions in the request."""
        normalized = re.sub(r"[\s_-]+", " ", text.casefold()).strip()
        definitions = [
            *get_active_technical_indicator_definitions(),
            *get_active_macro_indicator_definitions(),
            *get_active_market_indicator_definitions(),
        ]
        matches: list[dict[str, object]] = []
        for definition in definitions:
            name = str(definition.get("name") or "").strip()
            category = str(definition.get("category") or "").strip()
            display = str(definition.get("display_name") or "").strip()
            aliases = [str(alias or "").strip() for alias in definition.get("aliases") or []]
            variants = {
                name,
                display,
                name.replace("_", " "),
                display.replace("_", " "),
                *aliases,
                *(alias.replace("_", " ") for alias in aliases),
            }
            positions = [
                match.start()
                for variant in variants if variant
                for match in [re.search(rf"(?<!\w){re.escape(variant.casefold())}(?!\w)", normalized)]
                if match is not None
            ]
            if positions:
                matches.append({"name": name, "category": category, "start": min(positions)})
        return sorted(matches, key=lambda item: int(item["start"]))

    @classmethod
    def _indicator_input_from_text(cls, text: str) -> Optional[dict[str, str]]:
        """Choose a named indicator only when the user's target is unambiguous."""
        matches = cls._indicator_matches_in_text(text)
        normalized = re.sub(r"[\s_-]+", " ", text.casefold()).strip()
        if len(matches) == 1:
            before = normalized[max(0, int(matches[0]["start"]) - 25):int(matches[0]["start"])]
            indicator_clause = re.split(r"[.;]", normalized[int(matches[0]["start"]):], maxsplit=1)[0]
            if (
                re.search(r"\b(?:geen|niet|zonder|no|not|without|kein\w*|ohne|in plaats van|instead of|anstatt)\s+$", before)
                or re.search(r"\b(?:of|or|oder)\s+[\w-]+", indicator_clause)
                or re.search(r"\b(?:wil(?:len)?\s+(?:ik|we)\s+niet|do\s+not\s+want|don't\s+want|niet|not|nicht)\b", indicator_clause)
            ):
                return None
            return {"name": str(matches[0]["name"]), "category": str(matches[0]["category"])}
        if len(matches) < 2:
            return None
        correction = re.search(r"\b(?:geen|no|kein\w*)\b[^.;]{0,60}\b(?:maar|but|sondern)\b", normalized)
        if correction:
            chosen = [item for item in matches if int(item["start"]) >= correction.end()]
            if len(chosen) == 1:
                return {"name": str(chosen[0]["name"]), "category": str(chosen[0]["category"])}
        replacement = re.search(r"\b(?:in plaats van|instead of|anstatt)\b", normalized)
        if replacement:
            chosen = [item for item in matches if int(item["start"]) < replacement.start()]
            if len(chosen) == 1:
                return {"name": str(chosen[0]["name"]), "category": str(chosen[0]["category"])}
        return None

    @staticmethod
    def _trim_setup_name_clause(value: str) -> str:
        """Exclude trailing non-persistence instructions from a display name."""
        value = re.split(
            r"\s+(?:en|and|und)\s+(?:elke|iedere|every|jede[nrsm]?|"
            r"wekelijks|weekly|maandelijks|monthly)\b.*",
            value,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        return re.split(
            r"\s+(?:(?:en|and|aber|but)\s+)?(?:sla\s+(?:niets|het)?\s*op|"
            r"(?:en|and|und)\s+(?:het\s+|the\s+|dem\s+)?(?:timeframe|tijdframe|time\s*frame)\b.*|"
            r"(?:en\s+koop|and\s+buy|und\s+kauf\w*)\b.*|"
            r"(?:do\s+not|don't)\s+(?:save|write|persist)(?:\s+(?:it|the\s+setup|anything))?(?:\s+yet)?|"
            r"save\s+(?:nothing|it)|without\s+(?:saving|writing|persisting)\s+(?:it|anything)(?:\s+yet)?|"
            r"speicher\s+(?:nichts|es))\b",
            value,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .")

    @staticmethod
    def _trim_linked_strategy_clause(value: str) -> str:
        """Keep a bot display name separate from strategy and budget details."""
        name = re.split(
            r"\s+(?:(?:voor|for|f.r)\s+(?:de\s+|the\s+|die\s+)?|"
            r"(?:gekoppeld|verbonden)\s+aan\s+(?:de\s+)?|"
            r"(?:linked|connected)\s+to\s+(?:the\s+)?|"
            r"(?:verknuepft|verknüpft|verbunden)\s+mit\s+(?:der\s+|die\s+)?)"
            r"(?:strategie|strategy)\b.*",
            value,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        return re.split(
            r"\s+(?:(?:en|and|und)\s+|(?:met|with|mit)\s+)"
            r"(?:(?:een|a|an|einem?)\s+)?"
            r"(?:budget|totaalbudget|total\s+budget|gesamtbudget)\s*"
            r"(?:van|of|von|is|:|=)?\s*(?:€|eur|euros?|euro|\$)?\s*"
            r"\d+(?:[.,]\d+)?\b.*",
            name,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .")

    @staticmethod
    def _is_missing(value: object) -> bool:
        return value is None or (isinstance(value, str) and not value.strip()) or (
            isinstance(value, (list, tuple, dict)) and not value
        )

    @staticmethod
    def _canonical_input(field: str, value: object) -> object:
        if field == "profile_fields":
            from backend.domain.finn_trader_profile_action_contract import validate_profile_fields

            try:
                return validate_profile_fields(value)
            except ValueError:
                return None
        if field == "benchmark_zone_percents":
            if not isinstance(value, (list, tuple)) or len(value) != 5:
                return None
            numbers = [FinnV2OperationStateService._typed_numeric_value(item) for item in value]
            return numbers if all(type(item) in {int, float} for item in numbers) else None
        if field == "entry_signal":
            try:
                return validate_entry_signal(value)
            except ValueError:
                return None
        if field == "price_currency":
            return str(value).strip().upper() if str(value).strip().upper() in {"EUR", "USD", "USDT"} else None
        if field in {"entry", "entry_price", "stop_loss", "base_amount", "quantity"}:
            numeric = FinnV2OperationStateService._typed_numeric_value(value)
            return numeric if isinstance(numeric, (int, float)) and not isinstance(numeric, bool) else None
        if field == "direction":
            normalized = str(value or "").strip().lower()
            return normalized if normalized in {"long", "short"} else None
        if field == "entry_type":
            return "limit" if str(value or "").strip().lower() == "limit" else None
        if field == "quote_currency":
            normalized = str(value or "").strip().upper()
            return normalized if normalized in {"EUR", "USDT", "USD"} else None
        if field == "targets":
            if not isinstance(value, (list, tuple)) or not value:
                return None
            numbers = [FinnV2OperationStateService._typed_numeric_value(item) for item in value]
            return numbers if all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in numbers) else None
        if field == "risk_profile":
            return FinnV2OperationStateService._canonical_risk_profile(str(value))
        if field == "changed_fields" and isinstance(value, Mapping):
            return {
                key: FinnV2OperationStateService._canonical_input(key, item)
                for key, item in value.items()
            }
        if field == "execution_mode":
            return FinnV2OperationStateService._canonical_execution_mode(str(value))
        if field == "category":
            return FinnV2OperationStateService._canonical_category(str(value))
        if field == "dca_frequency":
            return FinnV2OperationStateService._canonical_dca_frequency(str(value))
        if field == "dca_trigger_mode":
            normalized = str(value or "").strip().casefold()
            return normalized if normalized in {"calendar", "benchmark"} else None
        if field == "dca_day":
            return FinnV2OperationStateService._canonical_dca_day(str(value))
        return FinnV2SetupInputCatalog.canonical_input(field, value)

    @staticmethod
    def _canonical_dca_frequency(value: str) -> Optional[str]:
        lowered = value.casefold()
        for token, canonical in (
            ("daily", "daily"), ("dagelijks", "daily"), ("taeglich", "daily"), ("täglich", "daily"),
            ("weekly", "weekly"), ("wekelijks", "weekly"), ("woechentlich", "weekly"), ("wöchentlich", "weekly"),
            ("monthly", "monthly"), ("maandelijks", "monthly"), ("monatlich", "monthly"),
        ):
            if re.search(rf"\b{token}\b", lowered):
                return canonical
        return None

    @staticmethod
    def _canonical_category(value: str) -> Optional[str]:
        return {
            "market": "market", "markt": "market",
            "macro": "macro", "makro": "macro",
            "technical": "technical", "technisch": "technical", "technik": "technical",
        }.get(FinnV2SetupInputCatalog._comparison_text(value))

    @staticmethod
    def _canonical_dca_day(value: str) -> Optional[str]:
        lowered = FinnV2SetupInputCatalog._comparison_text(value).strip(" .!?;:,\"'“”")
        weekdays = {
            "monday": "monday", "maandag": "monday", "montag": "monday",
            "tuesday": "tuesday", "dinsdag": "tuesday", "dienstag": "tuesday",
            "wednesday": "wednesday", "woensdag": "wednesday", "mittwoch": "wednesday",
            "thursday": "thursday", "donderdag": "thursday", "donnerstag": "thursday",
            "friday": "friday", "vrijdag": "friday", "freitag": "friday",
            "saturday": "saturday", "zaterdag": "saturday", "samstag": "saturday",
            "sunday": "sunday", "zondag": "sunday", "sonntag": "sunday",
        }
        return weekdays.get(lowered) or (weekdays.get(lowered[:-1]) if lowered.endswith("s") else None)

    @staticmethod
    def _canonical_execution_mode(value: str) -> Optional[str]:
        lowered = value.casefold()
        if re.search(r"\b(?:fixed|vast(?:e)?|standaard|manual|handmatig|fest(?:e|er|es)?)\b", lowered):
            return "fixed"
        if re.search(r"\b(?:custom|aangepast|individuell|benutzerdefiniert)\b", lowered):
            return "custom"
        if re.search(r"\b(?:automatic|automatis\w*)\b", lowered):
            return "automatic"
        return None

    def _canonicalize_inputs(self, values: Mapping[str, object], *, manual_trade: bool = False) -> dict[str, object]:
        if not manual_trade:
            return {key: self._canonical_input(key, value) for key, value in values.items()}
        financial = {"entry_price", "quantity", "stop_loss", "targets", "risk_budget_quote"}
        return {key: value if key in financial else self._canonical_input(key, value)
                for key, value in values.items()}
