export function normalizeScopedAssetSymbol(value) {
  const normalized = String(value || "").trim().toUpperCase();
  return /^[A-Z0-9._:-]{1,20}$/.test(normalized) ? normalized : null;
}

export function feedHeaderInstrument(symbol, quoteCurrency) {
  const base = normalizeScopedAssetSymbol(symbol) || "BTC";
  const quote = String(quoteCurrency || "").trim().toUpperCase();
  return /^(EUR|USDT)$/.test(quote) ? `${base}/${quote}` : base;
}

export function finnInstrumentOptions(watchlist = [], current = null) {
  const options = [];
  const seen = new Set();
  for (const item of [current, ...watchlist]) {
    const symbol = normalizeScopedAssetSymbol(item?.symbol);
    if (!symbol) continue;
    const quote = String(item?.quote_currency || "").trim().toUpperCase();
    const assetClass = String(item?.asset_class || watchlist.find((row) =>
      normalizeScopedAssetSymbol(row?.symbol) === symbol && row?.asset_class)?.asset_class || "")
      .trim().toLowerCase();
    // Stock and ETF watchlist rows are assets, even if an upstream context
    // carries a crypto quote from the previously selected instrument.
    const quote_currency = assetClass && assetClass !== "crypto"
      ? null : /^(EUR|USDT)$/.test(quote) ? quote : null;
    // A base crypto symbol is not a tradable instrument. The current page may
    // provide a base symbol, but only an explicit pair belongs in this list.
    if (!quote_currency && (item === current || !assetClass || assetClass === "crypto")) continue;
    const key = feedHeaderInstrument(symbol, quote_currency);
    if (seen.has(key)) continue;
    seen.add(key);
    options.push({ key, symbol, quote_currency });
  }
  return options;
}

export function finnSelectedInstrument(options = [], current = null) {
  const symbol = normalizeScopedAssetSymbol(current?.symbol);
  const key = feedHeaderInstrument(symbol, current?.quote_currency);
  return options.find((item) => item.key === key)
    || options.find((item) => item.symbol === symbol)
    || null;
}

export function finnPageInstrumentKey(pathname, context) {
  return `${pathname}:${feedHeaderInstrument(context?.symbol, context?.quote_currency)}`;
}

export function resolveScopedAssetStatus({
  isPublicAuthRoute = false,
  sessionChecked = false,
  isAuthenticated = false,
  preferencesHydrated = false,
  selectedAsset = null,
} = {}) {
  if (isPublicAuthRoute) return selectedAsset ? "resolved" : "unconfigured";
  if (!sessionChecked) return "loading";
  // A user-scoped URL or workspace selection is already a valid FINN context.
  // Preference hydration may continue in the background without blocking it.
  if (selectedAsset) return "resolved";
  if (isAuthenticated && !preferencesHydrated) return "loading";
  return "unconfigured";
}

export function resolveFinnContextSymbol({
  urlSymbol = null,
  activeSetupSymbol = null,
  selectedAsset = null,
} = {}) {
  return (
    normalizeScopedAssetSymbol(urlSymbol) ||
    normalizeScopedAssetSymbol(activeSetupSymbol) ||
    normalizeScopedAssetSymbol(selectedAsset) ||
    null
  );
}

export function resolveFinnBotContextSymbol({ bot = null, routeSymbol = null, selectedAsset = null } = {}) {
  const botSymbol = bot?.strategy?.setup?.symbol || bot?.symbol || bot?.strategy?.symbol;
  return resolveFinnContextSymbol({
    urlSymbol: botSymbol || routeSymbol,
    activeSetupSymbol: bot?.strategy?.setup?.symbol,
    selectedAsset,
  });
}

