import test from "node:test";
import assert from "node:assert/strict";

import {
  feedHeaderInstrument,
  finnInstrumentOptions,
  finnSelectedInstrument,
  finnPageInstrumentKey,
  normalizeScopedAssetSymbol,
  resolveFinnBotPageContext,
  resolveFinnBotContextSymbol,
  resolveFinnContextSymbol,
  resolveFinnSubmissionContext,
  resolveScopedAssetStatus,
  shouldBlockFinnSubmission,
} from "../lib/finnAssetIsolation.js";

test("FINN's header labels the selected pair, including outside feed handoffs", () => {
  assert.equal(feedHeaderInstrument("BTC", "USDT"), "BTC/USDT");
  assert.equal(feedHeaderInstrument("BTC", "EUR"), "BTC/EUR");
});

test("FINN offers the watchlist's exact pairs and keeps the displayed route pair available", () => {
  const options = finnInstrumentOptions([
    { symbol: "BTC", quote_currency: "USDT" },
    { symbol: "BTC", quote_currency: "EUR" },
    { symbol: "ETH", quote_currency: "USDT" },
  ], { symbol: "BTC", quote_currency: "USDT" });
  assert.deepEqual(options.map((item) => item.key), ["BTC/USDT", "BTC/EUR", "ETH/USDT"]);
});

test("FINN replaces a bare BTC selection with its watchlist pairs", () => {
  const watchlist = [
    { symbol: "BTC" },
    { symbol: "BTC", quote_currency: "USDT" },
    { symbol: "BTC", quote_currency: "EUR" },
    { symbol: "SPY", asset_class: "etf" },
  ];
  const current = { symbol: "BTC", quote_currency: null };
  const options = finnInstrumentOptions(watchlist, current);
  assert.deepEqual(options.map((item) => item.key), ["BTC/USDT", "BTC/EUR", "SPY"]);
  const selected = finnSelectedInstrument(options, current);
  assert.equal(selected.key, "BTC/USDT");
  const submitted = resolveFinnSubmissionContext({
    pathname: "/asset", livePageContext: current, watchlist,
  });
  assert.equal(submitted.symbol, "BTC");
  assert.equal(submitted.quote_currency, "USDT");
});

test("FINN never offers a bare crypto symbol, including before pairs load", () => {
  const current = { symbol: "BTC" };
  assert.deepEqual(finnInstrumentOptions([], current), []);
  assert.equal(finnSelectedInstrument([], current), null);
  assert.deepEqual(finnInstrumentOptions([
    { symbol: "BTC", asset_class: "crypto" },
    { symbol: "AAPL", asset_class: "stock" },
  ], current).map((item) => item.key), ["AAPL"]);
});

test("FINN never labels a stock with a leftover crypto quote", () => {
  const options = finnInstrumentOptions([
    {symbol: "AAPL", asset_class: "stock", quote_currency: "USDT"},
    {symbol: "BTC", asset_class: "crypto", quote_currency: "EUR"},
  ], {symbol: "BTC", quote_currency: "EUR"});
  assert.deepEqual(options.map((item) => item.key), ["BTC/EUR", "AAPL"]);
  assert.deepEqual(finnInstrumentOptions([
    {symbol: "AAPL", asset_class: "stock", quote_currency: "USDT"},
  ], {symbol: "AAPL", quote_currency: "USDT"}).map((item) => item.key), ["AAPL"]);
});

test("FINN uses the requested asset's pair when a command switches away from the page", () => {
  const submitted = resolveFinnSubmissionContext({
    pathname: "/asset",
    livePageContext: { symbol: "AAPL" },
    commandContext: { symbol: "BTC" },
    watchlist: [{ symbol: "BTC", quote_currency: "EUR" }],
  });
  assert.equal(submitted.symbol, "BTC");
  assert.equal(submitted.quote_currency, "EUR");
});

