"use client";

import { useEffect } from "react";
import { CheckCircle2, ArrowRight, LayoutDashboard, FileText, Sparkles } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useTranslation } from "@/app/providers/I18nProvider";
import { useOnboarding } from "@/hooks/useOnboarding";
import { useAuth } from "@/components/auth/AuthProvider";
import { trackAssistantEvent } from "@/lib/api/assistantAnalytics";
import { onboardingCompletionDescription } from "@/lib/onboardingCompletionCopy";
import {
  createFinnOnboardingProfileHandoff,
  withFinnOnboardingProfileHandoff,
} from "@/lib/finnOnboardingProfileHandoff.mjs";

export default function OnboardingCompletePage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { t } = useTranslation();
  const { user } = useAuth();
  const { activeAsset, finish, saving, error, status } = useOnboarding();

  useEffect(() => {
    trackAssistantEvent({
      event_name: "screen_view",
      page: "/onboarding/complete",
      surface: "web",
      flow_type: "onboarding_complete",
    });
  }, []);

  const handleOpenFinn = async () => {
    trackAssistantEvent({
      event_name: "onboarding_complete_continue_clicked",
      page: "/onboarding/complete",
      surface: "web",
      flow_type: "first_session",
      action_type: "open_finn_shell",
    });

    if (await finish()) {
      const completedSymbol = String(searchParams.get("symbol") || activeAsset || "").trim().toUpperCase();
      const destination = completedSymbol ? `/dashboard?symbol=${encodeURIComponent(completedSymbol)}` : "/dashboard";
      let token = null;
      try {
        if (user?.id != null && typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
          token = createFinnOnboardingProfileHandoff(
            window.sessionStorage, user.id, crypto.randomUUID(),
          );
        }
      } catch {
        // A blocked session store must not prevent onboarding completion.
      }
      router.push(token ? withFinnOnboardingProfileHandoff(destination, token) : destination);
    }
  };

  return (
    <div className="mx-auto max-w-screen-md animate-fade-slide px-6 py-20 text-center">
      <div className="mb-6 flex justify-center">
        <CheckCircle2 size={70} className="text-green-500 drop-shadow-md" />
      </div>

      <h1 className="mb-4 text-4xl font-bold text-[var(--text-dark)]">
        {t?.traderProfile?.onboardingComplete?.title || "Gefeliciteerd, je bent klaar."}
      </h1>

      <p className="mx-auto mb-10 max-w-xl text-lg leading-relaxed text-[var(--text-light)]">
        {onboardingCompletionDescription({
          completeDescription: t?.traderProfile?.onboardingComplete?.description,
          completeDescriptionWithStrategy: t?.traderProfile?.onboardingComplete?.descriptionWithStrategy,
          completeDescriptionWithBot: t?.traderProfile?.onboardingComplete?.descriptionWithBot,
          completeDescriptionWithStrategyAndBot: t?.traderProfile?.onboardingComplete?.descriptionWithStrategyAndBot,
        }, status) ||
          "Je profiel, analyse en eerste setup zijn opgeslagen. Je kunt later een strategie en bot toevoegen."}
      </p>

      <div className="mx-auto mb-10 max-w-2xl rounded-3xl border border-blue-100 bg-blue-50 p-6 text-left shadow-sm">
        <div className="flex items-center gap-2 text-[10px] font-black uppercase tracking-[0.22em] text-blue-600">
          <Sparkles size={14} />
          {t?.traderProfile?.onboardingComplete?.finnSays || "Today with FINN"}
        </div>
        <p className="mt-3 text-sm font-semibold leading-relaxed text-slate-700">
          {t?.traderProfile?.onboardingComplete?.finnBody ||
            "Your profile, analysis and first setup are ready. Add a strategy or bot whenever you need one."}
        </p>
        <div className="mt-4 flex flex-wrap gap-2">
          <span className="inline-flex items-center gap-2 rounded-full border border-blue-200 bg-white px-3 py-1.5 text-xs font-bold text-blue-700">
            <LayoutDashboard size={12} />
            {t?.traderProfile?.onboardingComplete?.chips?.dashboard || "Analysis active"}
          </span>
          <span className="inline-flex items-center gap-2 rounded-full border border-blue-200 bg-white px-3 py-1.5 text-xs font-bold text-blue-700">
            <FileText size={12} />
            {t?.traderProfile?.onboardingComplete?.chips?.report || "Plan linked"}
          </span>
          <span className="inline-flex items-center gap-2 rounded-full border border-blue-200 bg-white px-3 py-1.5 text-xs font-bold text-blue-700">
            <Sparkles size={12} />
            {t?.traderProfile?.onboardingComplete?.chips?.askFinn || "Ask FINN"}
          </span>
        </div>
      </div>

      <button
        onClick={handleOpenFinn}
        disabled={saving}
        className="inline-flex items-center gap-2 rounded-xl bg-[var(--primary)] px-6 py-3 font-semibold text-white shadow-md transition hover:bg-[var(--primary-dark)] hover:shadow-lg disabled:opacity-60"
      >
        {saving
          ? t?.traderProfile?.onboardingComplete?.preparingDashboard || "Preparing analysis"
          : t?.traderProfile?.onboardingComplete?.openDashboard || "Ga naar Analysis"}
        <ArrowRight size={18} />
      </button>

      {error && (
        <p role="alert" className="mt-3 text-sm text-red-600">
          {t?.traderProfile?.onboardingComplete?.finishError || "Onboarding afronden mislukt. Probeer het opnieuw."}
        </p>
      )}

      <p className="mt-6 text-sm text-[var(--text-light)]">
        {t?.traderProfile?.onboardingComplete?.footer ||
          "Reflection builds automatically later from your decisions, reports and bot activity."}
      </p>
    </div>
  );
}
