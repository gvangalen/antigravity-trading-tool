import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

import { canDiscussFeedItem, canUpdateFeedStatus } from "../lib/finnCoachFeedActions.mjs";
import { coachFeedDiscussionQuestion } from "../lib/finnCommandSearch.js";

test("watchlist feed discussion uses the exact pair and remains advisory", () => {
  const prompt = coachFeedDiscussionQuestion({
    event_type: "watchlist_added", symbol: "BTC",
    evidence: { trading_pair: "BTC/USDT", market_id: 34 },
  }, "nl");
  assert.match(prompt, /BTC\/USDT/);
  assert.match(prompt, /wijzig of sla niets op/i);
  assert.doesNotMatch(prompt, /BTC\/EUR/);
  const unpaired = coachFeedDiscussionQuestion({
    event_type: "watchlist_added", symbol: "AAPL", evidence: { trading_pair: "AAPL" },
  }, "nl");
  assert.match(unpaired, /leid geen handelspaar af/i);
});

test("journey feed questions reread current scores and strategy state", () => {
  const analysis = coachFeedDiscussionQuestion({ event_type: "analysis_ready", symbol: "BTC",
    evidence: { trading_pair: "BTC/USDT", market_id: 34 } }, "nl");
  assert.match(analysis, /welke mogelijkheden/i);
  assert.match(analysis, /welke raad je aan/i);
  assert.doesNotMatch(analysis, /bronmomenten|uitvoeringskoers/i);
  assert.match(analysis, /BTC\/USDT/);
  assert.match(analysis, /Maak niets aan/);
  const strategy = coachFeedDiscussionQuestion({ event_type: "strategy_next_step", symbol: "BTC",
    evidence: { trading_pair: "BTC/USDT", setup_name: "BTC plan" } }, "nl");
  assert.match(strategy, /inmiddels een strategie/);
  assert.match(strategy, /BTC plan/);
  const paper = coachFeedDiscussionQuestion({ event_type: "paper_next_step", symbol: "BTC",
    evidence: { trading_pair: "BTC/USDT", setup_name: "BTC plan" } }, "nl");
  assert.match(paper, /Paper-proef/);
  assert.match(paper, /Activeer of verhandel niets/);
});

test("fresh strategy card exposes direct Bespreek and separate mark-read action", () => {
  const card = { id: "synthetic-card", event_type: "strategy_next_step", status: "unread",
    symbol: "BTC", evidence: { trading_pair: "BTC/USDT", setup_name: "QA plan" } };
  assert.equal(canDiscussFeedItem(card, false), true);
  assert.equal(canUpdateFeedStatus(card), true);
  assert.match(coachFeedDiscussionQuestion(card, "nl"), /BTC\/USDT/);

  const source = readFileSync(new URL("../components/finn/FinnCoachFeed.jsx", import.meta.url), "utf8");
  assert.match(source, /DIRECT_DISCUSS_EVENTS = new Set\(\[[\s\S]*?"strategy_next_step"/);
  assert.match(source, /directDiscuss && canDiscuss \? \([\s\S]*?onClick=\{\(\) => discuss\(item\)\}/);
  assert.match(source, /onDiscuss\?\.\(item\.id, coachFeedDiscussionQuestion\(item, locale\), item\)/);
  assert.match(source, /showMarkRead = item\.status === "unread"/);
  assert.match(source, /showMarkRead \? <button[^>]*onClick=\{\(\) => \{ menuRef\.current\.open = false; onMarkRead\(\); \}\}/);
  assert.match(source, /onMarkRead=\{\(\) => void setStatus\(item\.id, "read"\)\}/);
  assert.match(source, /fetchAuth\(`\/api\/assistant\/feed\/\$\{encodeURIComponent\(id\)\}\/\$\{action\}`/);
});

test("opening any unread feed destination or chat marks the update read", () => {
  const source = readFileSync(new URL("../components/finn/FinnCoachFeed.jsx", import.meta.url), "utf8");
  assert.match(source, /const discuss = \(item\) => \{\s*if \(item\.status === "unread"\) void setStatus\(item\.id, "read"\);/);
  assert.match(source, /if \(item\.status !== "unread"\) return;[\s\S]*?event\.metaKey \|\| event\.ctrlKey/);
  assert.match(source, /onAuxClick=\{\(event\) => \{\s*if \(event\.button === 1 && item\.status === "unread"\)/);
  assert.doesNotMatch(source, /if \(!isReport \|\| item\.status !== "unread"\) return/);
  assert.match(source, /openFeedDestinationAfterRead\(\s*\(\) => setStatus\(item\.id, "read"\)/);
  assert.doesNotMatch(source, /setStatus\(item\.id, "read"\)\.finally/);
});

test("report discussion asks for the saved numeric score separately from current Analyse", () => {
  const question = coachFeedDiscussionQuestion({
    event_type: "daily_report_ready", symbol: "SOL",
    evidence: { report_type: "daily", report_date: "2026-11-21", attention_pair: "SOL/EUR" },
  }, "nl");
  assert.match(question, /opgeslagen numerieke benchmarkscore voor SOL\/EUR/);
  assert.match(question, /rapportdatum/);
  assert.match(question, /ontbrekende rapportscore niet af uit de actuele score/);
  assert.match(question, /Wijzig niets/);
});

test("historical handled missing-score card remains discussable without reopening its status", () => {
  const card = { event_type: "data_blocked", status: "handled" };
  assert.equal(canDiscussFeedItem(card, true), true);
  assert.equal(canDiscussFeedItem(card, false), false);
  assert.equal(canUpdateFeedStatus(card), false);
});

test("verified report attention can be discussed while generic reports remain links", () => {
  assert.equal(canDiscussFeedItem({ event_type: "bot_decision", status: "read" }, false), true);
  assert.equal(canUpdateFeedStatus({ event_type: "bot_decision", status: "read" }), true);
  assert.equal(canDiscussFeedItem({ event_type: "daily_report_ready", status: "read" }, true), false);
  assert.equal(canDiscussFeedItem({ event_type: "daily_report_ready", status: "read",
    evidence: { attention_kind: "benchmark_unavailable", attention_pair: "BTC/USDT" } }, false), true);
});

test("only a verified filled Paper sale offers a reflection", () => {
  const executed = coachFeedDiscussionQuestion({ event_type: "bot_decision", symbol: "BTC",
    evidence: { action: "sell", status: "executed", order_status: "filled" } }, "nl");
  const unverified = coachFeedDiscussionQuestion({ event_type: "bot_decision", symbol: "BTC",
    evidence: { action: "sell", status: "executed" } }, "nl");
  assert.match(executed, /reflectievraag/);
  assert.doesNotMatch(unverified, /reflectievraag/);
});

test("Paper position risk card opens a bounded current-risk discussion", () => {
  const question = coachFeedDiscussionQuestion({ event_type: "position_risk", symbol: "BTC",
    title: "Hoge huidige positieconcentratie · Paper",
    evidence: { trading_pair: "BTC/USDT" } }, "nl");
  assert.match(question, /BTC\/USDT/);
  assert.match(question, /huidige, opnieuw gelezen positieconcentratie/);
  assert.match(question, /waarderingsmoment/);
  assert.match(question, /wijzig geen bot of positie/);
});