export function resolveFinnBotPageContext({ search = "", activeBot = null, selectedAsset = null } = {}) {
  const params = new URLSearchParams(search);
  const requestedBotId = Number(params.get("bot_id"));
  const routeBotId = Number.isSafeInteger(requestedBotId) && requestedBotId > 0 ? requestedBotId : null;
  const selectedBot = routeBotId && Number(activeBot?.id || activeBot?.bot_id) !== routeBotId
    ? null : activeBot;
  const botId = routeBotId || Number(selectedBot?.id || selectedBot?.bot_id) || null;
  return {
    botId,
    bot: selectedBot,
    symbol: resolveFinnBotContextSymbol({
      bot: selectedBot,
      routeSymbol: normalizeScopedAssetSymbol(params.get("symbol") || params.get("asset")),
      selectedAsset,
    }),
  };
}

export function resolveFinnSubmissionContext({
  pathname,
  livePageContext,
  latestAssistantState = null,
  commandContext = {},
  chatAssetOverride = null,
  watchlist = [],
  locale,
  query = "",
  autoSubmitCommand = false,
  originalCommandQuery = "",
} = {}) {
  const base = latestAssistantState?.current_flow
    ? { ...livePageContext, ...latestAssistantState }
    : { ...livePageContext };
  const selectedCommandSymbol = autoSubmitCommand && originalCommandQuery === query
    ? normalizeScopedAssetSymbol(commandContext.symbol) : null;
  const overrideSymbol = normalizeScopedAssetSymbol(
    typeof chatAssetOverride === "string" ? chatAssetOverride : chatAssetOverride?.symbol,
  );
  const overrideQuote = typeof chatAssetOverride === "object"
    ? chatAssetOverride?.quote_currency || null : null;
  const request = {
    ...base,
    ...commandContext,
    locale,
    symbol: selectedCommandSymbol || overrideSymbol || commandContext.symbol || base.symbol,
  };
  // The visible reflection selector outranks an older conversation state.
  if (pathname === "/report") request.reflection_week = livePageContext?.reflection_week || null;
  else delete request.reflection_week;
  if (pathname === "/bot") {
    const selectedFeedSymbol = commandContext.feed_item_id
      ? normalizeScopedAssetSymbol(commandContext.symbol) : null;
    const explicitBotId = Number(commandContext.bot_id);
    const explicitBotName = String(commandContext.bot_name || "").trim();
    const explicitBotAction = autoSubmitCommand
      && originalCommandQuery === query
      && commandContext.finn_subject_type === "bot"
      && Number.isSafeInteger(explicitBotId) && explicitBotId > 0
      && explicitBotName && String(query).toLocaleLowerCase().includes(explicitBotName.toLocaleLowerCase());
    // A named bot action from a clicked card keeps its explicit target. For
    // ordinary chat, the visible URL outranks old flow and asset selection.
    const focused = explicitBotAction ? commandContext : livePageContext;
    request.bot_id = focused.bot_id || null;
    request.symbol = selectedFeedSymbol || focused.symbol || null;
    request.quote_currency = selectedFeedSymbol ? commandContext.quote_currency || null
      : focused.quote_currency || null;
    request.setup_id = selectedFeedSymbol ? null : focused.setup_id || null;
    request.strategy_id = selectedFeedSymbol ? null : focused.strategy_id || null;
    if (selectedFeedSymbol) request.bot_id = null;
  }
  request.quote_currency = commandContext.quote_currency || (overrideSymbol ? overrideQuote : null) || (
    overrideSymbol && overrideSymbol !== livePageContext?.symbol ? null :
    String(request.symbol || "").toUpperCase() === String(livePageContext?.symbol || "").toUpperCase()
      ? livePageContext?.quote_currency || null : null
  );
  if (!request.quote_currency && request.symbol && !request.bot_id && !request.setup_id && !request.strategy_id) {
    const selectedPair = finnSelectedInstrument(
      finnInstrumentOptions(watchlist, { symbol: request.symbol }),
      { symbol: request.symbol },
    );
    request.quote_currency = selectedPair?.quote_currency || null;
  }
  return request;
}

export function shouldBlockFinnSubmission({
  isAuthenticated = false,
  assetStatus = "unconfigured",
} = {}) {
  return Boolean(isAuthenticated && assetStatus === "loading");
}
