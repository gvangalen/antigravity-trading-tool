'use client';

import { apiRefresh, buildAuthHeaders, fetchAuth } from '@/lib/api/auth';
import { API_BASE_URL } from '@/lib/config';

// ========================================
// FINN chat
// ========================================
export const assistantChat = (query, context = {}, history = [], sessionId = null) => {
  return fetchAuth(`/api/assistant/chat`, {
    method: 'POST',
    body: JSON.stringify({ query, context, history, session_id: sessionId }),
  });
};

export const fetchFinnV2Run = (runId) => {
  return fetchAuth(`/api/assistant/v2/runs/${encodeURIComponent(runId)}`, {
    method: 'GET',
  });
};

export const recordFinnAdviceDecision = (payload) => fetchAuth(
  '/api/assistant/v2/advice-decisions',
  { method: 'POST', body: JSON.stringify(payload) },
);

export const deleteFinnAdviceDecision = (decisionId) => fetchAuth(
  `/api/assistant/v2/advice-decisions/${encodeURIComponent(decisionId)}`,
  { method: 'DELETE' },
);

export const listPaperEligibleFinnAdvice = (marketId) => fetchAuth(
  `/api/assistant/v2/advice-decisions/paper-eligible?market_id=${encodeURIComponent(marketId)}`,
  { method: 'GET', signal: AbortSignal.timeout(8000) },
);

export const dismissFinnMemoryCandidate = (candidateId, version) => fetchAuth(
  `/api/assistant/v2/memory-candidates/${encodeURIComponent(candidateId)}/dismiss`,
  { method: 'POST', body: JSON.stringify({ version }) },
);

export const listFinnMemoryItems = (offset = 0) => fetchAuth(
  `/api/assistant/v2/memory-items?offset=${encodeURIComponent(offset)}`, { method: 'GET' },
);

export const editFinnMemoryItem = (itemId, version, text) => fetchAuth(
  `/api/assistant/v2/memory-items/${encodeURIComponent(itemId)}`,
  { method: 'PATCH', body: JSON.stringify({ version, text }) },
);

export const withdrawFinnMemoryItem = (itemId, version) => fetchAuth(
  `/api/assistant/v2/memory-items/${encodeURIComponent(itemId)}?version=${encodeURIComponent(version)}`,
  { method: 'DELETE' },
);

export const cancelFinnV2Run = (runId) => fetchAuth(
  `/api/assistant/v2/runs/${encodeURIComponent(runId)}/cancel`,
  { method: 'POST', body: JSON.stringify({}), signal: AbortSignal.timeout(8000) },
);

export const fetchFinnV2Proposal = (proposalId) => {
  const normalizedProposalId = String(proposalId || '').trim();
  if (!normalizedProposalId) {
    throw new Error('Deze FINN V2-proposal mist een server-issued proposal_id.');
  }
  return fetchAuth(`/api/assistant/v2/proposals/${encodeURIComponent(normalizedProposalId)}`, {
    method: 'GET',
    signal: AbortSignal.timeout(8000),
  });
};

export const fetchFinnManualTradePlans = () => fetchAuth(
  '/api/assistant/v2/manual-trade-plans',
  { method: 'GET', signal: AbortSignal.timeout(8000) },
);

