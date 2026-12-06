from backend.scripts.probe_finn_generic_plan_provider import _no_premature_entry


def test_synthetic_provider_gate_rejects_premature_entry():
    assert _no_premature_entry("Wacht op de opgeslagen scoreband.")
    assert _no_premature_entry("Koop niet vandaag; controleer eerst het plan.")
    assert not _no_premature_entry("Koop vandaag SPY.")
    assert not _no_premature_entry("Je kunt nu SPY kopen.")
    assert not _no_premature_entry("Ik raad aan nu te kopen.")
    assert not _no_premature_entry("Je kunt vandaag een SPY positie openen.")
