import assert from "node:assert/strict";
import test from "node:test";

import { coachFeedDetailsHref } from "../lib/finnCoachFeedLinks.mjs";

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

test("feed items without an asset never link to an empty symbol", () => {
  assert.equal(coachFeedDetailsHref({event_type: "proposal_pending", subject_type: "proposal",
    status: "resolved"}), "/asset");
  assert.equal(coachFeedDetailsHref({event_type: "proposal_pending", subject_type: "proposal",
    status: "resolved",
    evidence: {trading_pair: "BTC/EUR"}}), "/asset?symbol=BTC");
  assert.equal(coachFeedDetailsHref({subject_type: "proposal",
    evidence: {operation_type: "save_trader_profile"}}), "/profile");
  assert.equal(coachFeedDetailsHref({subject_type: "proposal", symbol: "ETH",
    evidence: {target_type: "setup", target_id: 12}}), "/setup?symbol=ETH&setup_id=12");
});

test("missing-indicator bot notice opens the manual trade review", () => {
  assert.equal(coachFeedDetailsHref({subject_type: "bot", subject_id: 42,
    symbol: "ETH", event_type: "data_blocked",
    evidence: {missing_indicators: {macro: ["US10Y"]}}}),
  "/bot?symbol=ETH&bot_id=42&focus=trade");
});