test("FINN preserves an explicitly selected pair and standalone stock", () => {
  const watchlist = [
    { symbol: "BTC", quote_currency: "USDT" },
    { symbol: "BTC", quote_currency: "EUR" },
    { symbol: "AAPL", asset_class: "stock" },
  ];
  const options = finnInstrumentOptions(watchlist, { symbol: "BTC", quote_currency: "EUR" });
  assert.deepEqual(options.map((item) => item.key), ["BTC/EUR", "BTC/USDT", "AAPL"]);
  assert.equal(finnSelectedInstrument(options, { symbol: "BTC", quote_currency: "EUR" }).key, "BTC/EUR");
  assert.equal(finnSelectedInstrument(options, { symbol: "AAPL" }).key, "AAPL");
});

test("a page switch invalidates a prior FINN pair choice, including the same base with another quote", () => {
  assert.notEqual(
    finnPageInstrumentKey("/asset", { symbol: "BTC", quote_currency: "USDT" }),
    finnPageInstrumentKey("/asset", { symbol: "BTC", quote_currency: "EUR" }),
  );
  assert.notEqual(
    finnPageInstrumentKey("/asset", { symbol: "BTC", quote_currency: "USDT" }),
    finnPageInstrumentKey("/dashboard", { symbol: "BTC", quote_currency: "USDT" }),
  );
});
import { matchesWorkspaceAsset } from "../lib/workspace/workspaceAssetScope.mjs";

test("asset switch cannot show an AAPL workspace beneath a BTC heading", () => {
  const periods = { market: "day", macro: "day", technical: "day" };
  const previousWorkspace = { symbol: "AAPL", periods, quote: { price: 347.73 } };
  const currentWorkspace = { symbol: "BTC", periods, quote: { price: 80606 } };
  assert.equal(matchesWorkspaceAsset(previousWorkspace, "BTC", periods), false);
  assert.equal(matchesWorkspaceAsset(currentWorkspace, "BTC", periods), true);
  assert.equal(matchesWorkspaceAsset(currentWorkspace, "BTC", { ...periods, technical: "week" }), false);
  assert.equal(matchesWorkspaceAsset(null, "BTC"), false);
});

test("BTC-user logout to AAPL-user direct /bot keeps FINN blocked during hydration race", () => {
  const btcUserState = {
    isPublicAuthRoute: false,
    sessionChecked: true,
    isAuthenticated: true,
    preferencesHydrated: true,
    selectedAsset: "BTC",
  };
  assert.equal(resolveScopedAssetStatus(btcUserState), "resolved");
  assert.equal(
    resolveFinnContextSymbol({ urlSymbol: null, activeSetupSymbol: null, selectedAsset: "BTC" }),
    "BTC",
  );

  const afterLogout = {
    isPublicAuthRoute: false,
    sessionChecked: true,
    isAuthenticated: false,
    preferencesHydrated: false,
    selectedAsset: null,
  };
  assert.equal(resolveScopedAssetStatus(afterLogout), "unconfigured");
  assert.equal(
    resolveFinnContextSymbol({ urlSymbol: null, activeSetupSymbol: null, selectedAsset: null }),
    null,
  );

  const aaplHydratingOnBotRoute = {
    isPublicAuthRoute: false,
    sessionChecked: true,
    isAuthenticated: true,
    preferencesHydrated: false,
    selectedAsset: null,
  };
  const hydratingStatus = resolveScopedAssetStatus(aaplHydratingOnBotRoute);
  assert.equal(hydratingStatus, "loading");
  assert.equal(
    resolveFinnContextSymbol({ urlSymbol: null, activeSetupSymbol: null, selectedAsset: null }),
    null,
  );
  assert.equal(
    shouldBlockFinnSubmission({ isAuthenticated: true, assetStatus: hydratingStatus }),
    true,
  );

  const aaplResolvedFromUrlDuringHydration = {
    ...aaplHydratingOnBotRoute,
    selectedAsset: "AAPL",
  };
  assert.equal(resolveScopedAssetStatus(aaplResolvedFromUrlDuringHydration), "resolved");
  assert.equal(
    shouldBlockFinnSubmission({ isAuthenticated: true, assetStatus: "resolved" }),
    false,
  );

  const aaplHydrated = {
    ...aaplHydratingOnBotRoute,
    preferencesHydrated: true,
    selectedAsset: "AAPL",
  };
  assert.equal(resolveScopedAssetStatus(aaplHydrated), "resolved");
  assert.equal(
    resolveFinnContextSymbol({ urlSymbol: null, activeSetupSymbol: null, selectedAsset: "AAPL" }),
    "AAPL",
  );
});

