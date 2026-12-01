import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { runInNewContext } from "node:vm";
import { readFinnComposerDraft, writeFinnComposerDraft } from "../lib/finnComposerDraft.mjs";
import {
  createFinnOnboardingProfileHandoff,
  consumeFinnOnboardingProfileHandoff,
  finnOnboardingProfileQuestion,
  withFinnOnboardingProfileHandoff,
} from "../lib/finnOnboardingProfileHandoff.mjs";

const shellSource = await readFile(
  new URL("../components/finn/FinnWorkspaceShell.jsx", import.meta.url), "utf8",
);
const feedSource = await readFile(
  new URL("../components/finn/FinnCoachFeed.jsx", import.meta.url), "utf8",
);
const assistantSource = await readFile(
  new URL("../components/ui/AIAssistant.jsx", import.meta.url), "utf8",
);
const assistantApiSource = await readFile(
  new URL("../lib/api/ai.js", import.meta.url), "utf8",
);
const planSource = await readFile(
  new URL("../components/workflows/MyPlanWorkflow.jsx", import.meta.url), "utf8",
);
const analysisSource = await readFile(
  new URL("../components/workspaces/asset/AssetWorkspaceV3.jsx", import.meta.url), "utf8",
);
const botPageSource = await readFile(
  new URL("../app/(protected)/bot/page.jsx", import.meta.url), "utf8",
);
const providersSource = await readFile(
  new URL("../app/providers/AppProviders.tsx", import.meta.url), "utf8",
);

test("onboarding profile handoff is one-time and bound to the signed-in owner", () => {
  const values = new Map();
  const storage = {
    setItem: (key, value) => values.set(key, value),
    getItem: (key) => values.get(key) ?? null,
    removeItem: (key) => values.delete(key),
  };
  const token = "12345678-1234-1234-1234-123456789abc";
  assert.equal(createFinnOnboardingProfileHandoff(storage, 42, token), token);
  assert.equal(withFinnOnboardingProfileHandoff("/dashboard?symbol=BTC", token),
    `/dashboard?symbol=BTC&finn_intro=${token}`);
  assert.equal(consumeFinnOnboardingProfileHandoff(storage, 43, token), false);
  assert.equal(consumeFinnOnboardingProfileHandoff(storage, 42, "wrong"), false);
  assert.equal(consumeFinnOnboardingProfileHandoff(storage, 42, token), true);
  assert.equal(consumeFinnOnboardingProfileHandoff(storage, 42, token), false);
});

test("onboarding handoff asks FINN about portfolio intent before a confirmed profile proposal", () => {
  for (const [locale, portfolioWord] of [["nl", "portefeuille"], ["en", "portfolio"], ["de", "Portfolio"]]) {
    const prompt = finnOnboardingProfileQuestion(locale);
    assert.ok(prompt.includes(portfolioWord));
    assert.match(prompt, /mix|Mischung/);
    assert.match(prompt, /confirm|bevestig|Bestätigung/);
  }
});

