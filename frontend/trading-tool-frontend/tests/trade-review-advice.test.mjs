import assert from 'node:assert/strict';
import test from 'node:test';
import { analysisNeedsAdviceRefresh } from '../lib/report/tradeReviewAdvice.mjs';

const ready = { analysis_status: 'ready', analysis_json: {
  format_version: 5, observations: [{ evidence_ids: ['fill:1'] }],
} };

test('a linked choice refreshes an older ready analysis only when its citation is missing', () => {
  const linked = { ...ready, finn_advice_outcome: { choice: 'consider', trading_pair: 'BTC/EUR' } };
  assert.equal(analysisNeedsAdviceRefresh(linked), true);
  assert.equal(analysisNeedsAdviceRefresh({ ...linked, analysis_json: {
    ...ready.analysis_json, observations: [{ evidence_ids: ['fill:1', 'finn_advice:choice'] }],
  } }), false);
  assert.equal(analysisNeedsAdviceRefresh({ ...linked, analysis_status: 'running' }), false);
  assert.equal(analysisNeedsAdviceRefresh(ready), false);
});