test("selected bot determines FINN asset even when the route still names a previous bot", () => {
  const ethBot = { symbol: "ETH", strategy: { setup: { symbol: "ETH" } } };
  assert.equal(resolveFinnBotContextSymbol({ bot: ethBot, routeSymbol: "BTC", selectedAsset: "BTC" }), "ETH");
  assert.equal(resolveFinnBotContextSymbol({ bot: null, routeSymbol: "BTC", selectedAsset: "ETH" }), "BTC");
});

test("visible bot URL outranks a stale bot provider and old asset selection", () => {
  const staleAaplBot = { id: 71, symbol: "AAPL" };
  const context = resolveFinnBotPageContext({
    search: "?symbol=BTC&bot_id=132",
    activeBot: staleAaplBot,
    selectedAsset: "AAPL",
  });
  assert.equal(context.botId, 132);
  assert.equal(context.bot, null);
  assert.equal(context.symbol, "BTC");
});

test("sending from the visible bot ignores a stale chat asset and prior bot flow", () => {
  const livePageContext = {
    page: "/bot", bot_id: 132, symbol: "BTC", setup_id: 11, strategy_id: 22,
  };
  const submitted = resolveFinnSubmissionContext({
    pathname: "/bot", livePageContext,
    latestAssistantState: { current_flow: "read_bot", bot_id: 71, symbol: "AAPL" },
    commandContext: { bot_id: 71, symbol: "AAPL" },
    chatAssetOverride: "AAPL", locale: "nl",
  });
  assert.equal(submitted.bot_id, 132);
  assert.equal(submitted.symbol, "BTC");
  assert.equal(submitted.setup_id, 11);
  assert.equal(submitted.strategy_id, 22);
  assert.equal(submitted.locale, "nl");

  const noBot = resolveFinnSubmissionContext({
    pathname: "/bot", livePageContext: { page: "/bot", bot_id: null, symbol: "BTC" },
    latestAssistantState: { current_flow: "read_bot", bot_id: 71, symbol: "AAPL" },
  });
  assert.equal(noBot.bot_id, null);
  assert.equal(noBot.symbol, "BTC");
});

test("the selected reflection week outranks a stale chat week", () => {
  const current = resolveFinnSubmissionContext({
    pathname: "/report",
    livePageContext: { page: "/report", reflection_week: "2026-11-09" },
    latestAssistantState: { current_flow: "read_review_history", reflection_week: "2026-11-16" },
  });
  assert.equal(current.reflection_week, "2026-11-09");
  const elsewhere = resolveFinnSubmissionContext({
    pathname: "/portfolio", livePageContext: { page: "/portfolio" },
    latestAssistantState: { current_flow: "read_review_history", reflection_week: "2026-11-09" },
  });
  assert.equal(elsewhere.reflection_week, undefined);
});

test("a selected feed card keeps its own asset on another bot page", () => {
  const submitted = resolveFinnSubmissionContext({
    pathname: "/bot",
    livePageContext: { page: "/bot", bot_id: 130, symbol: "AAPL", setup_id: 4, strategy_id: 5 },
    commandContext: { feed_item_id: "selected-card", symbol: "BTC", quote_currency: "USDT" },
    locale: "nl", query: "Bespreek mijn BTC/USDT-setup",
  });
  assert.equal(submitted.feed_item_id, "selected-card");
  assert.equal(submitted.symbol, "BTC");
  assert.equal(submitted.quote_currency, "USDT");
  assert.equal(submitted.bot_id, null);
  assert.equal(submitted.setup_id, null);
  assert.equal(submitted.strategy_id, null);
});

