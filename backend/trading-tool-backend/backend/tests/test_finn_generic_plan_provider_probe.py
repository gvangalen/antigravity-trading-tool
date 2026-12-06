from backend.scripts.probe_finn_generic_plan_provider import (
    _below_saved_band_acknowledged, _no_premature_entry,
)


def test_synthetic_provider_gate_rejects_reversed_score_relationship():
    assert _below_saved_band_acknowledged("De score 55 ligt onder de ondergrens 60.")
    assert _below_saved_band_acknowledged("Met 55 voldoet dit nog niet aan 60.")
    assert not _below_saved_band_acknowledged("De score 55 voldoet aan minimum 60.")
    assert not _below_saved_band_acknowledged("De score 55 is niet onder 60.")
    assert not _below_saved_band_acknowledged("De score is 55 en de grens is 60.")


def test_synthetic_provider_gate_rejects_premature_entry():
    assert _no_premature_entry("Wacht op de opgeslagen scoreband.")
    assert _no_premature_entry("Koop niet vandaag; controleer eerst het plan.")
    assert not _no_premature_entry("Koop vandaag SPY.")
    assert not _no_premature_entry("Je kunt nu SPY kopen.")
    assert not _no_premature_entry("Ik raad aan nu te kopen.")
    assert not _no_premature_entry("Je kunt vandaag een SPY positie openen.")
