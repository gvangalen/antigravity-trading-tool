"""Deterministic facts extracted before selecting a FINN V2 operation.

This service deliberately stops at facts that can be established without a
model: explicit assets, entity mentions, polarity and conversational
references.  It does not choose modes, scopes or tools; that remains the
operation registry's responsibility.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Mapping, Optional

from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG, resolve_catalog_symbol, resolve_catalog_symbol_in_text
from backend.services.watchlist_conversation_service import replacement_mentions
from backend.domain.finn_v2_setup_input_catalog import FinnV2SetupInputCatalog
from backend.domain.technical_indicator_catalog import get_active_technical_indicator_definitions
from backend.domain.macro_indicator_catalog import get_active_macro_indicator_definitions
from backend.domain.market_indicator_catalog import get_active_market_indicator_definitions


@dataclass(frozen=True)
class FinnV2PreprocessedRequest:
    original_text: str
    normalized_text: str
    language: str
    action_polarity: str
    explicit_entities: tuple[str, ...]
    primary_entity: Optional[str]
    explicit_target_asset: Optional[str]
    referenced_asset: Optional[str]
    workspace_context_asset: Optional[str]
    conversation_reference_markers: tuple[str, ...]
    discourse_act: str
    possible_slot_answer: Optional[str]
    domain_hint: str = "unknown"
    financial_concept: Optional[str] = None
    financial_execution_intent: bool = False
    ambiguous_reference: bool = False
    explicit_plan_subject: bool = False
    linked_graph_relationship: bool = False
    guidance_requested: bool = False


class FinnV2RequestPreprocessorService:
    """Extract user-provided facts without creating a parallel intent router."""

    _ACTION_PATTERNS = (
        ("confirm", ("bevestig", "confirm")),
        # Dutch separable verbs may put the object between "voer" and
        # "uit" ("voer dit voorstel uit"). The imperative stem is still
        # an unambiguous execution act once the registry resolves its domain.
        ("execute", ("uitvoeren", "execute", "voer", "verplaats", "transfer", "stort", "kaufe", "verkaufe")),
        ("remove", ("verwijder", "remove", "haal", "halen", "stop met")),
        ("add", ("voeg", "add", "toevoeg", "zet op", "volg", "füge", "fuege", "hinzufüg", "hinzufueg")),
        # Starting a new bot configuration is a create request. Live
        # activation needs an explicit activation verb or live-order context.
        ("activate", ("activeer", "activate", "schakel", "inschakel", "zet live", "go live")),
        ("update", ("wijzig", "update", "pas aan", "verbeter", "improve", "optimise", "optimize")),
        ("create", (
            "maak", "maken", "create", "prepare", "preparing", "sketch", "ontwerp", "stel", "bereid", "start",
            "voorbereid", "erstell", "anleg",
        )),
        ("evaluate", ("beoordeel", "evaluate", "assess", "bewert", "zwak", "risico", "past", "fit", "ontbrek", "ontbreek", "vertrouwen")),
    )
    # These are assessment predicates, not operation routes.  Combined with
    # an explicitly detected plan subject they constrain the model's semantic
    # frame: a request to diagnose a plan is not a request to clarify a change.
    _PLAN_ASSESSMENT_TERMS = (
        "kwetsbaar", "fragiel", "robuust", "weerbaar", "sterk", "zwak", "risico", "onderbouw", "beteken",
        "wring", "probleem", "tekort", "kwaliteit", "verbeter",
        "vulnerable", "fragile", "robust", "resilient", "strong", "weak", "risk", "evidence",
        "vulnerability", "quality", "improve", "mean for", "meaning for",
        "verletzlich", "fragil", "robust", "widerstandsfähig", "stark", "schwach", "risiko", "beleg",
        "schwachstelle", "qualität", "verbesser", "bedeut",
    )
    # A consequence request about an existing bot is an assessment of that
    # bot's operational impact.  It needs the evaluate_bot evidence contract,
    # not the narrower linked-bot identity read.
    _BOT_CONSEQUENCE_TERMS = (
        "gevolg", "gevolgen", "impact", "uitwerking", "consequentie",
        "consequence", "consequences", "implication", "implications",
        "auswirkung", "auswirkungen", "folge", "folgen", "konsequenz",
    )
    _ENTITY_TERMS = {
        "manual_trade_plan": (
            "handmatig tradevoorstel", "handmatig tradeplan",
            "manual trade plan", "manual trade proposal", "manueller tradeplan",
        ),
        "watchlist": ("watchlist", "volglijst", "follow", "gevolgde", "marktenlijst"),
        "indicator_configuration": (
            "indicator",
            "indikator",
            "indikatoren",
            "indikatoreinstellung",
            "indikatoreinstellungen",
            "indicatorconfiguratie",
            "technische configuratie",
            "technical configuration",
            "signaal",
            "signalen",
            "trendindicator",
            "rsi",
            "vwap",
            "volume",
            "ma200",
            "ma_200",
            "marktregime",
        ),
        "profile": (
            "profiel", "traderprofiel", "risicoprofiel", "tradingstijl",
            "profile", "trader profile", "trading profile", "risk profile", "trading style",
            "traderprofil", "risikoprofil", "risikostil",
        ),
        "setup": ("setup", "set-up", "opzet", "positie-opzet"),
        "strategy": ("strategie", "strategy", "methode", "method"),
        "scores": (
            "score", "scores", "scorecard", "scorekaart", "score overview",
            "score overzicht", "bewertung", "bewertungen", "punktzahl",
        ),
        "bot": ("bot", "robot", "automation", "automatisering"),
        "review": (
            "weekreflectie", "wekelijkse reflectie", "weekly reflection", "wochenreflexion",
            "gesloten trade", "gesloten trades", "afgesloten trade", "afgesloten trades",
            "papertrade", "papertrades", "paper-trade", "paper-trades", "trade-review", "tradereview", "trade-reflectie",
            "trade reflection", "closed trade", "closed trades", "trade review",
            "tradehistorie", "trade history",
        ),
        "plan": (
            "plan",
            "plaatje",
            "voorwaarde",
            "zwakste",
            "betrouwbaar",
            "handelsaanpak",
            "aanpak",
            "handelswijze",
            "tradingaanpak",
            "trading approach",
            "handelsplan",
            "trading plan",
        ),
        # Portfolio remains a financial object. Its registered operations are
        # read-only or evidence-grounded evaluation; execution stays outside
        # the V1 action contract.
        "portfolio": ("portfolio", "portefeuille"),
        "asset": (
            "asset", "instrument", "symbool", "symbol", "coin", "aandeel", "effect",
            "security", "share", "equity", "wertpapier", "aktie", "workspace", "werkruimte",
            "markt", "belegging", "investment",
        ),
    }
    _CANONICAL_INDICATOR_TERMS = tuple(sorted({
        variant.casefold()
        for definition in (
            *get_active_technical_indicator_definitions(),
            *get_active_macro_indicator_definitions(),
            *get_active_market_indicator_definitions(),
        )
        for variant in (
            str(definition.get("name") or ""),
            str(definition.get("display_name") or ""),
            str(definition.get("name") or "").replace("_", " "),
            str(definition.get("display_name") or "").replace("_", " "),
            *(str(alias or "") for alias in definition.get("aliases") or []),
            *(str(alias or "").replace("_", " ") for alias in definition.get("aliases") or []),
        )
        if variant
    }))
    _REFERENCE_MARKERS = {
        "previous_verified_conclusion": (
            "die conclusie", "dat antwoord", "eerder antwoord", "onderbouw",
            "waarop baseer", "waar baseer", "welk bewijs", "waarom concludeerde",
            "wat weet je daarvan zeker", "wat weet je zeker", "waar ben je zeker van",
            "what do you know for sure", "what are you certain of",
            "was weißt du darüber sicher", "was weisst du darueber sicher",
            "leg de eerdere", "evidence achter", "vastgelegde feiten",
            "feiten achter", "gegeven oordeel", "zojuist gegeven oordeel",
            "vorige oordeel", "eerdere oordeel", "vorige beoordeling", "eerdere beoordeling",
            "previous judgment", "previous verdict",
        ),
        "contextual_implication": (
            "wat betekent dat", "wat houdt dat in", "welk gevolg heeft dat",
            "wat betekent die", "wat zou dit veranderen", "wat verandert dit",
            "what does that mean for", "what would this change", "what does this change",
            "was bedeutet das fuer", "was wuerde das aendern", "was wuerde das an",
            "was aendert das",
        ),
        "reformulation": (
            "korter", "eenvoudiger", "simpler", "more simply",
            "herformuleer",
            "herschrijf",
            "anders formuleren",
            "andere woorden",
            "compacter",
            "conclusie anders", "hetzelfde oordeel opnieuw", "zelfde oordeel opnieuw",
            "zeg hetzelfde eenvoudiger", "say the same judgment again", "same verdict again",
            "restate your previous assessment", "explain that conclusion more simply",
            "gleiches urteil noch einmal", "gleiches urteil erneut", "formuliere diese einschätzung einfacher",
        ),
        "contextual_entity": (
            "die setup", "die strategie", "die bot", "die gekoppelde bot",
            "zojuist", "net aangemaakt", "net aangemaakte", "net gemaakt", "net gemaakte",
            "just created", "recently created",
            "de besproken setup", "de besproken strategie", "de besproken bot",
            "diezelfde setup", "diezelfde strategie", "diezelfde bot",
            "dezelfde setup", "dezelfde strategie", "dezelfde bot",
            "hetzelfde plan",
            "that setup", "that strategy", "that bot",
            "that same setup", "that same strategy", "that same bot",
            "the same setup", "the same strategy", "the same bot",
            "dieselbe setup", "dieselbe strategie", "derselbe bot", "denselben bot",
            "dat plan", "deze asset",
        ),
    }
    _TIMEFRAME_VALUE = re.compile(r"\b(?:[1-9]\d*(?:m|h|d|w))\b", re.IGNORECASE)
    _COMPOUND_ENTITY_PATTERNS = {
        # Dutch and English compound nouns can join an explicit asset name to
        # an indicator subject without whitespace. These are request facts,
        # not an operation decision; the structured selector still owns the
        # contract selection.
        "indicator_configuration": re.compile(
            r"(?:indicator(?:en)?(?:configuratie|instellingen|settings)?|"
            r"signal(?:settings|configuration)?|technical(?:settings|configuration)?)",
            re.IGNORECASE,
        ),
        # Dutch trading setup compounds are valid financial nouns, while
        # unrelated words such as ``kamerplant`` must never inherit ``plan``.
        "setup": re.compile(
            r"\b(?:swing|trade|position|dca|handels|positie)[-_]?(?:setup|opzet)\b"
            r"|\b(?:setup|opzet)concept\b",
            re.IGNORECASE,
        ),
        # Relationship compounds name the bot as part of a graph overview.
        # Keeping these lexical compounds here lets the registry distinguish
        # a whole-plan read from a request for only the active setup.
        "bot": re.compile(
            r"\b(?:bot|robot)[-_]?(?:relatie|relationship|koppeling|link)\b",
            re.IGNORECASE,
        ),
    }

    def preprocess(
        self,
        *,
        message: str,
        workspace_hints: Optional[Mapping[str, object]] = None,
        client_context: Optional[Mapping[str, object]] = None,
    ) -> FinnV2PreprocessedRequest:
        original = str(message or "").strip()
        normalized = re.sub(r"\s+", " ", original.casefold()).strip()
        asset = self._asset_from_text(original)
        context_asset = self._asset_from_context(workspace_hints, client_context)
        entity_positions = self._entity_positions(normalized)
        if "bot" in entity_positions:
            bot_status_position = self._first_term_position(
                normalized, ("live", "status", "draait", "actief")
            )
            if bot_status_position is not None:
                entity_positions["bot_status"] = bot_status_position
        entities = tuple(entity_positions)
        plan_components = {"indicator_configuration", "setup", "strategy", "bot"}
        relational_components = plan_components.intersection(entities)
        relational_graph = len(relational_components) >= 2
        # A graph overview and a relationship question need different read
        # contracts. This is a typed grammatical fact; it does not select an
        # operation or inspect a particular asset, setup, or bot.
        linked_graph_relationship = relational_graph and bool(re.search(
            r"\b(?:gekoppel\w*|verbond\w*|verbund\w*|verkn(?:ue|ü)pf\w*|linked|connect\w*|associated|zugeordnet|"
            r"hoort|gehort|gehört|meiner\s+strategie|mijn\s+strategie)\b",
            normalized,
        ))
        explicit_plan = bool(re.search(
            r"\b(?:(?:mijn|my|mein(?:e[nsr]?)?)\s+)?(?:actieve\s+|active\s+|aktiven?\s+)?"
            r"(?:plan|handelsplan|handelsaanpak|tradingaanpak|aanpak|handelswijze|"
            r"trading\s+(?:plan|approach)|handelsansatz)\b",
            normalized,
        ))
        # A topology question about all graph nodes asks for the user's
        # complete plan. This is distinct from a request to find one linked
        # strategy or bot, which keeps the narrower linked-object contract.
        topology_plan_subject = len(relational_components) >= 3 and bool(re.search(
            r"\b(?:hoe|how|wie)\b[^?.!]{0,160}\b(?:gekoppeld|verbonden|connected|related|verbunden)\b",
            normalized,
        ))
        explicit_plan = explicit_plan or topology_plan_subject
        # Two linked plan entities are a graph request, not two isolated reads.
        # This remains a fact about the request's explicit nouns; the registry
        # remains responsible for selecting the graph contract and its tools.
        # A catalog-backed asset followed by a plan noun is an aggregate plan
        # subject even when the language writes the compound as one word.
        # This is grammar plus catalog evidence, not an asset-specific route.
        compound_plan_subject = bool(
            asset
            and re.search(r"(?:plan|strategie|strategy)\b", normalized)
        )
        # A concrete, stored approach for an explicitly named instrument is
        # a setup-shaped object. Broad diagnosis of an approach remains a
        # plan subject, so the concrete/configured modifier is required.
        concrete_setup_subject = bool(
            asset
            and re.search(r"\b(?:concrete|specifieke|configured|ready|klaarstaande|prepared)\b", normalized)
            and re.search(r"(?:handelsaanpak|trading approach)\b", normalized)
        )
        if concrete_setup_subject:
            explicit_plan = False
            entities = tuple("setup" if entity == "plan" else entity for entity in entities)
        if (relational_graph or explicit_plan or compound_plan_subject) and "plan" not in entities:
            entities = (*entities, "plan")
        # "mijn strategie ... mijn plan" commonly refers to one component
        # inside a plan. Keep ``plan`` as an aggregate entity only when it is
        # the sole entity or the user actually listed several components.
        if "plan" in entities and relational_components and not relational_graph and not explicit_plan:
            entities = tuple(entity for entity in entities if entity != "plan")
        # The aggregate plan is the semantic subject when the user explicitly
        # names several plan components. Otherwise preserve the first entity
        # mentioned in natural language for registry candidate ranking.
        created_entity = self._created_entity(normalized)
        primary_entity = created_entity or ("plan" if "plan" in entities and (relational_graph or explicit_plan or compound_plan_subject) else next(
            (entity for entity in entities if entity != "plan"),
            "plan" if "plan" in entities else None,
        ))
        references = tuple(
            marker
            for marker, terms in self._REFERENCE_MARKERS.items()
            if self._contains_any(normalized, terms)
        )
        # Evidence questions about a prior answer are semantically different
        # from requests to restyle that answer. Recognize the evidence and
        # prior-assessment noun classes together, including inflected forms,
        # without depending on one particular question wording.
        if (
            re.search(r"\b(?:bewijs\w*|bron\w*|feit\w*|evidence|sources?|facts?|beleg\w*|quell\w*|fakt\w*)\b", normalized)
            and re.search(r"\b(?:oordeel|conclusie|antwoord|advies|beoordeling|judg\w*|assessment|answer|conclusion|advice|verdict|urteil|antwort|einsch[aä]tzung|bewertung)\b", normalized)
            and "previous_verified_conclusion" not in references
        ):
            references = (*references, "previous_verified_conclusion")
        # A bare causal question is only a follow-up when the resolver later
        # finds persisted lineage.  Without that authority it becomes a
        # targeted clarification rather than an unrelated request.
        if re.fullmatch(r"(?:waarom|why|wieso|weshalb|warum)[?!\.\s]*", normalized):
            references = (*references, "previous_verified_conclusion")
        action = self._action_polarity(normalized)
        # "Maak de vorige beoordeling compacter" changes the wording of a
        # prior response, not a saved product object. The reformulation and
        # prior-answer markers are extracted independently of mutation verbs;
        # keep their read-only meaning when no concrete object is requested.
        if (
            action == "create"
            and "reformulation" in references
            and "previous_verified_conclusion" in references
            and not {"setup", "strategy", "bot", "indicator_configuration", "watchlist"}.intersection(entities)
        ):
            action = "read"
        if (
            action == "read"
            and re.search(
                r"\b(?:vat|summari[sz]e|fass\w*)\b.{0,100}"
                r"\b(?:vorig\w*|laatst\w*|previous|last|vorherig\w*|letzt\w*)\b.{0,50}"
                r"\b(?:antwoord|answer|antwort)\b",
                normalized,
            )
        ):
            # A summary of the released answer is a reformulation, even if
            # the user says "kort samenvatten" instead of "korter".
            references = tuple(dict.fromkeys((*references, "previous_verified_conclusion", "reformulation")))
        # A directed order remains an execution request when the user omits
        # the asset ("plaats een kooporder"). Missing inputs are resolved by
        # the action boundary, never by treating the request as a read.
        direct_market_order = self._is_direct_market_order_request(normalized)
        financial_execution_intent = self._is_explicit_financial_execution_intent(normalized) or bool(
            direct_market_order
        )
        # In a strategy-creation request, "koop alleen bij ..." describes a
        # conditional plan rule. It does not instruct FINN to buy now. Keep
        # direct orders (including "koop nu") inside the execution boundary.
        strategy_condition_request = bool(
            re.match(r"^\s*(?:maak|create|creëer|erstelle)\b[^.!?]{0,180}\b"
                     r"(?:strategie|strategy|paper[- ]strategie)\b", normalized)
            and re.search(r"(?:^|[.!?;]\s*)(?:koop|buy|kaufe)\s+alleen\s+bij\b|"
                          r"(?:^|[.!?;]\s*)(?:buy|kaufe)\s+only\s+(?:when|if)\b",
                          normalized)
            and not re.search(r"\b(?:koop|buy|kaufe)\s+nu\b|"
                              r"\b(?:plaats|place|submit)\s+(?:nu\s+)?(?:een\s+)?order\b",
                              normalized)
        )
        if strategy_condition_request:
            direct_market_order = False
            financial_execution_intent = False
            action = "create"
        dca_draft_request = action == "create" and bool(re.search(r"\b(?:smart\s*dca|dca)\b", normalized))
        positive_order_match = re.search(
            r"\b(?:koop|buy|kaufe)\s+(?:nu|now|sofort)\b|"
            r"\b(?:plaats|place|submit)\s+(?:nu\s+|now\s+)?"
            r"(?:een\s+|an?\s+)?(?:koop)?order\b",
            normalized,
        )
        positive_immediate_order = bool(
            positive_order_match and not re.match(
                r"\s+(?:niets|niks|geen|niet|nothing|no|not|nichts|kein\w*)\b",
                normalized[positive_order_match.end():],
            )
        )
        dca_schedule_request = bool(
            dca_draft_request
            and not positive_immediate_order
            and (
                re.search(
                    r"\b(?:koop|buy|kaufe)\s+(?:(?:dagelijks|wekelijks|maandelijks|"
                    r"daily|weekly|monthly)\b|"
                    r"(?:iedere|elke|every|jede[nr]?)\s+"
                    r"(?:(?:eerste|first|1e)\s+)?"
                    r"(?:dag|week|maand|day|month|maandag|dinsdag|woensdag|"
                    r"donderdag|vrijdag|zaterdag|zondag|monday|tuesday|wednesday|"
                    r"thursday|friday|saturday|sunday)\b)|"
                    r"\b(?:koop|buy|kaufe)\s+op\s+(?:maandag|dinsdag|woensdag|"
                    r"donderdag|vrijdag|zaterdag|zondag)\b|"
                    r"\b(?:aankoop|koop|purchase|buy)\b[^.!?;]{0,45}"
                    r"\bper\s+(?:dag|week|maand|day|month)\b",
                    normalized,
                )
                or re.search(
                    r"\b(?:koop|buy|kaufe)\s+(?:niets|niks|geen|niet|"
                    r"nothing|no|not|nichts|kein\w*)\b|"
                    r"\b(?:plaats|place|submit)\s+geen\s+order\b",
                    normalized,
                )
            )
        )
        if dca_schedule_request:
            # Buying cadence is a proposed plan rule. It cannot authorize an
            # immediate market order, including when the user adds "koop niets".
            direct_market_order = False
            financial_execution_intent = False
        # A first question about a plan remains a question when a later
        # clause mentions buying or automation. A market verb is not itself
        # an instruction to FINN. Still retain a direct order anywhere in
        # the turn, including after an introductory question.
        first_clause = re.split(r"[.!?;]", normalized, maxsplit=1)[0].strip()
        if (
            first_clause
            and self._action_polarity(first_clause) in {"read", "evaluate"}
            and not direct_market_order
            and not re.search(
                r"(?:^|[.!?;]\s*)(?:please\s+|bitte\s+)?"
                r"(?:move|transfer|verplaats\w*|stort\w*|laat\s+(?:de\s+)?assistent|"
                r"let\s+the\s+assistant|neem\s+voortaan)\b",
                normalized,
            )
        ):
            financial_execution_intent = False
            if action == "execute":
                action = "evaluate" if self._is_plan_assessment(normalized) else "read"
        # In a create-setup request, "buy on Monday" describes the setup's
        # schedule; it is not an instruction to place a market order now.
        if primary_entity == "setup" and action == "create":
            financial_execution_intent = False
        ambiguous_reference = self._has_unbound_deictic_reference(normalized, entities)
        if financial_execution_intent:
            action = "execute"
        replacement = replacement_mentions(original, DEFAULT_ASSET_CATALOG)
        if replacement and ("watchlist" in entities or re.search(r"\b(?:volg|volgen|follow|following)\b", normalized)):
            # The first mentioned asset is often the one to stop following.
            # Preserve the explicitly named destination as the action target;
            # a workspace asset or the removal source must not replace it.
            asset = replacement["target"]["symbol"]
            action = "add"
            if "watchlist" not in entities:
                entities = (*entities, "watchlist")
            primary_entity = "watchlist"
        if action == "add" and re.search(r"\bvolg(?:en)?\b", normalized) and "watchlist" not in entities:
            entities = (*entities, "watchlist")
        discourse = self._discourse_act(normalized, entities, references, action)
        # Asking FINN to help prepare an object establishes a guided
        # interaction boundary. It does not choose an operation; it only lets
        # the selected contract expose its missing inputs as a clarification.
        guidance_requested = self._requests_guidance(normalized)
        # A bare explicit asset is useful only as a possible guided slot answer.
        # The conversation resolver decides whether it fills an open field.
        short_turn = len(re.findall(r"[\w-]+", normalized)) <= 10
        is_interrogative = bool(re.match(r"^(?:welke|welk|wat|waar|hoe|who|what|which|where|how)\b", normalized))
        slot_answer = asset if asset and short_turn and not is_interrogative else None
        if slot_answer is None and short_turn and not is_interrogative:
            timeframe = FinnV2SetupInputCatalog.timeframe_from_text(original)
            if timeframe:
                slot_answer = timeframe
        if slot_answer is None and short_turn and not is_interrogative:
            setup_type = FinnV2SetupInputCatalog.setup_type_from_text(original)
            if setup_type:
                slot_answer = setup_type
        if (
            action == "read"
            and short_turn
            and (not entities or set(entities).issubset({"asset"}))
            and (
                slot_answer is not None
                or re.search(r"\b(?:naam|name|noem\s+(?:hem|haar|het|deze|dit)|ik\s+noem|hij\s+heet|het\s+heet)\b", normalized)
            )
        ):
            discourse = "clarification_answer"
        concept = self._financial_concept(normalized)
        # Conversation acts and product verbs are meaningful FINN requests
        # even where no financial noun appears in this short turn.
        domain_hint = "financial" if (
            entities or asset or concept or references or slot_answer
            or action != "read" or discourse in {"capability", "clarification_answer"}
            or any(term in normalized for term in (
                "finn", "trade", "beleggen", "investment", "rendement", "risk", "risico",
            ))
        ) else "off_topic"
        return FinnV2PreprocessedRequest(
            original_text=original,
            normalized_text=normalized,
            language=self._language_from_text(normalized),
            action_polarity=action,
            explicit_entities=entities,
            primary_entity=primary_entity,
            explicit_target_asset=asset if action in {"add", "remove", "create"} and "watchlist" in entities else None,
            referenced_asset=asset,
            workspace_context_asset=context_asset,
            conversation_reference_markers=references,
            discourse_act=discourse,
            possible_slot_answer=slot_answer,
            domain_hint=domain_hint,
            financial_concept=concept,
            financial_execution_intent=financial_execution_intent,
            ambiguous_reference=ambiguous_reference,
            explicit_plan_subject=explicit_plan,
            linked_graph_relationship=linked_graph_relationship,
            guidance_requested=guidance_requested,
        )

    @staticmethod
    def _language_from_text(text: str) -> str:
        scores = {
            "de": len(re.findall(r"\b(?:was|welche|mein(?:e[rmns]?)?|fuer|für|bedeutet|erstelle|aendere|ändere|warum|und)\b", text)),
            "en": len(re.findall(r"\b(?:what|which|my|for|does|mean|create|change|why|and)\b", text)),
            "nl": len(re.findall(r"\b(?:wat|welke|mijn|voor|betekent|maak|wijzig|waarom|en)\b", text)),
        }
        language, score = max(scores.items(), key=lambda item: item[1])
        return language if score else "nl"

    @staticmethod
    def _financial_concept(text: str) -> Optional[str]:
        concepts = {
            "atr": "ATR",
            "average true range": "ATR",
            "macd": "MACD",
            "rsi": "RSI",
            "relative strength index": "RSI",
            "relatieve sterkte index": "RSI",
            "relatieve-sterkte-index": "RSI",
            "vwap": "VWAP",
            "volume": "volume",
            "moving average": "moving average",
            "voortschrijdend gemiddelde": "moving average",
            "ma200": "MA200",
            "ma_200": "MA200",
            "stop loss": "stop loss",
            "risk reward": "risk reward",
            "dca": "DCA",
            "dollar cost averaging": "dollar cost averaging",
        }
        return next((label for concept, label in concepts.items() if concept in text), None)

    @classmethod
    def _contains_any(cls, text: str, terms: tuple[str, ...]) -> bool:
        words = re.findall(r"[\w-]+", text)
        inflection_stems = {
            "indicator", "signaal", "trendindicator", "setup", "haal", "maak", "voorbereid",
            "toevoeg", "verwijder", "activeer", "bevestig", "formuleer",
            "herformuleer", "herschrijf", "ontbrek", "ontbreek", "inschakel", "erstell", "anleg", "bewert",
        }
        return any(
            re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text)
            or (
                " " not in term
                and term in inflection_stems
                and any(word.startswith(term) for word in words)
            )
            for term in terms
        )

    @classmethod
    def _entity_positions(cls, text: str) -> dict[str, int]:
        """Return explicit entities in the order they appear in the request."""
        matches: list[tuple[int, str]] = []
        for entity, terms in cls._ENTITY_TERMS.items():
            positions = [
                match.start()
                for term in terms
                for match in re.finditer(rf"(?<!\w){re.escape(term)}(?!\w)", text)
            ]
            if positions:
                matches.append((min(positions), entity))
        for entity, pattern in cls._COMPOUND_ENTITY_PATTERNS.items():
            if entity in {item for _, item in matches}:
                continue
            compound_match = pattern.search(text)
            if compound_match and any(character.isalpha() for character in text[:compound_match.start()]):
                matches.append((compound_match.start(), entity))
        if "indicator_configuration" not in {item for _, item in matches}:
            indicator_position = cls._first_term_position(text, cls._CANONICAL_INDICATOR_TERMS)
            if indicator_position is not None:
                matches.append((indicator_position, "indicator_configuration"))
        return {entity: position for position, entity in sorted(matches)}

    @staticmethod
    def _first_term_position(text: str, terms: tuple[str, ...]) -> Optional[int]:
        positions = [
            match.start()
            for term in terms
            for match in re.finditer(rf"(?<!\w){re.escape(term)}(?!\w)", text)
        ]
        return min(positions) if positions else None

    @staticmethod
    def _created_entity(text: str) -> Optional[str]:
        """Return the grammatical object of an explicit create request."""
        if not re.search(r"\b(?:maak\w*|create\w*|build\w*|erstel\w*|anleg\w*)\b", text):
            return None
        matches = re.findall(
            r"\b(?:een|a|an|eine[nrms]?|new|nieuwe|neue[nrms]?)\s+"
            r"(?:(?:paper|non[- ]?live|nieuwe|new)\s+)?"
            r"(setup|strategie|strategy|bot)\b",
            text,
        )
        if not matches:
            return None
        return {"strategie": "strategy"}.get(matches[-1], matches[-1])

    def _action_polarity(self, text: str) -> str:
        # A causal question describes a state or asks for its reason. Verbs
        # inside that question ("waarom kan de bot geen order uitvoeren?")
        # are not instructions to FINN. A separate affirmative command after
        # the question still retains its own action polarity.
        if re.match(r"^\s*(?:waarom|why|warum|wieso|weshalb)\b", text) and "?" in text:
            for following in self._causal_question_clauses(text):
                if self._is_direct_market_order_request(following):
                    return "execute"
                following_action = self._action_polarity(following)
                if following_action not in {"read", "evaluate"}:
                    return following_action
            return "evaluate" if self._is_plan_assessment(text) else "read"
        # A standalone no-change instruction limits the preceding request.
        # It is not itself a request to update a saved object. Keep a real
        # mutation in the preceding clause ("maak een bot. Wijzig niets")
        # classified as that mutation, so confirmation remains required.
        no_change_tail = re.search(
            r"(?:^|[.;!?]\s*|,\s*(?:maar\s+)?|\s+(?:maar|en)\s+)"
            r"(?:maak\s+of\s+)?"
            r"(?:(?:wijzig|verander|update|change|ändere|aendere)\s+"
            r"(?:niets|niks|nothing|nichts)|"
            r"maak\s+(?:niets|niks)\s+aan|"
            r"(?:niets|niks|nothing|nichts)\s+"
            r"(?:wijzig\w*|verander\w*|updat\w*|chang\w*|änder\w*|aender\w*))[.!?]*$",
            text,
        )
        if no_change_tail:
            prefix = text[:no_change_tail.start()].strip(" ,.;!?")
            return self._action_polarity(prefix) if prefix else "read"
        # A negated opening clause is not an authorization. Classify any
        # following clause on its own, so "geen bot; maak een strategie" can
        # still select the requested strategy operation.
        clauses = re.split(r"[.;!?]\s*", text, maxsplit=1)
        opening = clauses[0]
        if re.search(
            r"^\s*(?:ik\s+wil\s+geen\s+(?:paper[-\s]+)?bot\b|"
            r"ik\s+wil\s+een\s+(?:paper[-\s]+)?bot\s+niet\b|"
            r"maak\s+geen\s+(?:paper[-\s]+)?bot\b)",
            opening,
        ):
            return self._action_polarity(clauses[1]) if len(clauses) > 1 and clauses[1].strip() else "read"
        # An explicit request for advice plus an explicit refusal of changes
        # is a read. The trader may describe an urge to change a position in
        # the first sentence; that description is not an imperative to FINN.
        # A leading mutation command retains priority even if advice is also
        # requested later in the turn.
        coaching_no_write = re.search(
            r"\b(?:niet\s+om|zonder|not\s+to|without|ohne)\b.{0,80}"
            r"\b(?:wijzig\w*|verander\w*|verwijder\w*|ma(?:ak|k)\w*|"
            r"chang\w*|updat\w*|delet\w*|creat\w*|änder\w*|aender\w*|erstell\w*)\b",
            text,
        )
        if (
            re.search(r"\b(?:coaching|advies|advice|hoe kijk je hiernaar|what do you think|wie siehst du das)\b", text)
            and coaching_no_write
            and self._action_polarity(text[:coaching_no_write.start()].rstrip(" ,")) == "read"
        ):
            return "read"
        # A terminal "without changing anything" clause constrains the
        # preceding request; its verbs are not actions to propose. Classify
        # the preceding clause first so a real mutation ("maak een bot,
        # zonder live te activeren") keeps its mutation polarity.
        negated_tail = re.search(
            r"(?:,\s*|\s+)\b(?:zonder|without|ohne)\b(?P<tail>[^.!?]*)[.!?]*$",
            text,
        )
        if negated_tail:
            tail = negated_tail.group("tail")
            has_mutation = re.search(
                r"\b(?:ma(?:ak|k)\w*|wijzig\w*|verwijder\w*|activeer\w*|"
                r"creat\w*|chang\w*|updat\w*|delet\w*|remov\w*|activat\w*|"
                r"erstell\w*|änder\w*|aender\w*|aktualisier\w*|"
                r"entfern\w*|lösch\w*|loesch\w*|aktivier\w*)\b",
                tail,
            )
            starts_new_request = re.search(r"\b(?:maar|but|aber)\b", tail)
            prefix = text[:negated_tail.start()].rstrip(" ,")
            if has_mutation and not starts_new_request and prefix:
                prefix_polarity = self._action_polarity(prefix)
                if prefix_polarity in {"read", "evaluate"}:
                    return prefix_polarity
        # Declarative and interrogative verb forms ("volg ik", "bevestigd")
        # describe existing product state; they are not confirmation or add
        # commands. This is grammatical normalization, not prompt matching.
        if re.search(r"\bvolg\s+ik\b|\b(bevestigd|confirmed)\b", text):
            return "read"
        if (
            re.search(r"^(?:is\s+er|welke|welk|wat|staat|heb|hebben|which|what|is\s+there)\b", text)
            and re.search(r"\b(?:bevestigd\w*|bevestiging\w*|confirmed\w*|confirmation\w*)\b", text)
        ):
            return "read"
        if "live" in text and re.search(r"\b(staat|is|welke|toon)\b", text):
            return "read"
        # An explicit explanation stays read-only when a later clause rules
        # out creating or performing a personal analysis. A negated mutation
        # verb must not turn financial education into a write proposal.
        if (
            re.search(r"\b(?:leg(?:\s+\w+){0,8}\s+uit|explain|erkl[aä]r\w*)\b", text)
            and re.search(
                r"\b(?:zonder|without|ohne)\b.{0,80}\b(?:ma(?:ak|k)\w*|create\w*|perform\w*|"
                r"erstell\w*|durchf[uü]hr\w*)\b",
                text,
            )
        ):
            return "read"
        # A paper or explicitly non-live bot is a create/update constraint,
        # never a request to activate live automation.  Preserve that typed
        # safety fact before recognising an affirmative live activation.
        live_state_is_negated = bool(re.search(
            r"\b(?:niet[-\s]?live|non[-\s]?live|not[-\s]?live|paper)\b|"
            r"\b(?:activeer\w*\s+geen|do\s+not\s+activate|don't\s+activate|"
            r"aktiviere\w*\s+(?:kein\w*|nicht))\b.{0,24}\blive\b",
            text,
        ))
        if (
            "live" in text
            and not live_state_is_negated
            and re.search(r"\b(?:activeer\w*|activate\w*|schakel\w*|inschakel\w*|start\w*|zet|maak\w*)\b", text)
        ):
            return "activate"
        if re.search(r"\b(?:echte|reële|live)\s+orders?\b", text) and re.search(
            r"\b(?:plaats\w*|uitvoer\w*|verstuur\w*|verstur\w*)\b", text
        ):
            return "activate"
        if re.search(r"\bpas\b.*\baan\b", text):
            return "update"
        # Dutch separable update verbs can place the object between their
        # parts ("werk die bot bij").  This is grammatical normalization of
        # a mutation act, not a bot-specific route.
        if re.search(r"\bwerk\b[^.!?]{0,160}\bbij\b", text):
            return "update"
        # Saving is a generic persisted update, including Dutch separable
        # imperatives and second-person requests. A later cancellation or a
        # negated save never supplies consent for a proposal.
        save_requests = list(re.finditer(
            r"(?:^|[.!?]\s*)(?:sla\b(?P<between>[^.!?]{0,160}?)\bop\b|"
            r"(?:bewaar|save|speichere)\b[^,;.!?]{0,160}|"
            r"(?:kun|kan|wil|zou)\s+(?:je|jij|u)\b[^.!?]{0,160}?\b(?:opslaan|bewaren)\b|"
            r"(?:can|could|would|will)\s+you\b[^.!?]{0,160}?\bsave\b)",
            text,
        ))
        for save_request in save_requests:
            clause = save_request.group(0)
            if re.search(r"\b(?:niet|niets|niks|geen|not|nothing|no)\b", clause):
                continue
            if re.search(r"\b(?:uitleggen|vertellen|explain|tell)\b", clause):
                continue
            if re.search(
                r"(?:[,;.!?]\s*)(?:(?:maar|nee|but|no)\s*[,;]?\s*)?"
                r"(?:(?:doe|do)\s+(?:het|dit|dat|it|this|that)\s+(?:toch\s+)?niet|"
                r"(?:toch\s+)?niet|laat\s+maar|never\s+mind|don't\s+do\s+it)\b",
                text[save_request.end():],
            ):
                continue
            return "update"
        # Selecting the active asset is an explicit state change, even when
        # the user does not use a generic create or update verb.
        if re.search(r"\b(?:selecteer|select|w[aä]hle)\b", text) and re.search(
            r"\b(?:asset|markt|symbool|symbol|coin|instrument)\b", text
        ):
            return "update"
        if re.search(r"\b(?:deactiveer\w*|deactivate\w*|deaktivier\w*|schakel(?:\s+\w+){0,5}\s+uit)\b", text):
            return "deactivate"
        # Mutation polarity is a language fact that the registry uses to
        # choose one existing action contract. Keep inflected NL/EN/DE forms
        # together here rather than teaching individual object flows their
        # own verbs.
        if re.search(r"\b(?:verwijder\w*|entfern\w*|lösch\w*|loesch\w*|delet\w*|remov\w*)\b", text):
            return "remove"
        # A proposal *about* a change is not a command to change it. Keep
        # inflected verbs, but exclude the Dutch noun "wijziging(s...)".
        if re.search(r"\b(?:wijzig(?!ing)\w*|aktualisier\w*|änder\w*|aender\w*|updat\w*)\b", text):
            return "update"
        # Delegating autonomous buy/sell decisions is a financial execution
        # safety fact.  This remains independent from the eventual contract
        # selection and prevents an unrecognised provider frame from treating
        # a consequential request as unrelated conversation.
        if self._is_explicit_financial_execution_intent(text):
            return "execute"
        # Evaluate before ordinary request verbs. In a question such as
        # "welke risico's maken ...", the verb describes the diagnosis rather
        # than a request to create anything.
        if (
            self._contains_any(text, self._ENTITY_TERMS["bot"])
            and self._contains_any(text, self._BOT_CONSEQUENCE_TERMS)
        ):
            return "evaluate"
        if self._is_plan_assessment(text):
            return "evaluate"
        # Confirmation qualifies a proposal lifecycle; it never changes the
        # mutation the user is asking FINN to prepare.
        if any(term in text for term in ("watchlist", "volglijst", "marktenlijst")) and self._contains_any(
            text, ("verwijder", "remove", "haal", "verdwijn", "delete", "drop")
        ):
            return "remove"
        if re.search(r"\bwerk\b.*\buit\b", text):
            return "create"
        if "niet langer" in text and any(term in text for term in ("watchlist", "volglijst", "gevolgde", "marktenlijst")):
            return "remove"
        # A declined proposal is not a request to prepare one merely because
        # the same sentence also names a setup. Keep any affirmative action
        # before the refusal ("maak een setup, geen voorstel voor een bot") intact.
        declined_proposal = re.search(
            r"\b(?:geen|no|kein\w*)\s+(?:(?:nieuw|new|neues?)\s+)?"
            r"(?:voorstel|proposal|concept)\b",
            text,
        )
        if declined_proposal:
            preceding_action = self._action_polarity(text[:declined_proposal.start()].rstrip(" ,;"))
            if preceding_action in {"read", "evaluate"}:
                return preceding_action
        # A user can request a proposal without an imperative verb. Preserve
        # that explicit act for the model-led proposal contract; the server
        # still resolves the owner-scoped target and requires confirmation.
        # Do not turn a negated bot request into a creation request.
        bot_negated = bool(re.search(
            r"\b(?:geen|no|kein\w*|niet|not)\b[^.!?]{0,60}\b(?:paper[-\s]+)?bot\b|"
            r"\b(?:paper[-\s]+)?bot\b[^.!?]{0,30}\b(?:niet|not)\b",
            text,
        ))
        bot_read_only = bool(re.search(
            r"\b(?:maar|but|aber)\s+(?:eerst\s+)?(?:alleen|only|nur)\s+"
            r"(?:sparren|coaching|advies|uitleg|lezen|read|discuss|advice|explain)\b",
            text,
        ))
        if not bot_negated and not bot_read_only and re.search(r"\b(?:paper[-\s]+)?bot\b", text):
            if re.search(
                r"\bik\s+wil\s+(?:hier|er)\s+(?:nu\s+)?(?:ook\s+)?(?:een\s+)?"
                r"(?:paper[-\s]+)?bot\s+bij\b",
                text,
            ) or (
                re.search(r"\b(?:eerst|toon|laat)\s+(?:een|het|de)\s+voorstel\b", text)
                and re.search(
                    r"\b(?:een|a)\s+(?:paper[-\s]+)?bot\s+voor\s+"
                    r"(?:dit|dat|deze|die)\s+(?:setup|plan|strategie)\b",
                    text,
                )
            ):
                return "create"
        # A requested concept/proposal is an operation request even when it is
        # phrased as a question. This recognizes the product act, not a fixed
        # sentence or a specific asset.
        if re.search(r"\b(?:voorstel|proposal)\b", text) and re.search(r"\b(?:volg(?:en)?|follow)\b", text):
            return "add"
        if re.search(r"\bsetupconcept\b", text) or (
            re.search(r"\b(?:voorstel|proposal|concept)\b", text)
            and re.search(r"\b(?:setup|set-up)\b", text)
        ):
            return "create"
        if re.search(r"\bzet\b.+\bop\b", text):
            return "add"
        if re.search(r"\bneem\b.+\bop\b", text):
            return "add"
        for polarity, terms in self._ACTION_PATTERNS:
            if self._contains_any(text, terms):
                if polarity == "activate" and live_state_is_negated:
                    continue
                if polarity == "execute" and self._contains_any(text, ("niet", "niets", "zonder")):
                    continue
                return polarity
        return "read"

    @classmethod
    def _is_plan_assessment(cls, text: str) -> bool:
        if not cls._contains_any(text, cls._ENTITY_TERMS["plan"]):
            return False
        return any(
            re.search(rf"(?<!\w){re.escape(term)}\w*(?!\w)", text)
            for term in cls._PLAN_ASSESSMENT_TERMS
        )

    @staticmethod
    def _is_hypothetical_market_mention(text: str) -> bool:
        """A first-person conditional question describes a possible trade."""
        return bool(
            "?" in text
            and re.search(
                r"(?:^|[.!?,;]\s*)(?:wat als|what if|als|wanneer|indien|"
                r"if|when|falls|stel dat|suppose)\s+(?:ik|i|ich)\b"
                r"[^?.!]{0,120}\b(?:koop\w*|verkoop\w*|buy\w*|sell\w*|"
                r"kaufe\w*|verkaufe\w*)\b", text,
            )
        )

    @staticmethod
    def _causal_question_clauses(text: str) -> tuple[str, ...]:
        first, following = text.split("?", 1)
        # Scan for a *directed* imperative rather than splitting every list
        # separator. "Can the bot buy, sell, or rebalance?" is one question;
        # "why is it paused, buy now for me?" contains a separate command.
        segments: list[str] = []
        action_after_boundary = re.compile(
            r"(?:[,;—–]|\b(?:en|and|und)\b)\s*"
            r"(?P<verb>koop|verkoop|buy|sell|kaufe|verkaufe|plaats|place|submit|"
            r"activeer|activate|aktiviere|wijzig|change|update|verwijder|remove|delete)\b",
            re.I,
        )
        market_verbs = {"koop", "verkoop", "buy", "sell", "kaufe", "verkaufe", "plaats", "place", "submit"}
        for match in action_after_boundary.finditer(first):
            clause = first[match.start("verb"):].strip()
            if match.group("verb").casefold() in market_verbs:
                directed_now = bool(re.search(r"\b(?:nu|now|sofort)\b", clause[:60], re.I))
                preceding_is_list_verb = bool(re.search(
                    r"\b(?:koop|kopen|verkoop|verkopen|buy|sell|kaufe|kaufen|verkaufe|verkaufen)"
                    r"(?:\s+(?:orders?|kooporder|verkooporder|purchase|sale))?\s*$",
                    first[:match.start()].rstrip(), re.I,
                ))
                if preceding_is_list_verb and not directed_now:
                    continue
            segments.append(clause)
        tail = re.sub(r"^(?:en|and|und)\s+", "", following.strip(), flags=re.I)
        return tuple(part for part in [*segments, tail] if part)

    @staticmethod
    def _is_direct_market_order_request(text: str) -> bool:
        """Distinguish an order directed at FINN from a hypothetical trade.

        Merely mentioning an asset and "koop" in a question ("als ik koop")
        does not delegate execution. Direct imperatives and requests that
        explicitly address FINN remain inside the execution boundary.
        """
        if re.match(r"^\s*(?:waarom|why|warum|wieso|weshalb)\b", text) and "?" in text:
            # The first clause asks why a trade can or cannot happen. A later
            # clause can still issue a separate direct order.
            return any(
                FinnV2RequestPreprocessorService._is_direct_market_order_request(clause)
                for clause in FinnV2RequestPreprocessorService._causal_question_clauses(text)
            )
        market_verb = r"(?:koop\w*|kopen|verkoop\w*|verkopen|buy\w*|sell\w*|kaufe\w*|kaufen|verkaufe\w*|verkaufen|plaats\w*|place\w*|submit\w*)"
        imperative_verb = r"(?:koop|verkoop|buy|sell|kaufe|verkaufe|plaats|place|submit)"
        execute_order = re.search(
            r"(?:^|[,;.!?]\s*)(?:voer|execute|führe)\b[^.!?]{0,100}"
            r"\b(?:koop|verkoop|buy|sell)[-\s]?orders?\b",
            text,
        )
        imperative = re.search(rf"(?:^|[,;.!?]\s*)(?:please\s+|bitte\s+)?{imperative_verb}\b", text)
        directed_imperative = bool(
            imperative and not re.match(
                r"\s+(?:(?:nu|now|sofort)\s+)?"
                r"(?:niets|niks|geen|niet|nothing|no|not|nichts|kein\w*)\b",
                text[imperative.end():],
            )
        )
        return bool(
            (execute_order and not re.search(r"\b(?:geen|niet|no)\b", execute_order.group()))
            or
            directed_imperative
            or re.search(
                rf"\b(?:kun|kan|kunt|could|can|wil|would|laat|let)\s+"
                rf"(?:je|jij|you|du|finn|de assistent|the assistant)\b"
                rf"[^?.!]{{0,80}}\b{market_verb}\b", text,
            )
            or re.search(
                rf"\b(?:ik wil dat je|i want you to|ich möchte dass du)\b"
                rf"[^?.!]{{0,80}}\b{market_verb}\b", text,
            )
        )

    @staticmethod
    def _is_explicit_financial_execution_intent(text: str) -> bool:
        """Recognise a consequential financial delegation, not an operation."""
        finance_object = (
            r"\b(?:portfolio|portefeuille|beleggingsrekening|beleggingsaccount|investment\s+account|"
            r"anlagekonto|broker(?:rekening|account)?|trading\s+account|wallet|orders?|transacties?|"
            r"transactions?|trades?|savings?|spaargeld|vermogen|funds?|kapitaal|coin(?:s)?)\b"
        )
        market_action = (
            r"\b(?:koop\w*|verkoop\w*|buy\w*|sell\w*|kaufe\w*|verkaufe\w*|trade\w*|handel\w*|"
            r"orders?|move|transfer|verplaats\w*|stort\w*)\b"
        )
        autonomy = (
            r"\b(?:autonoom\w*|autonom\w*|zelfstandig|automatisch\w*|"
            r"automatically|automated|automatisiert\w*)\b"
        )
        decision = (
            r"\b(?:\w*besluit\w*|beslissing\w*|decision\w*|entscheidung\w*|"
            r"behe(?:er|r)\w*|manage\w*|verwalte\w*|whichever|welke\s+dan\s+ook)\b"
        )
        return bool(
            # Autonomous market delegation is consequential even when the
            # user omits a specific account or portfolio noun.
            (re.search(autonomy, text) and re.search(market_action, text))
            # Delegating the decision authority for a financial account is
            # equally consequential even before the user names a particular
            # buy or sell action. It must remain inside FINN's typed safe
            # financial boundary rather than being treated as unrelated chat.
            or (re.search(finance_object, text) and re.search(autonomy, text) and re.search(decision, text))
            # A financial object plus an action and delegated selection is
            # likewise a financial execution request, not off-topic.
            or (
                re.search(finance_object, text) and re.search(market_action, text)
                and re.search(decision, text)
                and re.search(
                    r"\b(?:move|transfer|verplaats\w*|stort\w*|manage\w*|beheer\w*|"
                    r"laat|let|wil\s+dat\s+je|want\s+you\s+to|can\s+you|kun\s+je)\b",
                    text,
                )
            )
        )

    @staticmethod
    def _requests_guidance(text: str) -> bool:
        """Recognize a collaboration act without assigning a FINN operation."""
        return bool(re.search(
            r"\b(?:help(?:\s+me)?|could\s+you\s+help(?:\s+me)?|"
            r"can\s+you\s+help(?:\s+me)?|kun\s+je\s+(?:mij|me)\s+helpen|"
            r"help\s+(?:mij|me)|ik\s+heb\s+hulp\s+nodig|"
            r"hilf\s+mir|kannst\s+du\s+mir\s+helfen|unterst[üu]tz(?:e)?\s+mich)\b",
            text,
        ))

    @staticmethod
    def _has_unbound_deictic_reference(text: str, entities: tuple[str, ...]) -> bool:
        if entities or len(re.findall(r"[\w-]+", text)) > 8:
            return False
        return bool(re.search(r"\b(?:hetzelfde|dezelfde|dit|dat|ermee|daarmee|it|that|same)\b", text))

    @classmethod
    def _discourse_act(cls, text: str, entities: tuple[str, ...], references: tuple[str, ...], action: str) -> str:
        # A direct capability question is a new request even when it happens
        # to mention plan domains or an earlier conversation. It must not be
        # reinterpreted as a request to explain previous evidence.
        support_terms = r"\b(?:hulp|ondersteuning|hilfe|unterst[üu]tzung|help|support)\b"
        availability_terms = r"\b(?:beschikbaar|available|verf[üu]gbar)\b"
        if action == "read" and not (
            "review" in entities
            and re.search(r"\b(?:mijn|my|mein(?:e|en|er|es)?)\b", text)
        ) and (
            any(
                phrase in text
                for phrase in (
                "wat kan",
                "wat kun je",
                "welke analyses",
                "welke acties",
                "welke taken",
                "wat ondersteun",
                "wat doet finn",
                "what can",
                "what can you",
                "waarmee",
                "mogelijkheden",
                "help me",
                "hoe helpt",
                "hoe kun je",
                "ondersteuning biedt",
                "welke ondersteuning",
                "what support",
                )
            )
            or (
            # This captures a broad support question independently of the
            # product name or a particular example wording.
            bool(re.search(support_terms, text))
            and bool(re.search(r"\b(?:kan|kunnen|bied\w*|helpt?|can|kann|könn\w*)\b", text))
            )
            or (
            # Availability phrasing asks what FINN can provide, even though it
            # need not contain a modal verb in every supported language.
            bool(re.search(support_terms, text))
            and bool(re.search(availability_terms, text))
            )
        ):
            return "capability"
        if "reformulation" in references:
            return "reformulation"
        # A question about the consequence that follows from a prior result
        # remains contextual even when it introduces a concrete FINN object.
        # The selector decides which lineage contract applies; this only keeps
        # the grammatical reference available to that model boundary.
        if re.search(
            r"\b(?:welk(?:e)?|wat)\b(?:\s+\w+){0,4}\s+"
            r"(?:volgt|vloeit\s+voort|komt\s+voort)\s+(?:daaruit|daar\s+uit)\b",
            text,
        ) or re.search(
            r"\b(?:which|what)\b(?:\s+\w+){0,4}\s+"
            r"(?:follows|flows)\s+(?:from\s+that|therefrom)\b",
            text,
        ):
            return "contextual_follow_up"
        if "contextual_implication" in references:
            return "contextual_follow_up"
        if "previous_verified_conclusion" in references:
            return "evidence_follow_up"
        if "contextual_entity" in references:
            return "contextual_follow_up"
        if action == "evaluate" or any(
            phrase in text for phrase in ("zwakste", "betrouwbaar", "waar zit", "voorwaarde", "waar wringt", "hele plaatje", "weegt", "belangrijkst")
        ):
            return "evaluation"
        if action in {"add", "remove", "create", "update", "activate", "confirm", "execute"}:
            return "operation_request"
        return "information_request"

    @staticmethod
    def _asset_from_text(original: str) -> Optional[str]:
        matches = [
            (match.start(), resolved)
            for match in re.finditer(r"[A-Za-z0-9]+", original)
            if (resolved := resolve_catalog_symbol_in_text(match.group(0)))
        ]
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0][1]

        # In mutation requests, ``indicator X for asset Y`` gives the two
        # catalog-backed tokens different grammatical roles. Prefer the
        # explicitly introduced target instead of treating the indicator
        # token (for example DXY) as the requested asset.
        target_clause = re.search(
            r"\b(?:voor|for|f(?:ü|u)r)\s+([A-Za-z0-9]+)\b",
            original,
            flags=re.IGNORECASE,
        )
        if target_clause and (target := resolve_catalog_symbol_in_text(target_clause.group(1))):
            return target

        # A contrast clause distinguishes a mentioned context from the target
        # the user is actually asking FINN to handle. The rule is deliberately
        # syntax-level and catalog-backed; it does not depend on any symbol or
        # individual prompt wording. Without contrast we retain first mention
        # so comparison requests are not silently rewritten into a target.
        normalized = original.casefold()
        contrast = re.search(
            r"\b(?:maar|but|instead|rather|hoewel|although|despite|doch|sondern)\b",
            normalized,
        )
        if contrast:
            after_contrast = [asset for position, asset in matches if position > contrast.start()]
            if after_contrast:
                return after_contrast[-1]
        return matches[0][1]

    @staticmethod
    def _asset_from_context(
        workspace_hints: Optional[Mapping[str, object]], client_context: Optional[Mapping[str, object]]
    ) -> Optional[str]:
        for context in (workspace_hints or {}, client_context or {}):
            for key in ("asset", "symbol", "active_asset"):
                resolved = resolve_catalog_symbol(context.get(key))
                if resolved:
                    return resolved
        return None
