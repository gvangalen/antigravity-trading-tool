export function coachFeedDetailsHref(item = {}) {
  if (item.event_type === "trade_review_ready" && /^[1-9]\d*$/.test(String(item.subject_id || ""))) {
    return `/report?trade_review_id=${encodeURIComponent(item.subject_id)}#finn-trades-title`;
  }
  if (item.subject_type === "portfolio") return "/portfolio";
  if (item.subject_type === "report") {
    return `/report?type=${encodeURIComponent(item.evidence?.report_type || "daily")}&date=${encodeURIComponent(item.evidence?.report_date || "")}`;
  }
  if (item.subject_type === "reflection") {
    return `/report?reflection_week=${encodeURIComponent(item.evidence?.week_start || "")}#finn-trades-title`;
  }
  if (item.subject_type === "setup") {
    return `/setup?symbol=${encodeURIComponent(item.symbol || "")}&setup_id=${encodeURIComponent(item.subject_id || "")}`;
  }
  if (item.subject_type === "bot") {
    const base = `/bot?symbol=${encodeURIComponent(item.symbol || "")}&bot_id=${encodeURIComponent(item.subject_id || "")}`;
    return item.event_type === "data_blocked" &&
      Object.values(item.evidence?.missing_indicators || {}).some((names) => Array.isArray(names) && names.length)
      ? `${base}&focus=trade` : base;
  }
  if (item.subject_type === "proposal") {
    const operation = String(item.evidence?.operation_type || "");
    const target = String(item.evidence?.target_type || "");
    if (operation.endsWith("_profile")) return "/profile";
    if ((target === "bot" || target === "setup" || target === "strategy") &&
        /^[1-9]\d*$/.test(String(item.evidence?.target_id || ""))) {
      const symbol = String(item.symbol || "").trim().toUpperCase();
      const query = symbol && /^[A-Z0-9._:-]{1,20}$/.test(symbol)
        ? `symbol=${encodeURIComponent(symbol)}&` : "";
      return `/${target}?${query}${target}_id=${encodeURIComponent(item.evidence.target_id)}`;
    }
  }
  const pair = String(item.evidence?.trading_pair || "").toUpperCase();
  const symbol = String(item.symbol || "").trim().toUpperCase()
    || pair.split("/")[0];
  if (!/^[A-Z0-9._:-]{1,20}$/.test(symbol)) return "/asset";
  const quote = pair.startsWith(`${symbol}/`)
    ? pair.split("/")[1] : null;
  const base = `/asset?symbol=${encodeURIComponent(symbol)}`;
  return item.evidence?.market_id && /^[A-Z]{2,12}$/.test(quote || "")
    ? `${base}&variant=v3&tab=market&quote=${encodeURIComponent(quote)}` : base;
}
