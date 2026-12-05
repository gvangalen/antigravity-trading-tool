import assert from "node:assert/strict";
import test from "node:test";
import { inactiveProposalIds, isFinnProposalCorrection, mapBackendSessionMessages, retireEarlierFinnProposalCards, retireFinnProposalCards, setupDraftFrequencyLabel, setupDraftFromProposal, tradeSetupReviewComplete, suspendedProposalIds, suspendFinnProposalCards, verifiedPaperBotStrategy } from "../lib/finnProposalCardState.mjs";
import { conversationQuestionChoices, hasConfirmableDraft } from "../lib/finnDraftConversation.mjs";

test("a restored verified answer keeps a separate memory invitation", () => {
  const [message] = mapBackendSessionMessages([{ role: "assistant",
    content: "Je portefeuille is als volgt verdeeld.",
    memory_offer: "Ik wil rustig vermogen opbouwen.",
  }]);
  assert.equal(message.text, "Je portefeuille is als volgt verdeeld.");
  assert.equal(message.memoryOffer, "Ik wil rustig vermogen opbouwen.");
  assert.equal(hasConfirmableDraft(message), false);
});

test("a restored guided question keeps its server-approved reply choices", () => {
  const [message] = mapBackendSessionMessages([{ role: "assistant", content: "Kies 1D of 4H.",
    guided_draft: { operation_id: "create_setup", requested_slot: "timeframe",
      missing_inputs: ["timeframe"], draft_status: "collecting" },
    choice_options: [{ label: "1D", reply: "1D" }, { label: "4H", reply: "4H" }],
  }]);
  assert.equal(hasConfirmableDraft(message), false);
  assert.deepEqual(conversationQuestionChoices(message), [
    { label: "1D", reply: "1D" }, { label: "4H", reply: "4H" },
  ]);
});

test("only an active server proposal restores its confirmable draft card", () => {
  const messages = mapBackendSessionMessages([
    { role: "assistant", content: "Oude kaart", proposal_id: "old" },
    { role: "assistant", content: "Dit is je ETH-concept", pending_proposal: {
      proposal_id: "open", run_id: "run-open", conversation_id: "finn-v2-conv-owned",
      operation_id: "create_setup", asset: "ETH",
      draft: { operation_id: "create_setup", draft_status: "complete",
        supplied_inputs: { name: "ETH QA", symbol: "ETH", timeframe: "1D" }, missing_inputs: [] },
    } },
  ]);
  assert.equal(hasConfirmableDraft(messages[0]), false);
  assert.equal(hasConfirmableDraft(messages[1]), true);
  assert.equal(messages[1].setupDraft.supplied_inputs.name, "ETH QA");
  assert.equal(messages[1].actions[0].proposal_id, "open");
  assert.equal(messages[1].actions[0].display_context.conversation_id, "finn-v2-conv-owned");
  assert.equal(JSON.stringify(messages).includes("confirmation_token"), false);
});

test("a confirmed Trade card reads every term from the owner-scoped proposal", () => {
  const requested = {
    name: "QA BTC EUR SMA34", symbol: "BTC", quote_currency: "EUR",
    setup_type: "trade", plan_scope: "setup_and_strategy", timeframe: "1D", min_benchmark_score: 26,
    max_benchmark_score: 45, base_amount: 10, entry: 50000,
    stop_loss: 45000, targets: [60000], risk_profile: "balanced", price_currency: "EUR",
    entry_signal: { version: 1, event: "close_crosses_reference", direction: "above",
      timeframe: "1D", reference: { kind: "sma", period: 34 } },
  };
  const draft = { operation_id: "create_setup", draft_status: "complete",
    supplied_inputs: { name: requested.name, symbol: "BTC", setup_type: "trade" },
    missing_inputs: [] };
  assert.deepEqual(setupDraftFromProposal(draft, requested).supplied_inputs, requested);
  const [restored] = mapBackendSessionMessages([{ role: "assistant", content: "Voorstel", pending_proposal: {
    proposal_id: "owned", operation_id: "create_setup", draft,
    requested_state: requested,
  } }]);
  assert.equal(hasConfirmableDraft(restored), true);
  assert.deepEqual(restored.setupDraft.supplied_inputs, requested);
  assert.deepEqual(restored.actions[0].display_context.supplied_inputs, requested);
  assert.equal(tradeSetupReviewComplete(restored.setupDraft, restored.proposalRequestedState), true);
  assert.equal(tradeSetupReviewComplete({ ...draft, supplied_inputs: {
    ...requested, targets: [],
  } }, null), false);
});

test("trade drafts have no DCA frequency and DCA labels cannot stringify objects", () => {
  const translate = (value) => value;
  assert.equal(setupDraftFrequencyLabel({ setup_type: "trade" }, translate), "");
  assert.equal(setupDraftFrequencyLabel({ setup_type: "dca", dca_frequency: "weekly", dca_day: "monday" }, translate), "weekly · monday");
  assert.equal(setupDraftFrequencyLabel({ setup_type: "dca", dca_frequency: {} }, translate), "");
});

