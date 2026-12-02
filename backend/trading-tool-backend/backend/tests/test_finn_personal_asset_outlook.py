import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from backend.services.finn_v2_responses_front_door import (
    FinnResponsesFrontDoor, _personal_asset_market_scope,
    _personal_asset_outlook_request,
)
from backend.services.finn_v2_responses_loop import FinnResponsesResult
from backend.services.finn_v2_responses_read_executor import FinnResponsesReadExecutor
from backend.services.finn_v2_responses_tool_catalog import FinnResponsesToolCatalog


def _owner_rows(*pairs):
    return [
        {"scope": "read_profile", "status": "completed", "data": {
            "has_profile": True, "trader_profile": {"asset_focus": ["bitcoin"]},
        }},
        {"scope": "read_portfolio", "status": "completed", "asset": None,
         "data": {"global": {"cash_balance": 1000, "invested_value": 0}}},
        {"scope": "read_saved_setup_inventory", "status": "completed", "data": {
            "complete": True, "setups": [
                {"setup_id": number, "symbol": "BTC", "market_id": number,
                 "quote_currency": quote, "pair": f"BTC/{quote}"}
                for number, quote in enumerate(pairs, 1)
            ],
        }},
        {"scope": "read_watchlist", "status": "completed", "data": {
            "symbols": [{"symbol": "BTC", "market_id": number,
                         "quote_currency": quote, "pair": f"BTC/{quote}"}
                        for number, quote in enumerate(pairs, 1)],
        }},
    ]


def test_open_asset_opinion_routes_only_open_read_only_questions():
    assert _personal_asset_outlook_request("Wat vind je van BTC op dit moment?", read_only=True)
    assert _personal_asset_outlook_request("What do you think about BTC today?", read_only=True)
    assert not _personal_asset_outlook_request("Wat is RSI?", read_only=True)
    assert not _personal_asset_outlook_request("Wat vind je van mijn BTC/USDT-setup?", read_only=True)
    assert not _personal_asset_outlook_request("Wat vind je van de BTC-koers?", read_only=True)
    assert not _personal_asset_outlook_request("Wat vind je van BTC kopen?", read_only=False)
    assert not _personal_asset_outlook_request(
        "Wat vind je van BTC/EUR versus BTC/USDT?", read_only=True,
    )
    assert _personal_asset_outlook_request("Wat vind je van BTC/USD?", read_only=True)
    assert _personal_asset_outlook_request(
        "Wat vind je van BTC, maar niet BTC/USDT?", read_only=True,
    )
    assert _personal_asset_outlook_request(
        "Wat vind je van BTC? BTC/USDT wil ik niet.", read_only=True,
    )


def test_market_scope_requires_exact_pair_or_complete_unique_owner_pair():
    assert _personal_asset_market_scope(_owner_rows("USDT"), asset="BTC", explicit_pair=None) == (
        ("BTC", "USDT"), ("BTC/USDT",),
    )
    assert _personal_asset_market_scope(_owner_rows("EUR", "USDT"), asset="BTC", explicit_pair=None) == (
        None, ("BTC/EUR", "BTC/USDT"),
    )
    assert _personal_asset_market_scope(
        _owner_rows("EUR", "USDT"), asset="BTC", explicit_pair=("BTC", "EUR"),
    ) == (("BTC", "EUR"), ("BTC/EUR",))
    rows = _owner_rows("USDT")
    rows[2]["data"]["complete"] = False
    assert _personal_asset_market_scope(rows, asset="BTC", explicit_pair=None)[0] is None
    rows = _owner_rows("USDT")
    rows[3]["status"] = "unavailable"
    assert _personal_asset_market_scope(rows, asset="BTC", explicit_pair=None)[0] is None
    # Explicit but unsupported and multiple user pairs never become the one
    # pair saved in the account.
    assert _personal_asset_market_scope(
        _owner_rows("USDT"), asset="BTC", explicit_pair=None,
        pair_mentions=("BTC/USD",),
    ) == (None, ("BTC/USDT",))
    assert _personal_asset_market_scope(
        _owner_rows("USDT"), asset="BTC", explicit_pair=None,
        pair_mentions=("BTC/EUR", "BTC/USDT"),
    ) == (None, ("BTC/USDT",))
    assert _personal_asset_market_scope(
        _owner_rows("USDT"), asset="BTC", explicit_pair=None,
        excluded_pairs=("BTC/USDT",),
    ) == (None, ())
    assert _personal_asset_market_scope(
        _owner_rows("EUR", "USDT"), asset="BTC", explicit_pair=None,
        excluded_pairs=("BTC/USDT",),
    ) == (("BTC", "EUR"), ("BTC/EUR",))
    assert _personal_asset_market_scope(
        _owner_rows("USDT"), asset="BTC", explicit_pair=("BTC", "EUR"),
        pair_mentions=("BTC/EUR",), excluded_pairs=("BTC/USDT",),
    ) == (("BTC", "EUR"), ("BTC/EUR",))


