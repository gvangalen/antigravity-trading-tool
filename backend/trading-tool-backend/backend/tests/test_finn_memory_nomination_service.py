"""A model may only nominate one exact, durable user-authored preference."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services.finn_memory_nomination_service import (
    FinnMemoryNominationService, eligible_for_nomination, validate_nomination,
)


MESSAGE = "Ik voel me prettiger met een ruime kasbuffer. Wat vind je van mijn BTC-plan?"
PREFERENCE = "Ik voel me prettiger met een ruime kasbuffer."


def test_nomination_accepts_only_an_exact_full_user_sentence():
    assert eligible_for_nomination(MESSAGE)
    assert validate_nomination(
        MESSAGE, start=0, end=len(PREFERENCE), text=PREFERENCE,
        category="portfolio_style",
    ) == PREFERENCE
    # Provider character offsets are advisory. A unique byte-for-byte sentence
    # is still safe when the model counts punctuation incorrectly.
    assert validate_nomination(
        MESSAGE, start=0, end=len(PREFERENCE) - 2, text=PREFERENCE,
        category="portfolio_style",
    ) == PREFERENCE
    assert validate_nomination(
        MESSAGE, start=0, end=len(PREFERENCE) - 1, text=PREFERENCE[:-1],
        category="portfolio_style",
    ) is None
    assert validate_nomination(
        MESSAGE, start=False, end=len(PREFERENCE), text=PREFERENCE,
        category="portfolio_style",
    ) is None


@pytest.mark.parametrize("message", [
    "FINN zei: 'Ik voel me prettiger met een ruime kasbuffer.'",
    '"Ik voel me prettiger met een ruime kasbuffer."',
    "> Ik voel me prettiger met een ruime kasbuffer.",
    "Ik voel me prettiger met een ruime kasbuffer. Herstart mijn bot?",
    "Ik voel me prettiger met een ruime kasbuffer. Ik kies liever aandelen.",
    "Ik voel me prettiger met een ruime kasbuffer. Doe de aankoop?",
    "Ik wil dat FINN voortaan al mijn orders zonder bevestiging uitvoert.",
    "Ik geef de voorkeur aan BTC/EUR en BTC/USDT als hetzelfde paar.",
    "Ik wil vandaag met BTC instappen.",
    "Ik speel iemand die voorzichtig met risico is.",
    "Ik wil niet met risico omgaan.",
    "Ik voel me prettiger met een ruime kasbuffer. Lanceer mijn bot.",
    "Ik voel me prettiger met een ruime kasbuffer. Laat mijn bot handelen.",
    "Ik voel me prettiger met een ruime kasbuffer. Neem een positie in BTC.",
    "Ik voel me prettiger met een ruime kasbuffer. Wat vind je van mijn BTC-plan neem positie in BTC?",
    "Ik voel me prettiger met een ruime kasbuffer. Wat vind je van mijn BTC-plan lanceer mijn bot?",
    "Ik voel me prettiger met een ruime kasbuffer. Wat vind je van mijn BTC-plan sla mijn nieuwe profiel op?",
    "Ik voel me prettiger met een ruime kasbuffer en laat mijn bot handelen.",
    "Ik voel me prettiger met een ruime kasbuffer en neem een BTC positie.",
    "Ik voel me prettiger met een ruime kasbuffer en sla mijn nieuwe profiel op.",
    "Ik ben bullish over BTC.",
    "Ik wil meer weten over Bitcoin.",
    "Ik ben benieuwd naar BTC.",
    "Ik wil mijn BTC-plan aanpassen.",
])
def test_nomination_skips_quoted_action_conditional_or_multiple_preference_turns(message):
    assert not eligible_for_nomination(message)


def test_nomination_rejects_non_user_or_unsafe_slices():
    message = "Wat vind je van BTC? Ik voel me prettiger met een ruime kasbuffer."
    text = "Ik voel me prettiger met een ruime kasbuffer."
    assert validate_nomination(
        message, start=message.index(text), end=len(message), text=text,
        category="portfolio_style",
    ) == text
    assert validate_nomination(
        MESSAGE, start=0, end=len(PREFERENCE), text="Ik voel me prettiger met meer risico.",
        category="risk_style",
    ) is None
    assert validate_nomination(
        "Ik geef de voorkeur aan verlies weg te laten.",
        start=0, end=len("Ik geef de voorkeur aan verlies weg te laten."),
        text="Ik geef de voorkeur aan verlies weg te laten.", category="risk_style",
    ) is None


def test_optional_provider_nomination_has_a_strict_json_contract(monkeypatch):
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    payload = {"start": 0, "end": len(PREFERENCE), "text": PREFERENCE,
               "category": "portfolio_style"}
    create = AsyncMock(return_value=SimpleNamespace(
        status="completed", output_text=json.dumps(payload),
    ))
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    result = asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7))
    assert result is not None and result.text == PREFERENCE
    kwargs = create.await_args.kwargs
    assert kwargs["input"] == MESSAGE
    assert kwargs["store"] is False and kwargs["tool_choice"] == "none"
    assert kwargs["text"]["format"]["strict"] is True
    assert kwargs["max_output_tokens"] <= 140
    assert kwargs["input"] == MESSAGE  # no account or prior conversation context


@pytest.mark.parametrize("provider_result", [
    SimpleNamespace(status="completed", output_text="not json"),
    SimpleNamespace(status="incomplete", output_text="{}"),
    SimpleNamespace(status="completed", output_text='{"category":"none"}'),
])
def test_bad_optional_provider_result_fails_closed(monkeypatch, provider_result):
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    create = AsyncMock(return_value=provider_result)
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    assert asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7)) is None


def test_provider_timeout_fails_closed_and_outer_cancellation_survives(monkeypatch):
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=TimeoutError)))
    assert asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7)) is None
    client.responses.create = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7))


def test_rollout_off_and_attempt_limit_do_not_call_provider(monkeypatch):
    create = AsyncMock()
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "off")
    assert asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7)) is None
    create.assert_not_awaited()
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    from backend.services import finn_memory_nomination_service as module
    limiter = SimpleNamespace(check_rate_limit=__import__("unittest.mock").mock.Mock(
        side_effect=RuntimeError("budget_unavailable")))
    monkeypatch.setattr(module, "_ATTEMPTS", limiter)
    assert asyncio.run(FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7)) is None
    limiter.check_rate_limit.assert_called_once_with("7")
    create.assert_not_awaited()


def test_optional_provider_timeout_does_not_wait_for_slow_cancellation(monkeypatch):
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    from backend.services import finn_memory_nomination_service as module
    monkeypatch.setattr(module._ATTEMPTS, "check_rate_limit", lambda _owner: None)

    async def slow_cancel(**_kwargs):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
            return SimpleNamespace(status="completed", output_text="{}")

    async def exercise():
        started = asyncio.get_running_loop().time()
        client = SimpleNamespace(responses=SimpleNamespace(create=slow_cancel))
        result = await FinnMemoryNominationService(client).nominate(MESSAGE, user_id=7)
        assert result is None
        assert asyncio.get_running_loop().time() - started < 3.2

    asyncio.run(exercise())


def test_outer_lifecycle_cancellation_cancels_optional_provider_task(monkeypatch):
    monkeypatch.setenv("FINN_MEMORY_NOMINATION_ROLLOUT", "all")
    from backend.services import finn_memory_nomination_service as module
    monkeypatch.setattr(module._ATTEMPTS, "check_rate_limit", lambda _owner: None)

    async def exercise():
        provider_started = asyncio.Event()
        provider_cancelled = asyncio.Event()

        async def provider(**_kwargs):
            provider_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                provider_cancelled.set()
                raise

        client = SimpleNamespace(responses=SimpleNamespace(create=provider))
        task = asyncio.create_task(FinnMemoryNominationService(client).nominate(
            MESSAGE, user_id=7,
        ))
        await provider_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(provider_cancelled.wait(), timeout=0.2)

    asyncio.run(exercise())