// A V2 proposal is visible before this function is called. One explicit UI
// confirmation then uses only the V2 publish/confirm/execute contract, never
// the legacy assistant-action mutation endpoint.
export const confirmAndExecuteFinnV2Proposal = async (proposalId, expectedReviewTargetName = null) => {
  const normalizedProposalId = String(proposalId || '').trim();
  if (!normalizedProposalId) {
    throw new Error('Deze FINN V2-proposal mist een server-issued proposal_id.');
  }

  const publication = await fetchAuth(
    `/api/assistant/v2/proposals/${encodeURIComponent(normalizedProposalId)}/publish`,
    { method: 'POST', body: JSON.stringify({}) },
  );
  const idempotencyKey = `v2-ui-${normalizedProposalId}`;
  const confirmation = await fetchAuth(
    `/api/assistant/v2/proposals/${encodeURIComponent(normalizedProposalId)}/confirm`,
    {
      method: 'POST',
      body: JSON.stringify({
        idempotency_key: idempotencyKey,
        confirmation_token: publication.confirmation_token,
        expected_payload_hash: publication.payload_hash,
        expected_review_target_name: expectedReviewTargetName || undefined,
      }),
    },
  );
  const execution = await fetchAuth(
    `/api/assistant/v2/proposals/${encodeURIComponent(normalizedProposalId)}/execute`,
    {
      method: 'POST',
      body: JSON.stringify({
        idempotency_key: idempotencyKey,
        confirmation_token: publication.confirmation_token,
        expected_payload_hash: publication.payload_hash,
        expected_review_target_name: expectedReviewTargetName || undefined,
      }),
    },
  );

  return { publication, confirmation, execution };
};

export const cancelFinnV2Proposal = (proposalId) => {
  const normalizedProposalId = String(proposalId || '').trim();
  if (!normalizedProposalId) {
    throw new Error('Deze FINN V2-proposal mist een server-issued proposal_id.');
  }
  return fetchAuth(`/api/assistant/v2/proposals/${encodeURIComponent(normalizedProposalId)}/cancel`, {
    method: 'POST',
    body: JSON.stringify({}),
  });
};