def test_personal_asset_tool_is_read_only_and_validates_quote():
    catalog = FinnResponsesToolCatalog()
    assert catalog.read_tools["get_personal_asset_outlook"] == (
        "read_profile", "read_portfolio", "read_saved_setup_inventory", "read_watchlist",
    )
    call = catalog.validate("get_personal_asset_outlook", {
        "asset": "BTC", "timeframe": None, "quote_currency": "USDT",
    })
    assert call.operation_id is None
    assert call.inputs["quote_currency"] == "USDT"


def test_personal_asset_portfolio_read_stays_account_wide():
    selectors = {}

    class Reads:
        async def execute_tool(self, **kwargs):
            selectors[kwargs["tool_name"]] = kwargs["selector"]
            return SimpleNamespace(
                success=True, availability="available", freshness_status="unknown",
                source="owner_database", asset="BTC", result={}, error_codes=[], as_of=None,
            )

    executor = FinnResponsesReadExecutor(session=object(), user_id=7, run_id="personal-btc")
    executor.reads = Reads()
    asyncio.run(executor(FinnResponsesToolCatalog().validate(
        "get_personal_asset_outlook", {"asset": "BTC", "quote_currency": "USDT"},
    )))
    assert selectors["read_profile"]["asset"] == "BTC"
    assert "asset" not in selectors["read_portfolio"]
    assert selectors["read_saved_setup_inventory"]["asset"] == "BTC"


def test_frontdoor_requires_personal_read_for_open_btc_opinion(monkeypatch):
    front = FinnResponsesFrontDoor(
        client=object(), session=object(), user_id=7, run_id="personal-btc",
        model_led_coach=True,
    )
    loop_run = AsyncMock(return_value=FinnResponsesResult(
        text="Ik lees je BTC-context.", response_id="personal-read", tool_trace=(),
        answer_kind="free_text", model_led_coach=True,
    ))
    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    asyncio.run(front.run(
        message="Wat vind je van BTC op dit moment?", instructions="",
        conversation_context={}, verified_asset=None,
    ))
    assert loop_run.await_args.kwargs["required_read_tool_name"] == "get_personal_asset_outlook"


