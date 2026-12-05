export function analysisNeedsAdviceRefresh(review) {
  if (review?.analysis_status !== 'ready' || !review?.finn_advice_outcome) return false;
  const observations = review.analysis_json?.observations;
  return !Array.isArray(observations) || !observations.some((item) =>
    Array.isArray(item?.evidence_ids) && item.evidence_ids.includes('finn_advice:choice'));
}