test("a direct amount correction suspends an old proposal while a hypothetical question does not", () => {
  assert.equal(isFinnProposalCorrection("Corrigeer het bedrag naar €75. Bevestig niets."), true);
  assert.equal(isFinnProposalCorrection("Correctie: ik bedoel een andere ETH-setup. Bevestig niets."), true);
  assert.equal(isFinnProposalCorrection("De naam is alleen Apple DCA Nieuwe QA."), true);
  assert.equal(isFinnProposalCorrection("Kan ik het bedrag veranderen?"), false);
  const card = { actions: [{ type: "v2_proposal", proposal_id: "old" }], canConfirm: true };
  assert.equal(suspendFinnProposalCards([card], new Set(["old"]))[0].confirmationSuspended, true);
});

test("a Paper-bot card is confirmable only for its owner-scoped proposal strategy", () => {
  const strategies = [{ id: 81, name: "ETH DCA" }, { id: 82, name: "Other" }];
  const target = { target_type: "strategy", target_id: "81" };
  assert.equal(verifiedPaperBotStrategy({ target, draftStrategyId: 81, ownerStrategies: strategies })?.name, "ETH DCA");
  assert.equal(verifiedPaperBotStrategy({ target, draftStrategyId: 82, ownerStrategies: strategies }), null);
  assert.equal(verifiedPaperBotStrategy({ target: { target_type: "bot", target_id: 81 }, draftStrategyId: 81, ownerStrategies: strategies }), null);
  assert.equal(verifiedPaperBotStrategy({ target, draftStrategyId: 81, ownerStrategies: [] }), null);
  assert.equal(verifiedPaperBotStrategy({ target: null, draftStrategyId: 81, ownerStrategies: strategies }), null);
});

test("retired server proposal loses its confirmation card while a new draft remains", () => {
  const oldCard = {
    role: "assistant", text: "ETH-concept", canConfirm: true,
    actions: [{ type: "v2_proposal", proposal_id: "old" }],
    setupDraft: { operation_id: "create_setup" },
    state: { setup_draft: { operation_id: "create_setup" } },
  };
  const newCard = {
    role: "assistant", text: "AAPL-concept", canConfirm: true,
    actions: [{ type: "v2_proposal", proposal_id: "new" }],
  };
  const retired = inactiveProposalIds(["old", "new"], [
    { status: "fulfilled", value: { status: "cancelled" } },
    { status: "fulfilled", value: { status: "draft" } },
  ]);
  const result = retireFinnProposalCards([oldCard, newCard], retired);
  assert.deepEqual(result[0].actions, []);
  assert.equal(result[0].canConfirm, false);
  assert.equal(result[0].setupDraft, null);
  assert.equal(result[0].state.setup_draft, null);
  assert.equal(result[0].proposalRetired, true);
  assert.equal(result[1], newCard);
});

test("a repeated proposal ID leaves exactly one confirmable card", () => {
  const first = {
    streamId: "first", role: "assistant", text: "ETH voorstel", canConfirm: true,
    actions: [{ type: "v2_proposal", proposal_id: "same" }],
    setupDraft: { operation_id: "create_setup" },
  };
  const latest = { streamId: "latest", role: "assistant", text: "Ik toon het voorstel opnieuw" };
  const unrelated = {
    streamId: "other", role: "assistant", canConfirm: true,
    actions: [{ type: "v2_proposal", proposal_id: "different" }],
  };
  const result = retireEarlierFinnProposalCards([first, latest, unrelated], "latest", "same");
  assert.equal(result[0].canConfirm, false);
  assert.deepEqual(result[0].actions, []);
  assert.equal(result[0].setupDraft, null);
  assert.equal(result[0].text, first.text);
  assert.equal(result[1], latest);
  assert.equal(result[2], unrelated);
});

test("a failed status read does not invent a cancellation", () => {
  const retired = inactiveProposalIds(["pending"], [
    { status: "rejected", reason: new Error("network") },
  ]);
  assert.equal(retired.size, 0);
});

test("a clarification or failed status read cannot reactivate the previous card", () => {
  const cards = [{
    role: "assistant", canConfirm: true,
    actions: [{ type: "v2_proposal", proposal_id: "old" }],
  }];
  const openResults = [{ status: "fulfilled", value: { status: "draft" } }];
  const suspended = suspendedProposalIds(["old"], openResults, true);
  assert.equal(suspended.has("old"), true);
  assert.equal(suspendFinnProposalCards(cards, suspended)[0].confirmationSuspended, true);
  assert.equal(suspendedProposalIds(["old"], openResults).size, 0);
  assert.equal(suspendedProposalIds(["old"], [{ status: "rejected" }]).has("old"), true);
});
