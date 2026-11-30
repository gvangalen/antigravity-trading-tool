export const FINN_ONBOARDING_PROFILE_PARAM = "finn_intro";
export const FINN_ONBOARDING_PROFILE_VALUE = "profile";

export function withFinnOnboardingProfileHandoff(path) {
  const [pathname, query = ""] = String(path || "/dashboard").split("?", 2);
  const params = new URLSearchParams(query);
  params.set(FINN_ONBOARDING_PROFILE_PARAM, FINN_ONBOARDING_PROFILE_VALUE);
  return `${pathname}?${params.toString()}`;
}

export function finnOnboardingProfileQuestion(locale) {
  const language = String(locale || "nl").replace("_", "-").split("-", 1)[0].toLowerCase();
  if (language === "en") {
    return "Update my trader profile. I have completed onboarding. Ask which personal preference or limit you should remember alongside my saved choices. Prepare a proposal only after I answer, and wait for my confirmation.";
  }
  if (language === "de") {
    return "Aktualisiere mein Traderprofil. Ich habe das Onboarding abgeschlossen. Frage, welche persönliche Vorliebe oder Grenze du zusätzlich zu meinen gespeicherten Angaben beachten sollst. Erstelle erst nach meiner Antwort einen Vorschlag zur Bestätigung.";
  }
  return "Werk mijn traderprofiel bij. Ik heb de onboarding afgerond. Vraag welke persoonlijke voorkeur of grens je naast mijn ingevulde keuzes moet onthouden. Maak pas na mijn antwoord een voorstel dat ik kan bevestigen.";
}