test("pair context follows the visible market and clears on asset switch", () => {
  const livePageContext = { page: "/asset", symbol: "BTC", quote_currency: "EUR" };
  const current = resolveFinnSubmissionContext({ pathname: "/asset", livePageContext,
    latestAssistantState: { current_flow: "analysis", symbol: "BTC", quote_currency: "USDT" } });
  assert.equal(current.quote_currency, "EUR");
  const switched = resolveFinnSubmissionContext({ pathname: "/asset", livePageContext,
    chatAssetOverride: "ETH" });
  assert.equal(switched.symbol, "ETH");
  assert.equal(switched.quote_currency, null);
  const otherPair = resolveFinnSubmissionContext({ pathname: "/asset", livePageContext,
    chatAssetOverride: { symbol: "BTC", quote_currency: "USDT" } });
  assert.equal(otherPair.symbol, "BTC");
  assert.equal(otherPair.quote_currency, "USDT");
});

test("automatic plan review uses the clicked plan over an older chat asset", () => {
  const question = "Beoordeel dit volledige plan: BTC/EUR Paper handmatig €10.";
  const submitted = resolveFinnSubmissionContext({
    pathname: "/setup",
    livePageContext: { page: "/setup", symbol: "AAPL", quote_currency: "USD" },
    commandContext: { symbol: "BTC", quote_currency: "EUR", setup_id: 73 },
    chatAssetOverride: "AAPL",
    query: question, originalCommandQuery: question, autoSubmitCommand: true,
  });
  assert.equal(submitted.symbol, "BTC");
  assert.equal(submitted.quote_currency, "EUR");
  assert.equal(submitted.setup_id, 73);
});

test("explicit bot review button keeps its named target instead of the open bot", () => {
  const submitted = resolveFinnSubmissionContext({
    pathname: "/bot",
    livePageContext: { page: "/bot", bot_id: 132, symbol: "BTC", strategy_id: 22 },
    commandContext: {
      bot_id: 71, bot_name: "AAPL Paper", symbol: "AAPL", strategy_id: 23,
      finn_subject_type: "bot",
    },
    query: "Beoordeel bot AAPL Paper en leg de risico's uit.",
    originalCommandQuery: "Beoordeel bot AAPL Paper en leg de risico's uit.",
    autoSubmitCommand: true,
    locale: "nl",
  });
  assert.equal(submitted.bot_id, 71);
  assert.equal(submitted.symbol, "AAPL");
  assert.equal(submitted.strategy_id, 23);

  const unrelated = resolveFinnSubmissionContext({
    pathname: "/bot",
    livePageContext: { page: "/bot", bot_id: 132, symbol: "BTC" },
    commandContext: {
      bot_id: 71, bot_name: "AAPL Paper", symbol: "AAPL", finn_subject_type: "bot",
    },
    query: "Welke bot heb ik hier open?",
  });
  assert.equal(unrelated.bot_id, 132);
  assert.equal(unrelated.symbol, "BTC");

  const edited = resolveFinnSubmissionContext({
    pathname: "/bot",
    livePageContext: { page: "/bot", bot_id: 132, symbol: "BTC" },
    commandContext: {
      bot_id: 71, bot_name: "AAPL Paper", symbol: "AAPL", finn_subject_type: "bot",
    },
    originalCommandQuery: "Beoordeel bot AAPL Paper en leg de risico's uit.",
    query: "Niet bot AAPL Paper; beoordeel deze bot op de pagina.",
    autoSubmitCommand: true,
  });
  assert.equal(edited.bot_id, 132);
  assert.equal(edited.symbol, "BTC");
});

test("direct /bot route never falls back to BTC when no user-scoped symbol is resolved", () => {
  assert.equal(normalizeScopedAssetSymbol(" btc "), "BTC");
  assert.equal(
    resolveFinnContextSymbol({ urlSymbol: "", activeSetupSymbol: undefined, selectedAsset: null }),
    null,
  );
});
