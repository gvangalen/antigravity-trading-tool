"use client";

import "rc-slider/assets/index.css";
import Slider from "rc-slider";

import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react";
import { Settings, Save, Rocket, Target } from "lucide-react";

import { saveNewSetup, updateSetup } from "@/lib/api/setups";
import { fetchTradingMarkets } from "@/lib/api/assets";
import { useModal } from "@/components/modal/ModalProvider";
import { useTranslation } from "@/app/providers/I18nProvider";
import { useAsset } from "@/app/providers/AssetProvider";
import { normalizeSetupSaveResponse } from "@/lib/setup/activeSetup";
import { initialSetupFormState } from "@/lib/setup/setupFormState.mjs";
import { editedCustomScorePayload, hasSetupScoreConditions, marketConditionChoiceFromSetup, marketConditionPayload, mayKeepUnfilteredTrade, setupScoreOriginKey } from "@/lib/setup/scoreConditions.mjs";
import MarketConditionPicker from "@/components/setup/MarketConditionPicker";

const SetupForm = forwardRef(function SetupForm({ onSaved, mode = "new", initialData = null }, ref) {
  const isEdit = mode === "edit";
  const legacyUnfilteredTrade = mayKeepUnfilteredTrade(isEdit, initialData);
  const { t } = useTranslation();
  const copy = t?.setups?.form || {};
  const { showSnackbar } = useModal();
  const { selectedAsset, availableAssets } = useAsset();
  const formRef = useRef(null);

  // ----------------------------------------------------
  // SCORE MEANING
  // ----------------------------------------------------
  const scoreLabel = (v) => {
    const options = t?.setups?.marketConditions?.options || {};
    if (v <= 25) return options.heavy_pressure?.title;
    if (v <= 45) return options.pressure?.title;
    if (v <= 60) return options.no_direction?.title;
    if (v <= 75) return options.gaining_strength?.title;
    return options.strong?.title;
  };

  const rangeText = (min, max) => `${scoreLabel(min)} → ${scoreLabel(max)}`;

  // ----------------------------------------------------
  // STATE
  // ----------------------------------------------------
  // The selected plan must be correct on the first paint. Loading it only in
  // an effect briefly showed the default Monday for existing Friday plans.
  const [formData, setFormData] = useState(() =>
    initialSetupFormState(isEdit ? initialData : null)
  );
  const [benchmarkScore, setBenchmarkScore] = useState(() => [
    isEdit ? initialData?.min_benchmark_score ?? 46 : 46,
    isEdit ? initialData?.max_benchmark_score ?? 60 : 60,
  ]);
  const [conditionChoice, setConditionChoice] = useState(() =>
    isEdit ? marketConditionChoiceFromSetup(initialData) : "off"
  );
  const [scoreConditionsTouched, setScoreConditionsTouched] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [marketChoices, setMarketChoices] = useState([]);
  const [marketChoiceStatus, setMarketChoiceStatus] = useState(isEdit ? "ready" : "loading");

  useEffect(() => {
    if (!legacyUnfilteredTrade && formData.setupType === "trade" && conditionChoice === "off") {
      setConditionChoice(null);
    }
  }, [conditionChoice, formData.setupType, legacyUnfilteredTrade]);

  useEffect(() => {
    if (isEdit) return;
    const normalized = String(selectedAsset || "").trim().toUpperCase();
    if (!normalized) return;
    setFormData((current) => {
      if (current.symbol === normalized) return current;
      return {
        ...current,
        symbol: normalized,
        quoteCurrency: "",
      };
    });
  }, [isEdit, selectedAsset]);

  // ----------------------------------------------------
  // LOAD FOR EDIT
  // ----------------------------------------------------
  useEffect(() => {
    if (!initialData) return;

    setFormData(initialSetupFormState(initialData));
    setConditionChoice(marketConditionChoiceFromSetup(initialData));
    setScoreConditionsTouched(false);
    setBenchmarkScore([
      initialData.min_benchmark_score ?? 46,
      initialData.max_benchmark_score ?? 60,
    ]);
  }, [initialData]);

  useEffect(() => {
    if (isEdit || !formData.symbol) return;
    let cancelled = false;
    setMarketChoiceStatus("loading");
    setMarketChoices([]);
    fetchTradingMarkets(formData.symbol).then((result) => {
      if (cancelled) return;
      if (!Array.isArray(result) && result?.asset_class !== "crypto") {
        setMarketChoiceStatus("not_crypto");
        return;
      }
      const available = (Array.isArray(result) ? result : (Array.isArray(result?.markets) ? result.markets : []))
        .filter((choice) => choice?.status === "available" && choice?.quote_currency);
      setMarketChoices(available);
      setMarketChoiceStatus(available.length ? "ready" : "unavailable");
      setFormData((current) => ({
        ...current,
        quoteCurrency: available.some((choice) => choice.quote_currency === current.quoteCurrency)
          ? current.quoteCurrency : "",
      }));
    }).catch((error) => {
      if (cancelled) return;
      setMarketChoiceStatus(error?.status === 404 ? "not_crypto" : "error");
    });
    return () => { cancelled = true; };
  }, [formData.symbol, isEdit]);

  // ----------------------------------------------------
  // HANDLERS
  // ----------------------------------------------------
  const handleChange = (e) => {
    const { name, value } = e.target;
    setFormData((p) => ({
      ...p,
      [name]: name === "dcaMonthDay" ? Number(value) : value,
      ...(name === "symbol" ? { quoteCurrency: "" } : {}),
    }));
  };

  const isDca = formData.setupType === "dca";
  const isTrade = formData.setupType === "trade";
  const updateScoreRange = (next) => {
    if (Number(next[0]) !== Number(benchmarkScore[0]) || Number(next[1]) !== Number(benchmarkScore[1])) {
      setScoreConditionsTouched(true);
    }
    setBenchmarkScore(next);
  };
  const assetOptions = Array.from(new Set([
    ...(availableAssets || []),
    selectedAsset,
    initialData?.symbol,
    formData.symbol,
  ].map((value) => String(value || "").trim().toUpperCase()).filter(Boolean)));

  // ----------------------------------------------------
  // SUBMIT
  // ----------------------------------------------------
  const submitForm = useCallback(async () => {
    if (loading) {
      return { ok: false, reason: "busy" };
    }

    if (formRef.current && !formRef.current.reportValidity()) {
      return { ok: false, reason: "validation" };
    }
    if (!isEdit && marketChoiceStatus !== "not_crypto" &&
        (marketChoiceStatus !== "ready" || !formData.quoteCurrency)) {
      setSubmitError(copy.tradingMarketRequired);
      return { ok: false, reason: "trading_market_required" };
    }
    if (!conditionChoice || (formData.setupType === "trade" && conditionChoice === "off" && !legacyUnfilteredTrade)) {
      setSubmitError(t?.setups?.marketConditions?.required || "Choose a market condition.");
      return { ok: false, reason: "market_condition_required" };
    }

    setSubmitError("");
    setLoading(true);

    const payload = {
      name: formData.name?.trim(),
      description: formData.description?.trim() || null,
      symbol: formData.symbol,
      ...(!isEdit && formData.quoteCurrency ? { quote_currency: formData.quoteCurrency } : {}),
      setup_type: formData.setupType,
      timeframe: formData.timeframe,

      ...(isDca && {
        dca_frequency: formData.dcaFrequency,
        dca_day: formData.dcaTriggerMode === "calendar" && formData.dcaFrequency === "weekly" ? formData.dcaDay : null,
        dca_month_day:
          formData.dcaTriggerMode === "calendar" && formData.dcaFrequency === "monthly"
            ? Number(formData.dcaMonthDay || 1)
            : null,
      }),

      ...(isTrade && {
        dca_frequency: null,
        dca_day: null,
        dca_month_day: null,
      }),

      ...(conditionChoice === "custom" && isEdit && marketConditionChoiceFromSetup(initialData) === "custom"
        ? editedCustomScorePayload(initialData, benchmarkScore)
        : marketConditionPayload(conditionChoice, {
            min_benchmark_score: benchmarkScore[0], max_benchmark_score: benchmarkScore[1],
          })),
    };

    try {
      let savedSetup = null;
      if (isEdit) {
        savedSetup = await updateSetup(initialData.id, payload);
        showSnackbar(copy.updatedSuccess, "success");
      } else {
        savedSetup = await saveNewSetup(payload);
        showSnackbar(copy.savedSuccess, "success");
        setFormData({
          ...initialSetupFormState(),
          symbol: selectedAsset || "BTC",
        });
        setBenchmarkScore([46, 60]);
        setConditionChoice("off");
        setScoreConditionsTouched(false);
      }

      const normalizedSetup = normalizeSetupSaveResponse(savedSetup);
      onSaved?.(normalizedSetup);
      return { ok: true, data: normalizedSetup };
    } catch (err) {
      console.error(err);
      setSubmitError(copy.saveFailed);
      showSnackbar(copy.saveFailed, "danger");
      return { ok: false, reason: "api", error: err };
    } finally {
      setLoading(false);
    }
  }, [
    copy.saveFailed,
    copy.savedSuccess,
    copy.updatedSuccess,
    formData,
    isDca,
    isEdit,
    legacyUnfilteredTrade,
    isTrade,
    loading,
    benchmarkScore,
    onSaved,
    selectedAsset,
    showSnackbar,
    conditionChoice,
    scoreConditionsTouched,
    marketChoiceStatus,
    t?.setups?.marketConditions?.required,
  ]);

  useImperativeHandle(ref, () => ({
    submit: submitForm,
    isSubmitting: () => loading,
  }), [loading, submitForm]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    await submitForm();
  };

  // ----------------------------------------------------
  // STYLES
  // ----------------------------------------------------
  const fieldClass =
    "p-4 rounded-2xl bg-card border-2 border-slate-100 w-full text-sm font-bold text-foreground outline-none focus:border-blue-600 transition-all";

  const sectionClass =
    "rounded-3xl p-8 bg-gradient-to-br from-white to-slate-50/50 border-2 border-slate-100 space-y-8";

  const sectionTitle = (icon, text) => (
    <h3 className="flex items-center gap-2 font-semibold text-[1.05rem]">
      {icon}
      {text}
    </h3>
  );

  const scoreBlock = (title, score, setScore, description) => (
    <div className="bg-blue-50/30 border-2 border-blue-600/10 rounded-3xl p-8 space-y-8 transition-all hover:bg-blue-50/50">
      <div className="flex justify-between items-end">
        <div>
          <div className="text-[10px] font-black text-blue-600 uppercase tracking-widest mb-1.5">{title}</div>
          <div className="text-sm font-black text-foreground tracking-tight">{description}</div>
        </div>
        <div className="text-[11px] font-black text-blue-600 bg-card px-4 py-2 rounded-xl border-2 border-blue-600/20 font-mono shadow-sm">
          [ {score[0].toString().padStart(2, '0')} — {score[1].toString().padStart(2, '0')} ]
        </div>
      </div>

      <div className="relative py-6 px-2">
        {/* 🧼 CLEAN SLATE RAIL */}
        <div className="absolute inset-x-2 top-1/2 -translate-y-1/2 h-2.5 rounded-full bg-blue-100/50 border border-blue-200/50 overflow-hidden">
           {/* Digital ticks */}
           <div className="absolute inset-0 flex justify-between px-0">
             {[0, 25, 50, 75, 100].map(tick => (
               <div key={tick} className="w-[1px] h-full bg-blue-200/50" />
             ))}
           </div>
        </div>
        
        <Slider 
          range 
          min={0} 
          max={100} 
          value={score} 
          onChange={(value) => {
            setScore(value);
            setScoreConditionsTouched(true);
          }}
          trackStyle={[{ backgroundColor: '#2563eb', height: 10, borderRadius: 5, border: '2px solid #1e40af', top: '51%' }]}
          handleStyle={[
            { borderColor: '#1e40af', height: 26, width: 26, marginTop: -9, backgroundColor: '#fff', boxShadow: '0 8px 16px rgba(30, 64, 175, 0.2)', borderWidth: 4, opacity: 1 },
            { borderColor: '#1e40af', height: 26, width: 26, marginTop: -9, backgroundColor: '#fff', boxShadow: '0 8px 16px rgba(30, 64, 175, 0.2)', borderWidth: 4, opacity: 1 }
          ]}
          railStyle={{ backgroundColor: 'transparent', height: 10 }}
        />
      </div>

      <div className="flex items-center gap-3 pt-6 border-t-2 border-slate-100">
        <div className="px-2 py-1 rounded bg-blue-600 text-[9px] font-black text-white uppercase tracking-widest shadow-sm">{copy.phaseResponse}</div>
        <div className="text-[12px] font-black text-slate-700 tracking-tight italic leading-none">
          {rangeText(score[0], score[1])}
        </div>
      </div>
    </div>
  );

  // ----------------------------------------------------
  // RENDER
  // ----------------------------------------------------
  return (
    <form ref={formRef} onSubmit={handleSubmit} className="space-y-8">
      {/* BASIS */}
      <div className={sectionClass}>
        {sectionTitle(<Settings size={18} />, copy.basicsTitle)}

        <input
          name="name"
          placeholder={copy.namePlaceholder}
          value={formData.name}
          onChange={handleChange}
          className={fieldClass}
          required
        />

        <div className="space-y-1.5">
          <label htmlFor="setup-description" className="text-[10px] font-black uppercase text-[var(--text-light)] ml-1">
            {copy.descriptionLabel}
          </label>
          <textarea
            id="setup-description"
            name="description"
            value={formData.description}
            onChange={handleChange}
            maxLength={1000}
            rows={4}
            placeholder={copy.descriptionPlaceholder}
            className={fieldClass}
          />
          <p className="text-xs text-[var(--text-soft)]">{copy.descriptionHelp}</p>
        </div>

        {/* 🧬 BLUEPRINT TYPE SELECTOR */}
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <button
            type="button"
            onClick={() => {
              setFormData(p => ({ ...p, setupType: 'dca' }));
              if (!conditionChoice) setConditionChoice("off");
            }}
            className={`
              flex items-start gap-4 p-5 rounded-2xl border-2 transition-all text-left
              ${formData.setupType === 'dca' 
                ? 'bg-blue-50 border-blue-600 ring-4 ring-blue-600/5' 
                : 'bg-white border-slate-100 hover:border-blue-200'}
            `}
          >
            <div className={`p-3 rounded-xl ${formData.setupType === 'dca' ? 'bg-blue-600 text-white' : 'bg-slate-50 text-slate-400'}`}>
               <Rocket size={22} />
            </div>
            <div>
               <p className="font-black text-sm uppercase tracking-tight text-slate-900">{copy.dcaBlueprintTitle}</p>
               <p className="text-[11px] font-medium text-muted mt-1 leading-relaxed">{copy.dcaBlueprintBody}</p>
            </div>
          </button>

          <button
            type="button"
            onClick={() => setFormData(p => ({ ...p, setupType: 'trade' }))}
            className={`
              flex items-start gap-4 p-5 rounded-2xl border-2 transition-all text-left
              ${formData.setupType === 'trade' 
                ? 'bg-blue-50 border-blue-600 ring-4 ring-blue-600/5' 
                : 'bg-white border-slate-100 hover:border-blue-200'}
            `}
          >
            <div className={`p-3 rounded-xl ${formData.setupType === 'trade' ? 'bg-blue-600 text-white' : 'bg-slate-50 text-slate-400'}`}>
               <Target size={22} />
            </div>
            <div>
               <p className="font-black text-sm uppercase tracking-tight text-slate-900">{copy.tradeBlueprintTitle}</p>
               <p className="text-[11px] font-medium text-muted mt-1 leading-relaxed">{copy.tradeBlueprintBody}</p>
            </div>
          </button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mt-2">
          <div className="space-y-1.5 flex-1">
            <label className="text-[10px] font-black uppercase text-[var(--text-light)] ml-1">{copy.assetSymbolLabel}</label>
            <select
              name="symbol"
              value={formData.symbol}
              onChange={handleChange}
              disabled={isEdit && Boolean(initialData?.market_id)}
              className={fieldClass}
            >
              {assetOptions.map((symbol) => (
                <option key={symbol} value={symbol}>
                  {symbol === "BTC" ? copy.assetBtc : symbol === "ETH" ? copy.assetEth : symbol === "SOL" ? copy.assetSol : symbol}
                </option>
              ))}
            </select>
            {isEdit && initialData?.market_id && initialData?.quote_currency ? (
              <p className="ml-1 text-sm font-semibold text-slate-600">
                {formData.symbol}/{initialData.quote_currency}
              </p>
            ) : null}
          </div>

          {!isEdit && marketChoiceStatus !== "not_crypto" ? (
            <div className="space-y-1.5 flex-1">
              <label className="text-[10px] font-black uppercase text-[var(--text-light)] ml-1">
                {copy.tradingMarketLabel}
              </label>
              <select name="quoteCurrency" value={formData.quoteCurrency}
                onChange={handleChange} className={fieldClass}
                disabled={marketChoiceStatus !== "ready"} required>
                <option value="">{copy.tradingMarketChoose}</option>
                {marketChoices.map((choice) => (
                  <option key={choice.pair} value={choice.quote_currency}>{choice.pair}</option>
                ))}
              </select>
              {marketChoiceStatus === "loading" ? <p className="ml-1 text-xs text-slate-500">{copy.tradingMarketLoading}</p> : null}
              {["error", "unavailable"].includes(marketChoiceStatus) ?
                <p className="ml-1 text-xs text-amber-700">{copy.tradingMarketUnavailable}</p> : null}
            </div>
          ) : null}

          <div className="space-y-1.5 flex-1">
            <label className="text-[10px] font-black uppercase text-[var(--text-light)] ml-1">{copy.timeframeLabel}</label>
            <select
              name="timeframe"
              value={formData.timeframe}
              onChange={handleChange}
              className={fieldClass}
            >
              <option value="1D">{copy.timeframe1d}</option>
              <option value="4H">{copy.timeframe4h}</option>
              <option value="1W">{copy.timeframe1w}</option>
            </select>
            {isEdit && <p className="text-xs text-[var(--text-soft)]">{copy.timeframeEditHelp}</p>}
          </div>
        </div>

        {/* DCA planning */}
        {isDca && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <select
              name="dcaFrequency"
              value={formData.dcaFrequency}
              onChange={handleChange}
              className={fieldClass}
            >
              <option value="daily">{copy.frequencyDaily}</option>
              <option value="weekly">{copy.frequencyWeekly}</option>
              <option value="monthly">{copy.frequencyMonthly}</option>
            </select>

            {formData.dcaTriggerMode === "benchmark" && (
              <p className="md:col-span-2 text-sm text-[var(--text-soft)]">{copy.benchmarkNoFixedDay}</p>
            )}

            {formData.dcaTriggerMode === "calendar" && formData.dcaFrequency === "weekly" && (
              <select
                name="dcaDay"
                value={formData.dcaDay}
                onChange={handleChange}
                className={fieldClass}
                required
              >
                <option value="" disabled>—</option>
                <option value="monday">{copy.dayMonday}</option>
                <option value="tuesday">{copy.dayTuesday}</option>
                <option value="wednesday">{copy.dayWednesday}</option>
                <option value="thursday">{copy.dayThursday}</option>
                <option value="friday">{copy.dayFriday}</option>
                <option value="saturday">{copy.daySaturday}</option>
                <option value="sunday">{copy.daySunday}</option>
              </select>
            )}

            {formData.dcaTriggerMode === "calendar" && formData.dcaFrequency === "monthly" && (
              <input
                type="number"
                name="dcaMonthDay"
                min={1}
                max={28}
                value={formData.dcaMonthDay}
                onChange={handleChange}
                className={fieldClass}
                placeholder={copy.monthDayPlaceholder}
              />
            )}
          </div>
        )}

        {/* Trade info */}
        {isTrade && (
          <div className="text-sm text-[var(--text-soft)]">
            {copy.tradeHint}
          </div>
        )}
      </div>

      {/* SCORES */}
      <div className="rounded-3xl border border-slate-200 bg-white p-6 sm:p-8">
        <MarketConditionPicker choice={conditionChoice} onChange={setConditionChoice} copy={t?.setups?.marketConditions} symbol={formData.symbol || selectedAsset || initialData?.symbol} disabled={loading} existingLimits={isEdit && hasSetupScoreConditions(initialData)} previousChoice={isEdit ? marketConditionChoiceFromSetup(initialData) : null} allowOff={isDca || legacyUnfilteredTrade} isDca={isDca}>
          <div className="space-y-5">
            <p className="text-xs text-[var(--text-soft)]">{copy[setupScoreOriginKey(isEdit, initialData, scoreConditionsTouched)]}</p>
            {scoreBlock(copy.benchmarkTitle || "Jouw benchmarkscore", benchmarkScore, updateScoreRange, copy.benchmarkDescription || "Het gewogen gemiddelde van Markt, Macro en Technisch.")}
          </div>
        </MarketConditionPicker>
      </div>

      {/* SAVE */}
      {submitError ? (
        <div className="rounded-2xl border border-red-200 bg-red-50 px-4 py-3 text-sm font-semibold text-red-700">
          {submitError}
        </div>
      ) : null}

      <button
        type="submit"
        disabled={loading}
        className="w-full flex items-center justify-center gap-3 bg-blue-600 hover:bg-blue-700 text-white px-8 py-5 rounded-2xl text-[12px] font-black uppercase tracking-widest transition-all active:scale-95 border-b-4 border-blue-800 active:border-b-0 disabled:cursor-not-allowed disabled:opacity-70"
      >
        <Save size={20} />
        {loading ? copy.savingButton : copy.saveButton}
      </button>
    </form>
  );
});

export default SetupForm;
