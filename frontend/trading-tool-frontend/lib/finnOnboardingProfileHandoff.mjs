export const FINN_ONBOARDING_PROFILE_PARAM = "finn_intro";
const HANDOFF_KEY_PREFIX = "finn:onboarding-profile:";

export function createFinnOnboardingProfileHandoff(storage, ownerId, token) {
  if (!storage || ownerId == null || typeof token !== "string" || !/^[0-9a-f-]{36}$/i.test(token)) return null;
  storage.setItem(`${HANDOFF_KEY_PREFIX}${ownerId}`, token);
  return token;
}

export function consumeFinnOnboardingProfileHandoff(storage, ownerId, token) {
  if (!storage || ownerId == null || typeof token !== "string") return false;
  const key = `${HANDOFF_KEY_PREFIX}${ownerId}`;
  const expected = storage.getItem(key);
  if (!expected || expected !== token) return false;
  storage.removeItem(key);
  return true;
}

export function withFinnOnboardingProfileHandoff(path, token) {
  const [pathname, query = ""] = String(path || "/dashboard").split("?", 2);
  const params = new URLSearchParams(query);
  params.set(FINN_ONBOARDING_PROFILE_PARAM, token);
  return `${pathname}?${params.toString()}`;
}

export function finnOnboardingProfileQuestion(locale) {
  const language = String(locale || "nl").replace("_", "-").split("-", 1)[0].toLowerCase();
  if (language === "en") {
    return "Update my trader profile. I have completed onboarding. Ask what I want to achieve with my portfolio, whether I picture one asset or a mix, and which background or limit matters to me. Ask one open question. Prepare a profile proposal only after I answer, and wait for my confirmation.";
  }
  if (language === "de") {
    return "Aktualisiere mein Traderprofil. Ich habe das Onboarding abgeschlossen. Frage, was ich mit meinem Portfolio erreichen möchte, ob ich eine Anlage oder eine Mischung plane und welcher Hintergrund oder welche Grenze mir wichtig ist. Stelle eine offene Frage. Erstelle erst nach meiner Antwort einen Profilvorschlag zur Bestätigung.";
  }
  return "Werk mijn traderprofiel bij. Ik heb de onboarding afgerond. Vraag wat ik met mijn portefeuille wil bereiken, of ik één asset of een mix voor ogen heb en welke achtergrond of grens belangrijk is. Stel één open vraag. Maak pas na mijn antwoord een profielvoorstel dat ik kan bevestigen.";
}
