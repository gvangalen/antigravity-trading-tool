import assert from "node:assert/strict";
import test from "node:test";

import { coachFeedDetailsHref, coachFeedDestinationLabel, openFeedDestinationAfterRead } from "../lib/finnCoachFeedLinks.mjs";

test("an obsolete unread feed card cannot navigate after its read endpoint returns 404", async () => {
  const opened = [];
  assert.equal(await openFeedDestinationAfterRead(async () => false, () => opened.push("opened")), false);
  assert.deepEqual(opened, []);
  assert.equal(await openFeedDestinationAfterRead(async () => true, () => opened.push("opened")), true);
  assert.deepEqual(opened, ["opened"]);
});

test("weekly coaching links to its saved reflection week", () => {
  assert.equal(coachFeedDetailsHref({subject_type: "reflection",
    evidence: {week_start: "2026-11-09"}}),
  "/report?reflection_week=2026-11-09#finn-trades-title");
});

test("finished trade review opens the saved analysis", () => {
  assert.equal(coachFeedDetailsHref({event_type: "trade_review_ready",
    subject_type: "trade_review", subject_id: "42"}),
  "/report?trade_review_id=42#finn-trades-title");
});

test("pair-scoped suggestion preserves the exact quote", () => {
  assert.equal(coachFeedDetailsHref({subject_type: "asset", symbol: "BTC",
    evidence: {market_id: 12, trading_pair: "BTC/USDT"}}),
  "/asset?symbol=BTC&variant=v3&tab=market&quote=USDT");
  assert.equal(coachFeedDetailsHref({subject_type: "asset", symbol: "AAPL",
    evidence: {trading_pair: "AAPL"}}), "/asset?symbol=AAPL");
});

test("missing-indicator bot notice opens the manual trade review", () => {
  assert.equal(coachFeedDetailsHref({subject_type: "bot", subject_id: 42,
    symbol: "ETH", event_type: "data_blocked",
    evidence: {missing_indicators: {macro: ["US10Y"]}}}),
  "/bot?symbol=ETH&bot_id=42&focus=trade");
});

test("feed actions name their destination instead of promising an extra detail view", () => {
  const copy = { openSetup: "Open setup", openAnalysis: "Open analyse",
    openPortfolio: "Open portefeuille", openReflection: "Open reflectie",
    openTradeReview: "Open tradereview", openBot: "Open bot",
    viewReport: "Bekijk rapport", openPage: "Open pagina",
    reviewManualBuy: "Beoordeel handmatige koop" };
  assert.equal(coachFeedDestinationLabel({ subject_type: "setup" }, copy), "Open setup");
  assert.equal(coachFeedDestinationLabel({ subject_type: "asset" }, copy), "Open analyse");
  assert.equal(coachFeedDestinationLabel({ subject_type: "portfolio" }, copy), "Open portefeuille");
  assert.equal(coachFeedDestinationLabel({ subject_type: "reflection" }, copy), "Open reflectie");
  assert.equal(coachFeedDestinationLabel({ event_type: "trade_review_ready" }, copy), "Open tradereview");
  assert.equal(coachFeedDestinationLabel({ subject_type: "report" }, copy), "Bekijk rapport");
  assert.equal(coachFeedDestinationLabel({ subject_type: "bot" }, copy), "Open bot");
  assert.equal(coachFeedDestinationLabel({}, copy), "Open pagina");
});
