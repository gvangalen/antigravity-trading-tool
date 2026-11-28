import { normalizeDcaWeekday } from "./dcaWeekday.mjs";

export function initialSetupFormState(setup = null) {
  return {
    name: setup?.name ?? "",
    description: setup?.description ?? "",
    symbol: setup?.symbol ?? "BTC",
    quoteCurrency: setup?.quote_currency ?? "",
    setupType: setup?.setup_type ?? "dca",
    timeframe: setup?.timeframe ?? "1W",
    dcaFrequency: setup?.dca_frequency ?? "weekly",
    dcaTriggerMode: setup?.dca_trigger_mode ?? "calendar",
    dcaDay: setup?.dca_trigger_mode === "benchmark"
      ? null
      : (normalizeDcaWeekday(setup?.dca_day) ?? "monday"),
    dcaMonthDay: setup?.dca_month_day ?? 1,
  };
}