def test_frontdoor_binds_owner_pair_and_adds_market_only_when_unique(monkeypatch):
    observed = []

    async def loop_run(loop, **_kwargs):
        call = loop.catalog.validate("get_personal_asset_outlook", {
            "asset": "ETH", "timeframe": None, "quote_currency": None,
        })
        result = await loop.executor(call)
        observed.append(result)
        return FinnResponsesResult(
            text="Ik bespreek je opgeslagen BTC-context.", response_id="personal-read",
            tool_trace=({"name": call.name, "status": result["status"], "result": result},),
            answer_kind="free_text", model_led_coach=True,
        )

    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    for saved_pairs, message, expected_pair, expected_reads, market_scope, available in (
        (("USDT",), "Wat vind je van BTC op dit moment?", "BTC/USDT", 2, "exact", ["BTC/USDT"]),
        (("EUR", "USDT"), "Wat vind je van BTC op dit moment?", None, 1, "unresolved", ["BTC/EUR", "BTC/USDT"]),
        (("USDT",), "Wat vind je van BTC/USD?", None, 1, "unsupported_requested_pair", ["BTC/USDT"]),
        (("USDT",), "Wat vind je van BTC/EUR versus BTC/USDT?", None, 1, "multiple_requested_pairs", ["BTC/USDT"]),
        (("USDT",), "Wat vind je van BTC, maar niet BTC/USDT?", None, 1, "excluded_requested_pair", []),
        (("USDT",), "Wat vind je van BTC? BTC/USDT wil ik niet.", None, 1, "excluded_requested_pair", []),
        (("USDT",), "Wat vind je van BTC? Ik wil niet in BTC/USDT.", None, 1, "excluded_requested_pair", []),
        (("USDT",), "Wat vind je van BTC/USDT? Dat paar wil ik niet.", None, 1, "excluded_requested_pair", []),
        (("USDT",), "Wat vind je van BTC zonder BTC/USDT?", None, 1, "excluded_requested_pair", []),
        (("USDT",), "Wat vind je van BTC? Niet BTC/USDT maar BTC/EUR.", "BTC/EUR", 2, "exact", ["BTC/EUR"]),
        (("USDT",), "Wat vind je van BTC/USDT? Ik ben niet zeker.", "BTC/USDT", 2, "exact", ["BTC/USDT"]),
    ):
        front = FinnResponsesFrontDoor(
            client=object(), session=object(), user_id=7, run_id="personal-btc",
            model_led_coach=True,
        )
        async def fake_read(call):
            calls.append(call)
            if call.name == "get_personal_asset_outlook":
                return {"status": "completed", "results": _owner_rows(*saved_pairs)}
            return {"status": "completed", "results": [
                {"scope": tool, "status": "completed", "asset": "BTC"}
                for tool in call.read_tools
            ]}
        calls = []
        front.reads = AsyncMock(side_effect=fake_read)
        asyncio.run(front.run(
            message=message, instructions="",
            conversation_context={}, verified_asset=None,
            workspace_hints={"page": "/asset", "symbol": "BTC", "quote_currency": "EUR"},
        ))
        assert len(calls) == expected_reads
        assert calls[0].inputs == {
            "asset": "BTC",
            **({"quote_currency": "EUR"} if message.endswith("maar BTC/EUR.") else
               {"quote_currency": "USDT"} if message.endswith("Ik ben niet zeker.") else {}),
        }
        assert observed[-1]["personal_asset_scope"]["pair"] == expected_pair
        assert observed[-1]["personal_asset_scope"]["market_scope"] == market_scope
        if expected_pair:
            assert calls[1].inputs == {
                "asset": "BTC", "quote_currency": expected_pair.split("/", 1)[1],
            }
            assert {row["scope"] for row in observed[-1]["results"]} >= {
                "read_profile", "read_portfolio", "read_saved_setup_inventory",
                "read_asset_scores", "read_market_snapshot", "read_setup_market_matches",
            }
        else:
            assert observed[-1]["personal_asset_scope"]["available_pairs"] == available


def test_stock_pair_request_never_substitutes_catalog_usd_for_eur(monkeypatch):
    observed = []

    async def loop_run(loop, **_kwargs):
        call = loop.catalog.validate("get_personal_asset_outlook", {"asset": "BTC"})
        result = await loop.executor(call)
        observed.append(result)
        return FinnResponsesResult(
            text="Ik licht het gevraagde aandeel toe.", response_id="stock-read",
            tool_trace=({"name": call.name, "status": result["status"], "result": result},),
            answer_kind="free_text", model_led_coach=True,
        )

    monkeypatch.setattr(
        "backend.services.finn_v2_responses_front_door.FinnResponsesLoop.run", loop_run,
    )
    for symbol in ("AAPL", "SPY"):
        for quote, expected_reads, market_scope in (
            ("EUR", 1, "unsupported_requested_pair"),
            ("USD", 2, "asset"),
            ("bare", 2, "asset"),
        ):
            front = FinnResponsesFrontDoor(
                client=object(), session=object(), user_id=7, run_id="stock-outlook",
                model_led_coach=True,
            )
            calls = []

            async def fake_read(call):
                calls.append(call)
                if call.name == "get_personal_asset_outlook":
                    return {"status": "completed", "results": [
                        {"scope": "read_profile", "status": "completed", "data": {}},
                        {"scope": "read_portfolio", "status": "completed", "data": {}},
                        {"scope": "read_saved_setup_inventory", "status": "completed",
                         "data": {"complete": True, "setups": []}},
                        {"scope": "read_watchlist", "status": "completed", "data": {"symbols": []}},
                    ]}
                return {"status": "completed", "results": []}

            front.reads = AsyncMock(side_effect=fake_read)
            asyncio.run(front.run(
                message=(f"Wat vind je van {symbol}?" if quote == "bare" else
                         f"Wat vind je van {symbol}/{quote}?"), instructions="",
                conversation_context={}, verified_asset=None,
                workspace_hints={"page": "/asset", "symbol": symbol, "quote_currency": "EUR"},
            ))
            assert calls[0].inputs == {
                "asset": symbol,
                **({"quote_currency": "USD"} if quote != "EUR" else {}),
            }
            assert len(calls) == expected_reads
            if quote != "EUR":
                assert calls[1].inputs == {"asset": symbol, "quote_currency": "USD"}
            assert observed[-1]["personal_asset_scope"]["market_scope"] == market_scope