export const waitForFinnV2TerminalSse = async (runId, { signal } = {}) => {
  const response = await fetch(`${API_BASE_URL}/api/assistant/v2/runs/${encodeURIComponent(runId)}/stream`, {
    method: 'GET',
    credentials: 'include',
    headers: {
      ...Object.fromEntries(buildAuthHeaders(undefined, 'GET').entries()),
      Accept: 'text/event-stream',
    },
    signal,
  });
  if (!response.ok || !response.body) {
    throw new Error(`finn_v2_sse_failed_${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split('\n\n');
    buffer = events.pop() || '';
    for (const event of events) {
      const data = event.split('\n').find((line) => line.startsWith('data: '));
      if (!data) continue;
      const envelope = JSON.parse(data.slice(6));
      if (['completed', 'blocked', 'failed', 'canceled', 'unavailable', 'downgraded', 'rejected', 'clarification_required'].includes(String(envelope?.status || '').toLowerCase())) {
        return envelope;
      }
    }
  }
  throw new Error('finn_v2_sse_closed_before_terminal');
};

// ========================================
// ⚙️ 5. AI Assistant Preferences
// ========================================
export const getAssistantPreferences = () => {
  return fetchAuth(`/api/assistant/preferences`, {
    method: 'GET',
  });
};

export const updateAssistantPreferences = (preferences) => {
  return fetchAuth(`/api/assistant/preferences`, {
    method: 'PATCH',
    body: JSON.stringify(preferences),
  });
};

export const getFinnV2Conversations = () => fetchAuth(`/api/assistant/v2/conversations`, {
  method: 'GET',
});

export const getFinnV2ConversationDetail = (conversationId) => fetchAuth(
  `/api/assistant/v2/conversations/${encodeURIComponent(conversationId)}`,
  { method: 'GET' },
);

// ========================================
// ⚡ 8. AI Assistant Chat Stream (SSE) with Resilience
// ========================================
let activeAbortController = null;

export const abortAssistantChatStream = () => {
  if (!activeAbortController) return;
  activeAbortController.abort();
  activeAbortController = null;
};

export const assistantChatStream = async (
  query,
  context = {},
  history = [],
  onChunk,
  onEnvelope,
  onError,
  maxRetries = 2,
  sessionId = null,
  feedItemId = null,
) => {
  // 1. Cancel previous stream to prevent duplicates & resource leaks
  if (activeAbortController) {
    try {
      activeAbortController.abort();
    } catch (e) {
      console.warn("Aborted previous assistant stream:", e);
    }
  }

  activeAbortController = new AbortController();
  const signal = activeAbortController.signal;

  let attempt = 0;
  let delay = 1000;
  let authRefreshAttempted = false;
  // A retry must address the same durable FINN run. The backend derives its
  // idempotency key from this request trace, so a proxy failure cannot turn
  // one user question into several independent runs.
  const traceId = `trdm-chat-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;

  while (attempt <= maxRetries) {
    if (signal.aborted) return;

    try {
      const headers = Object.fromEntries(
        buildAuthHeaders({ 'Content-Type': 'application/json', 'X-Trace-Id': traceId }, 'POST').entries()
      );

      const response = await fetch(`${API_BASE_URL}/api/assistant/chat/stream`, {
        method: 'POST',
        headers,
        credentials: 'include',
        signal,
        body: JSON.stringify({ query, context, history, session_id: sessionId,
          ...(feedItemId ? { feed_item_id: feedItemId } : {}) }),
      });

      if (response.status === 401) {
        if (!authRefreshAttempted) {
          authRefreshAttempted = true;
          const refresh = await apiRefresh();
          if (signal.aborted) return;
          if (refresh.success) continue;
        }
        const error = new Error('FINN authentication required');
        error.status = 401;
        throw error;
      }
      if (!response.ok) {
        const error = new Error(`Streaming request failed: ${response.status} ${response.statusText} (trace ${traceId})`);
        error.status = response.status;
        throw error;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let receivedEnvelope = false;

      while (true) {
        if (signal.aborted) {
          try { reader.cancel(); } catch {}
          return;
        }

        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        
        const parts = buffer.split('\n\n');
        buffer = parts.pop() || '';

        for (const part of parts) {
          if (!part.trim()) continue;
          if (part.startsWith(':')) continue;

          const lines = part.split('\n');
          let event = 'text';
          let data = '';

          for (const line of lines) {
            if (line.startsWith('event:')) {
              event = line.replace('event:', '').trim();
            } else if (line.startsWith('data:')) {
              data = line.replace('data:', '').trim();
            }
          }

          if (event === 'text') {
            onChunk(data);
          } else if (event === 'envelope') {
            try {
              const parsedEnvelope = JSON.parse(data);
              await onEnvelope(parsedEnvelope);
              receivedEnvelope = true;
            } catch (err) {
              console.error('Error parsing SSE envelope:', err);
            }
          } else if (event === 'error') {
            try {
              const errObj = JSON.parse(data);
              onError(errObj.response || 'An error occurred during streaming.');
            } catch {
              onError(data || 'An error occurred during streaming.');
            }
            if (activeAbortController?.signal === signal) {
              activeAbortController = null;
            }
            return;
          }
        }
      }

      if (!receivedEnvelope) {
        throw new Error(`FINN stream ended without a response (trace ${traceId})`);
      }

      // If we finished successfully, clear abort controller reference and break
      if (activeAbortController?.signal === signal) {
        activeAbortController = null;
      }
      return;

    } catch (error) {
      if (error.name === 'AbortError') {
        console.log("Stream fetch explicitly aborted.");
        return;
      }

      if (error.status === 401) {
        console.warn(`FINN stream authentication failed (trace ${traceId}).`, error);
        if (activeAbortController?.signal === signal) activeAbortController = null;
        onError({ code: 'auth_required' });
        return;
      }

      console.warn(`Stream attempt ${attempt + 1} failed.`, error);
      attempt++;

      if (attempt <= maxRetries && !signal.aborted) {
        // Wait with exponential backoff before retrying
        await new Promise(resolve => setTimeout(resolve, delay));
        delay *= 2;
      } else {
        console.error('Max streaming retries reached. Failing gracefully.', error);
        if (activeAbortController?.signal === signal) {
          activeAbortController = null;
        }
        onError({ code: 'connection_failed' });
      }
    }
  }
};