test("a late shared session restore cannot replace the new onboarding conversation", () => {
  assert.match(assistantSource, /const restoreGeneration = sessionRestoreGenerationRef\.current/);
  assert.match(assistantSource, /const detail = await getFinnV2ConversationDetail\(candidateId\);\s*if \(restoreGeneration !== sessionRestoreGenerationRef\.current\) return;\s*activeFinnSessionIdRef\.current = candidateId/);
  assert.match(assistantSource, /if \(commandRequest\.newConversation\) \{\s*sessionRestoreGenerationRef\.current \+= 1/);
});

test("bot page and FINN chat share the selected bot provider", () => {
  assert.match(providersSource, /<ActiveBotProvider>/);
  assert.doesNotMatch(botPageSource, /<ActiveBotProvider>/);
  assert.match(botPageSource, /url\.searchParams\.set\("bot_id", String\(botId\)\)/);
  assert.match(botPageSource, /url\.searchParams\.set\("symbol", symbol\)/);
});

test("shared workspace shows the persisted coach feed and opens chat on demand", () => {
  assert.match(shellSource, /<FinnCoachFeed\s+key=/);
  assert.match(shellSource, /<AIAssistant\s+[\s\S]*?commandRequest=/);
  assert.doesNotMatch(shellSource, /loadMissionControl|first_dashboard_context/);
  assert.doesNotMatch(assistantSource, /loadMissionControl\(|fetchFinnMissionControl/);
  assert.doesNotMatch(assistantApiSource, /assistant\/mission-control/);
});

test("web confirmation uses the FINN V2 proposal contract without legacy action writes", () => {
  assert.match(assistantSource, /confirmAndExecuteFinnV2Proposal\(\s*action\.proposal_id, reviewedName \|\| latestProposal\.review_target_name/);
  assert.match(assistantApiSource, /\/execute[\s\S]*?expected_review_target_name: expectedReviewTargetName \|\| undefined/);
  assert.match(assistantSource, /const objectName = verifiedTargetName \|\| displayContext\.name/);
  assert.match(assistantSource, /namedTargetReview && !verifiedTargetName/);
  assert.doesNotMatch(assistantSource, /executeAssistantAction|executePendingAction|fetchFinnState/);
  assert.doesNotMatch(assistantApiSource, /\/api\/assistant\/actions\/execute|\/api\/assistant\/finn\/state/);
  assert.match(assistantSource, /getFinnV2ConversationDetail\(candidateId\)/);
  assert.doesNotMatch(assistantSource, /getAssistantSessionDetail/);
  assert.doesNotMatch(assistantApiSource, /\/api\/assistant\/sessions/);
});

test("feed discussion enters the persistent FINN panel with its event identity", () => {
  assert.match(shellSource, /setFeedDiscussion\(\{ request: handoff, draft: nextQuery \}\)/);
  assert.match(shellSource, /data-feed-handoff-id=\{feedDiscussion\?\.request\.context\.feed_item_id \|\| undefined\}/);
  assert.match(shellSource, /data-testid="finn-chat-panel"/);
  assert.match(shellSource, /commandRequest=\{feedDiscussion \? feedDiscussion\.request : commandRequest\}/);
  assert.match(shellSource, /feedSelection=\{feedDiscussion \?/);
  assert.match(assistantSource, /selectedFeedItemForSubmission\(\s*feedSelection/);
  assert.match(assistantSource, /chatSessionId,\s*selectedFeedItemId/);
  assert.match(assistantApiSource, /feed_item_id: feedItemId/);
  assert.match(shellSource, /closeFeedDiscussion\(feedDiscussion\.request\.nonce\)/);
  assert.match(shellSource, /closeLabel=\{workspaceCopy\.closeBackdrop\}/);
  assert.match(feedSource, /onDiscuss\?\.\(item\.id,/);
  assert.match(shellSource, /resolveFeedItemContext\(item\)/);
  assert.match(assistantSource, /selectedCommandSymbol = commandRequest\?\.mode === "chat"/);
  assert.match(assistantSource, /value=\{displayedContextInstrument\}/);
  assert.match(assistantSource, /contextInstrumentOptions\.map\(\(asset\)/);
  assert.match(assistantSource, /feedDraftWasEdited\(commandRequest, nextQuery\)/);
  assert.match(assistantSource, /resolveFeedDraftQuery\(/);
  assert.match(assistantSource, /aria-label=\{closeLabel \|\| at\("uiText\.closeChat"\)\}/);
});

test("plan card opens FINN with its own asset and quote currency", () => {
  assert.match(planSource, /quote_currency: setup\?\.quote_currency \|\| strategy\?\.quote_currency \|\| null/);
  assert.match(assistantSource, /activeChatAssetOverride\?\.symbol \|\| selectedCommandSymbol \|\| context\.symbol/);
});

test("a feed item closed between listing and handling reloads the current feed", async () => {
  const statusHandler = feedSource.match(/  const setStatus = async \(id, action\) => \{[\s\S]*?\n  \};/);
  assert.ok(statusHandler);
  const events = [];
  const context = {
    fetchAuth: async () => { throw Object.assign(new Error("closed"), { status: 404 }); },
    refresh: async () => { events.push("refresh"); },
    setError: () => { events.push("error"); },
    encodeURIComponent,
    JSON,
  };
  runInNewContext(`${statusHandler[0]}\nglobalThis.handleStatus = setStatus;`, context);
  await context.handleStatus("expired-item", "handled");
  assert.deepEqual(events, ["refresh"]);
});

test("ordinary questions submit directly and chat stays beside the workspace", () => {
  assert.match(shellSource, /mode: "chat", query: composerQuery\.trim\(\), autoSubmit: true/);
  assert.match(shellSource, /xl:pr-\[440px\]/);
  assert.match(shellSource, /dock\s+expanded=/);
  assert.doesNotMatch(shellSource, /backdrop-blur-sm/);
  assert.match(assistantSource, /if \(event\.key === "Enter" && !event\.shiftKey && !event\.nativeEvent\.isComposing\)/);
  assert.match(assistantSource, /\{isCommandSearchOpen \? \(\s*<FinnCommandCenter/);
});

test("unsent composer drafts survive remount only for their owner", () => {
  const entries = new Map();
  const storage = {
    getItem: (key) => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key),
  };
  writeFinnComposerDraft(storage, 17, "Onverzonden ETH-conceptvraag");
  assert.equal(readFinnComposerDraft(storage, 17), "Onverzonden ETH-conceptvraag");
  assert.equal(readFinnComposerDraft(storage, 18), "");
  writeFinnComposerDraft(storage, 17, "");
  assert.equal(readFinnComposerDraft(storage, 17), "");
  assert.match(shellSource, /hydratedDraftOwnerId === ownerId/);
});

test("explicit contextual requests still reach ordinary FINN chat", () => {
  assert.match(shellSource, /context:\s*detail\.context\s*\|\|\s*null/);
  assert.match(shellSource, /autoSubmit:\s*Boolean\(detail\.autoSubmit\)/);
  assert.match(assistantSource, /\.\.\.\(commandRequest\?\.context\s*\|\|\s*\{\}\)/);
});

test("indicator details rely on the persistent FINN chat without a second discussion button", () => {
  assert.match(shellSource, /data-testid="finn-chat-panel"/);
  assert.doesNotMatch(analysisSource, /askFinnContext|indicatorQuestion|openFinnContext|requestIndicatorContext|finnResult/);
});

test("plan actions use FINN chat rather than inline specialist cards", () => {
  assert.doesNotMatch(planSource, /FinnSpecialistContext/);
  assert.match(planSource, /onFinnAction=\{\(\) => askFinnForPlan\(activePlan, "setup"\)\}/);
  assert.match(planSource, /onAskFinn=\{\(\) => askFinnForPlan\(plan\)\}/);
});
