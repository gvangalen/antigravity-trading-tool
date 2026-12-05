# FINN Production QA Runner

Status: canonical

## Purpose

`FINN Production QA` is the only supported executor for authenticated FINN
production QA. It runs from the protected GitHub Actions `production`
environment and, when needed, invokes the existing production-host token issuer
inside one non-logging server-side process. A QA chat never receives SSH keys,
database credentials, fixture identities, cookies, or bearer tokens.

Build implements and validates this runner but does not start an official QA
run. Only the user may authorize an official QA run; QA owns the active goal,
scope, dataset, matrix, and verdict.

## Inputs

The manual workflow `.github/workflows/finn-production-qa.yml` requires:

| Input | Meaning |
| --- | --- |
| `release_sha` | Full, already-live SHA. It must be an ancestor of `main`. |
| `qa_profile` | The protected profile from the workflow dropdown; that dropdown is the authoritative full list. `trader_paper_exit_fixture_audit` checks only a prior Paper-exit namespace. `trader_strategy_schema_audit` reads only bounded strategy schema metadata. Both are read-only. |
| `manifest_id` | Approved QA-owned manifest identifier. `auth_preflight` uses `none`. |
| `run_label` | Safe trace label; no user, fixture, or credential data. |
| `manifest_bundle` | Optional encrypted QA-owned manifest. It is decrypted only on the protected host. |
| `allow_fixture_actions` | Explicit per-run permission for allowlisted QA-fixture proposals and confirmations; defaults to `false`. |
| `allow_safe_fixture_execution` | Explicit per-run permission for the non-financial fixture-execution allowlist or a separately named virtual Paper profile; defaults to `false` and requires `allow_fixture_actions=true`. |

The profile defines only the execution class. The active QA goal remains the
authority for scope, acceptance criteria, and whether a sealed QA manifest is
allowed. The workflow never silently substitutes a sealed 32-case matrix.

The four trader-gate profiles use `manifest_id=none` and no bundle.
`trader_account_state_readback` and `trader_pair_score_continuity` require
`allow_fixture_actions=true`, `allow_safe_fixture_execution=false`.
`trader_source_time_parity` and `trader_paper_exit_reconciliation` require both
flags `true` for an isolated virtual Paper fixture. All four keep Live trading
disabled. The source-time profile runs the Paper-exit contract as its fixture
and additionally checks four-source quote identity and deployed browser times;
its PASS cannot be inferred from the Paper-exit profile alone.

`aapl_paper_quote_coach` is a separate, one-shot protected Paper QA profile.
It requires `manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=false`. It creates one inactive, uncredentialed
child under the bound QA owner, never writes shared AAPL market data, and
checks the actual owner-bound FINN read tools across a first, fresh repeat,
and same-conversation follow-up turn. The child has an AAPL plan and score,
an older dated report price, and a saved `market_price_stale` Paper decision.
The probe compares the current market-source time and price to the latest
provider-dated AAPL row, rejects an old-quote-as-current answer, checks the
two source moments, and compares terminal polling and SSE content. Its artifact
contains only fixed check codes, booleans, public AAPL USD quote values and the
two source instants; it does
not export child IDs, answer text, prompts, or tokens. PASS cleans the child
under owner, bot, key and trade guards; any failure quarantines it disabled.
The historical report and bot decision are controlled fixture evidence, so
this profile verifies FINN's handling of their age and safety reason, not the
original user's private report or a live Paper executor decision.

`aapl_stale_quote_read` is a separate read-only AAPL Paper quote-gate profile.
It requires `manifest_id=none` and both fixture flags `false`. It checks the
same dated quote/FX validator used by Paper execution, including fixed 29- and
31-minute boundary cases. It also reads the latest AAPL source without writing
market data or invoking a bot worker. A live stale source must produce
`market_price_stale` with no executable EUR price; a fresh or unavailable
source is `INCONCLUSIVE` for that live branch. This profile does not prove a
real Paper worker refuses an order.

`aapl_paper_bot_crud` requires `manifest_id=none` and both fixture flags
`true`. It creates a single inactive, uncredentialed child of the bound QA
owner, with one AAPL setup and strategy, then uses FINN's actual chat,
confirmation and execution services to create at most one manual Paper bot.
`users.is_active` remains `false` throughout; the bot alone may briefly be
active. The proposal is rejected before confirmation unless its strategy,
asset, name, mode, Live flag, budget and zero Paper-startkapitaal are exact.
No bot worker, manual execution, funding, order or broker API is invoked.
The probe checks idempotent replay and zero trade/ledger/cash effects, then
deactivates and deletes only its exact child under owner, namespace and 0/1
bot guards. Unexpected rows cause quarantine, never broad cleanup. Its artifact
contains only fixed statuses and booleans. This profile proves configuration
CRUD, not a real stale-price Paper-order refusal. Security must review this QA
profile and the inactive-owner product guard before an official run.
For a non-completed turn, the sanitized artifact contains only a fixed
failure category, verifier action/reason class, Responses checkpoint phase,
and the last allowlisted read scope/status when available. Inspect that
artifact before exact-run cleanup, which removes the child's terminal rows.
No raw error, tool result, answer, FINN run ID or child identity is exported.

`aapl_closed_market_journey` is a separate, Security-reviewed profile requiring
`manifest_id=none` and both fixture flags `true`. It creates one permanently
inactive, uncredentialed child and uses one FINN conversation to read the
latest dated AAPL/USD quote for planning, then propose/confirm/replay a setup,
linked strategy and manual non-Live Paper-bot configuration. The child starts
without any setup or strategy; all three objects must come from FINN. Each
proposal is checked before its own confirmation, and owner/namespace/lineage
are rechecked before and after writes. It never invokes a bot worker, order,
broker, funding or Live activation. An expected 0/1 set of objects is deleted
under exact owner guards; any unexpected state is quarantined inactive. A
PASS covers this chat/storage journey only, not actual stale Paper-worker
refusal, browser rendering or polling/SSE parity.

The one failed AAPL coach run `45033782172-1` has exact-run follow-ups
`aapl_paper_quote_fixture_audit` and `aapl_paper_quote_fixture_cleanup`, both
bound to `audit-45033782172-1-775c4259` and the prior protected report.
The later failed run `45061684671-1` is separately bound to
`audit-45061684671-1-0fc2d876`; use its read-only audit first and cleanup
only if that audit reports `safe_to_cleanup=true`.
The failed diagnostic run `45067081565-1` is separately bound to
`audit-45067081565-1-8b64780e`. Its read-only audit adds only fixed
orchestrator outcome, unavailable-code class and last allowlisted phase;
inspect that artifact before cleanup, then require a second audit showing
`NO_RETAINED_FIXTURE`.
The audit is read-only and emits only fixed status/error categories for its
three FINN turns, a conversation-equality boolean, and fixture safety flags.
Cleanup requires fixture actions but no safe execution; it deletes only the
single inactive child after verifying its AAPL setup, strategy, bot, report,
planned hold decision, three terminal turns, and absence of keys and trade
rows. A second audit must show `NO_RETAINED_FIXTURE`. Neither profile reads
an ordinary user or permits a new FINN turn, order, or bot action.

`coach_feed_triggers` is a separately authorized, one-shot protected FINN 3.0
feed profile. It requires `manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=true`. It creates two inactive, uncredentialed
children under the bound QA owner. One child uses the current ETH source and
an isolated, process-local movement threshold to exercise plan review, then
sets only its own weights to an invalid configuration to exercise an
improvement suggestion. The other makes one virtual BTC Paper buy and lowers
only its own saved exposure limit to exercise position risk. Improvement and
position risk are enqueued on their canonical Celery tasks, then the probe
waits for their owner-scoped cards. Plan review uses the isolated threshold
inside the observer process. Each scenario
checks a new owner-scoped card, a fresh detail read and a read-only FINN
discussion. Successful children are removed; failed children are disabled
and retained for protected diagnosis. Shared market data and Live orders are
never written. The process-local Live-call guard covers the Paper fill path;
the queued observer tasks are read/feed-only and are not instrumented by that
guard. Because the movement threshold is lowered only inside this
QA process, this profile proves the live plan-review path, not that a real
production 10% movement has occurred. A PASS proves Celery worker delivery
for improvement and position risk, but not their periodic beat schedule nor
the plan-review score-job dispatch. QA must evaluate those automatic triggers
separately.
An absent or unmoving current ETH quote makes the score/plan scenario
`INCONCLUSIVE` when the Paper risk scenario is otherwise green; it is not
reported as a product failure.

`coach_feed_journey` is a separate fixture-only FINN 3.0 profile. It requires
`manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=false`. It creates one inactive, uncredentialed
child under the bound QA owner. The child receives synthetic, owner-scoped
indicator readings for a watchlisted asset without a setup. The canonical
score builder and journey reconciler must publish a new `analysis_ready` card
with a dated verified score. The probe discusses that card through FINN's real
run path, removes one score component to prove the card no longer presents a
usable current score, then stores a dated report snapshot and invokes the
canonical report-feed publisher. The report card must preserve the snapshot
attention point while FINN discusses it separately from the now incomplete
current score. No Paper execution or shared market write is allowed. A pass
deletes the child; a failure quarantines it inactive. On a discussion failure,
the sanitized artifact distinguishes an incomplete runtime turn from a
completed turn that failed the answer contract. It includes only allowlisted
turn status, error category, boolean safety flags, and fixed failed-check
names, never IDs, score values, answer text, or fixture credentials. This
profile tests the server feed and chat
journey; browser rendering and a naturally scheduled report remain separate
QA checks.

`plan_review_journey` is a separate, one-shot QA-only selected-feed profile.
It requires `manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=false`. It uses a permanently inactive,
uncredentialed child under the bound QA owner, with one inactive manual ETH
fixture bot and two saved BTC setups on exact USDT and EUR market IDs. It
publishes one synthetic plan-review card per setup, then discusses USDT, EUR,
and the USDT card again through the real FINN run path. It checks pair/name
isolation, an honest current-score limitation, a concrete check, and zero
proposals, orders, executions, decisions, or exchange calls. The synthetic
notifications do not prove the natural score-job trigger, browser display,
or public HTTP polling/SSE. The child is deleted only after owner, namespace,
release, terminal-run and no-action guards pass; otherwise it is quarantined
inactive. No production run is allowed until Security reviews the fixture
writes and cleanup, the QA-only code passes CI, and the final public SHA is
verified. This profile must not be substituted for `coach_feed_triggers`,
which includes a virtual Paper purchase.

`plan_review_journey_fixture_audit` and `plan_review_journey_fixture_cleanup`
are one-off recovery profiles for the quarantined child from workflow
`47314064884/1`. They require the exact prior namespace, `manifest_id=none`,
and execution disabled. Audit has fixture actions disabled and publishes only
fixed diagnostic categories; cleanup requires fixture actions enabled and
deletes only after the owner, marker, inactive shape, selected card, terminal
turns, and zero financial rows are verified in the same transaction. An unsafe
or mismatched child remains retained. Neither profile replays a FINN turn.
This exact failed attempt stopped at its first discussion, so cleanup expects
three setups, only the USDT card, and at most one terminal discussion run.
The retained child did not satisfy that recovery shape: a read-only audit found
additional feed rows and `read_*` tool calls, including a nonterminal read call.
The current cleanup guard remains closed. A later exact-run cleanup revision
must first classify every feed row against a known producer, owner, setup,
event-key family, pair, evidence, and terminal status; bind every tool call to
the selected owner-run and an allowlisted read-only name with its expected
selector and terminal result; and reject any unexplained row, active call,
financial row, credential, or changed child marker. A completed FINN response
does not establish that its plan-status opening was correct. Opening-copy
diagnostics are read-only and do not change the acceptance check.

`setup_strategy_journey` is a separate protected FINN 3.0 profile with
`manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=true`. It uses one inactive, uncredentialed child
of the bound QA owner and an exact BTC/USDT pair with no BTC watchlist row.
Through FINN's actual run worker it proposes, confirms, executes, and replays
only a setup and its linked strategy. A short `ja` must continue each verified
post-confirmation question; the Paper-bot branch must remain unconfirmed. It
waits for one owner-scoped strategy card and one Paper card, then discusses each
through the selected-feed chat context. Before/after checks require exact
setup-strategy lineage, no write before confirmation, no new bot, no order,
no exchange key, and no Live bot. A passing child is deleted under the existing
strict fixture cleanup; a failed child is quarantined inactive. The artifact
contains only booleans, bounded counts, fixed stages and fixed error codes,
not user text, IDs or credentials. This server-side profile does not prove
browser rendering, a natural beat schedule, or independent polling/SSE parity;
those require separate authenticated browser and transport checks.
Its standalone QA subprocess explicitly inherits the deployed non-financial
`FINN_V2_EXECUTE_SETUP_CHANGES=true` and
`FINN_V2_EXECUTE_STRATEGY_CHANGES=true` policy. No other QA profile receives
these overrides, and no bot, broker, Live, or Paper execution policy is changed.
On proposal lifecycle failure, the sanitized report keeps only the operation,
fixed stage, allowlisted first-execution and replay statuses, known gate codes
or `other`, next-step equality, and a bounded exception class. The first
status is recorded before the direct QA session closes, including a blocked
gate whose execution row is not committed. Raw exception text, proposal IDs,
and fixture values are never exported.

`trader_pair_fixture_audit` is a read-only follow-up for one failed or
incomplete `trader_pair_score_continuity` run. It requires `manifest_id=none`,
both fixture flags `false`, and `run_label=audit-<workflow-id>-<attempt>-<sha8>`.
It binds the prior sanitized report and namespace before querying only the
isolated QA child. An absent child is reported as before-seed-or-cleaned, not
proof of cleanup. A retained child reports only inactive/quarantined safety and
fixed row-presence booleans; it never deletes rows or reveals owner IDs.

`trader_pair_fixture_cleanup` is a separately authorized, bounded follow-up
for a previously failed or incomplete pair probe. It uses the same scoped
`audit-<workflow-id>-<attempt>-<sha8>` label and prior-report proof, requires
`allow_fixture_actions=true` and `allow_safe_fixture_execution=false`, and
deletes only one still-inactive, non-Live, uncredentialed child with no orders
or executions. The cleanup helper verifies namespace and ownership again
inside its transaction. The profile reports `CLEANED` only after a second
owner- and row-absence check; otherwise it fails closed.

`setup_strategy_journey_fixture_audit` can inspect one prior failed journey
namespace read-only. For the failed workflow `44968391213-1`, it additionally
returns only an allowlisted stored setup-execution status and gate codes.
The historical replay response was not persisted and is reported as
`not_recorded`, never inferred from the stored execution row. Its label is
`audit-44968391213-1-e2872eb9`, with both fixture flags off.
For failed workflow `45176449317-1`, label `audit-45176449317-1-41a256b5`,
the same read-only audit reports only typed status, operation, missing-slot,
selected-card and conversation-lineage predicates for the short `ja` after
the strategy feed discussion. It does not export prompts, responses or IDs.

`setup_strategy_journey_fixture_cleanup` accepts only the exact audited
labels listed here,
`manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=false`. It verifies the failed prior report,
the fixture marker and namespace, one inactive non-Live bot, no exchange key,
trade row or new BTC journey object. The existing locked fixture cleanup
rechecks owner and safety before deletion; the profile then checks absence of
the child and its rows. No other QA namespace or ordinary account is eligible.
The same locked cleanup profile also accepts the separately audited failed
workflow `44972794086-1` with label `audit-44972794086-1-da950aac`.
It accepts `audit-45176449317-1-41a256b5` only after the completed failed
report proves one setup confirmation/execution and idempotent replay, with
the expected isolated BTC/USDT setup, no new strategy, inactive user and bot,
no keys or trading rows, and the owner role still `user` under lock. A second
read-only audit must establish `NO_RETAINED_FIXTURE` after cleanup.
For failed workflow `44974889786-1`, `setup_strategy_journey_fixture_audit`
additionally reports only a bounded `strategy_next_step` row count and its
allowlisted status (`unread`, `read`, `resolved`, `missing`, or
`multiple_or_other`) for the exact owner/setup. The corresponding cleanup
label is `audit-44974889786-1-76d282df`. It requires exactly the original
ETH seed plus one namespace-named BTC/USDT setup, no BTC strategy or watchlist
row, and the existing inactive/no-key/no-trade checks before deleting the
isolated child. This does not expose setup IDs, names, user text or task logs.
The transport-interrupted journey `44977345882-1` has a separate exact label
`audit-44977345882-1-f5cfb7a3`. Its read-only audit reports only whether the
remote runner wrote a terminal marker and checkpoint, plus allowlisted failure
stage/reason. Cleanup additionally requires that terminal marker and the same
strict original ETH seed plus one namespace-named BTC/USDT setup with no new
strategy, watchlist, key, bot activity or trade. It cannot delete an active
or still-running child.

`action_contract_acceptance` is the strict registry-wide profile. Before any
product request it requires exactly one independent case for every active
registry contract, all 16 safe write contracts, all nine declared natural
lineage dependencies, and the complete acceptance evidence schema. Write
cases capture owner-scoped database snapshots before confirmation, after
confirmation, after execution, and after idempotency replay.

## Security Boundary

- The runner uses only `FINN_QA_USER_ID` from the production secret environment.
  It never uses `FINN_BUILD_SMOKE_USER_ID`, an administrator, or a normal user.
- `qa_issue_finn_token.py` executes only on the protected host. Its JSON is
  captured in memory; the bearer token is never echoed, stored, exported, or
  uploaded.
- The workflow has read-only GitHub permissions, runs in the protected
  `production` environment, and uses a restricted SSH secret solely to invoke
  the runner. Configure `QA_SSH_HOST`, `QA_SSH_PRIVATE_KEY`, and the pinned
  host-key secret `QA_SSH_KNOWN_HOSTS`; the existing deploy host/key are a
  backward-compatible fallback, never a fallback for host verification.
- Every non-preflight manifest is resolved by ID from the protected,
  QA-owned server manifest root `/home/ubuntu/.secrets/finn-qa-manifests`.
  Build never reads that material. The earlier `/home/ubuntu/ops` default was
  not writable by the protected runner and stopped intake before any cases.
  QA can additionally stage an encrypted manifest bundle for one run; its
  plaintext exists only in the protected host directory with mode `0600`.
- `manifest_key` publishes only the server's manifest-encryption public key in
  a sanitized artifact. The private key remains in the server secret directory.
  The runner never accepts plaintext manifests through workflow inputs.
- `manifest_version` is an explicit QA-only maintenance profile. It requires
  `manifest_id=qa-feed-runtime-v2-20261121`, an empty bundle, and both fixture
  flags off. On the protected host it verifies the frozen source manifest hash,
  archives the original bytes without overwriting them, and derives a four-case
  read-only manifest by splitting only the active-asset case into selected-pair
  and no-context cases. It makes no product, auth, or fixture calls. The artifact
  contains only manifest IDs, hashes, and case counts; run this profile before
  selecting the new manifest for a later independent matrix.
- Runtime cases remain read-only unless the active QA goal explicitly authorizes
  them and the protected workflow run sets the relevant per-run authorization
  input. Those values are exported only to the runner subprocess; they do not
  change production application configuration. Live trading and live-bot
  activation are never allowed by this runner.
- Reports contain only sanitized metadata: release identity, profile, case ID,
  run ID, operation/target metadata, lifecycle, timing, dispatch/attempt
  metadata, and safe safety counters. Headers, response contents, fixture
  identity, credentials, and private evidence are excluded.
- The workflow uploads the sanitized report plus a SHA-256 sidecar. Non-
  preflight reports also include the approved manifest SHA-256.

## Preflight

Every product-test profile first verifies the exact requested SHA against the protected
checkout and release marker, public backend health, and frontend build info. It
then validates DNS/connect/TLS/client-timeout/server-response outcomes and uses
the in-memory token only for `/api/auth/me`. A `599` is always classified as
`dns`, `connect`, `tls`, `clienttimeout`, or `client`; SSH failures are
separately reported as `ssh` by the workflow artifact.
The `manifest_version` maintenance profile is the exception: it validates only
the sealed source hash and shape and never requests a product endpoint or token.

`auth_preflight` stops there. It is the only profile used to validate this
operational provision; it does not submit a FINN content case.

`trade_review_preflight` requires `manifest_id=none`, no bundle and both
fixture-action flags off. After authentication it reads the review list, spot
import sources and Bybit derivative sources for the bound QA fixture. Its
sanitized report contains only HTTP status, timing and schema booleans. A
passing result proves rollout access and basic read-route availability on the
exact live SHA; it does not prove a closed trade, exchange sync, screenshot,
analysis, user isolation or the full trade-review acceptance matrix.

`manual_trade_source_audit` requires `manifest_id=none`, no bundle and both
fixture-action flags off. It binds the marked, uncredentialed QA owner and
checks BTC/EUR, ETH/USDT and AAPL/USD for 15 usable completed daily candles,
daily trade setup candidates, trader profile and a verified benchmark score.
It also reports bounded active configuration, available reading and fresh
reading counts for macro, technical and market inputs in each exact market.
These counts show whether missing configuration or readings explain a missing
score. They cannot prove that scoring rules and history are sufficient; they
do not authorize writing or synthesizing score evidence.
The source check separates candle availability from plan derivation at the QA
budget of 20 quote units, and uses the same owner-context decision as the
product. The separate score status checks score freshness;
`owner_recommendation` and its bounded wait reason are authoritative for
card eligibility. The setup count is only a daily candidate count.
The report contains only fixed pair names, bounded status codes, booleans and
counts; no prices, owner IDs, preferences or score values. It writes nothing.
A passing audit means the source inspection completed, not that the proposed
trade or positive live QA passed. Missing prerequisites remain explicit.

`manual_trade_fixture_prepare` is a separate protected owner-scoped write
profile. It takes no manifest, requires fixture actions enabled and safe
execution disabled, and keeps a private phase journal on the host. It adds
only marked QA profile/setup/configuration data, refreshes genuine source
measurements, builds scores and requires all three exact targets to have
fresh verified macro, technical and market evidence. The sanitized report
contains counts and booleans; it never includes owner IDs, prices, source
values or tokens. A failed source stage leaves marked fixture data for an
idempotent retry or separately authorized recovery, not automatic deletion.

## QA-Owned Manifest Intake

QA first runs `manifest_key` and reads the public key from its sanitized
artifact. QA encrypts its locally held, goal-approved manifest without placing
the plaintext in the repository or an artifact:

```bash
python3 ops/qa/finn_qa_manifest_bundle.py encrypt \
  --public-key <PUBLIC_KEY_FROM_ARTIFACT> \
  --manifest <QA_OWNED_MANIFEST.json> > /tmp/finn-qa.bundle
```

The protected workflow receives only this encrypted bundle. It decrypts and
validates it on production, stores it under the QA-owned manifest root, and
reports only its SHA-256. Build never reads the plaintext or the sealed
holdout.

## Start An Independent QA Run

For the one-off SSH transport investigation, the read-only `auth_preflight`
label `qa-host-diagnostic-44977345882` prints only whether QA selects the
same host as deployment, whether the selected QA host has a pinned key, and
whether a network-observed deploy-host key matches that pin. A failed keyscan
is reported as `unavailable`, not as a match. The diagnostic does not print
hostnames, addresses, keys, or credentials and does not change the pin.

After the live candidate and agreed QA scope are documented, the existing QA
Agent can receive the assignment from Build and start or follow the protected
runner without SSH. Build cannot run this workflow or access its protected
material:

```bash
./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> auth_preflight none qa-preflight-<label>
```

For an approved QA-owned manifest, replace the profile and manifest ID and add
the encrypted bundle path as the fifth argument. Read the sanitized artifact
from the resulting workflow run and issue one verdict for exactly that approved
scope.

## Fixture Action Boundary

Each manifest case has `fixture_action`, defaulting to `read_only`. The only
other accepted values are `proposal`, `confirmation`, and `safe_execution`.
They are executable only when the active QA goal authorizes them and the
protected workflow dispatch sets `allow_fixture_actions=true`;
`safe_execution` additionally requires
`allow_safe_fixture_execution=true`. The values are process-scoped runner
policy, not persistent production configuration.

Every non-read-only case must name an `expected_operation_id` in the existing
`SAFE_FIXTURE_EXECUTION_OPERATION_TYPES` execution-gate allowlist. The runner
therefore rejects `manual_order`, `portfolio_rebalance`, `activate_live_bot`,
and every other operation outside the existing safe fixture boundary before a
proposal route is called. Confirmation tokens remain process-local and are
never written to the report. An optional `idempotency_replay: true` is allowed
only for a `safe_execution` case and reuses the same idempotency key once.

## Runtime Matrix Semantics

`conversation_id` in a manifest is a QA-local conversation key, never a
production identifier. The first turn for a key omits `conversation_id`; the
gateway creates the conversation and the runner retains only the returned
identifier in memory for later turns with that same key. This makes parent and
child runs exercise persisted lineage and guided state without inventing IDs.

For every terminal turn the sanitized artifact retains contract ID and
revision, initial/final operation, target and lineage references, supplied and
missing inputs, typed terminal reason, proposal lifecycle and safe timings.
It never retains response content, evidence bodies, confirmation tokens, or
fixture identity. Proposal cases first read the proposal metadata and then use
the required confirmation idempotency key. A case mismatch is reported as QA
evidence while the runner exits normally so the complete matrix artifact is
uploaded; malformed runner configuration and pre-case infrastructure failures
still fail the workflow.

For targeted `create_manual_trade_plan` cases, QA may add an
`expected_manual_trade` object with uppercase `asset`, `quote_currency` and,
for proposal/confirmation/safe-execution cases, a positive `max_loss_quote`.
`recommendation` may be `review`, `reduced_risk` or `wait` when the protected
fixture makes that branch predictable. A read-only clarification case may use
`risk_budget_requested: true` without a budget; the runner then requires a
typed missing risk budget, no proposal, and an unchanged owner-scoped database.
For a source-limited follow-up, a read-only case may set
`expected_manual_trade_wait: true` together with `expected_manual_trade`
(`asset` and `quote_currency`) and `expected_answer_terms`. The runner reads
the owner-bound sealed run contract and requires its server-owned
`manual_trade_wait` decision, a typed wait reason, a completed response, no
proposal, matching visible answer terms, polling/SSE parity, and an unchanged
owner-scoped database. This expected wait does not satisfy the separate
positive card and save cases.
For a saved plan, the runner checks the complete limit entry, stop, quantity,
two targets, risk arithmetic, source-attestation presence, recorded trader
context, non-executable status, exact market/provider, one owner-and-run-bound
plan row, unchanged broker-order/Live-bot counts and idempotent replay. The
artifact contains only check results, row counts and fingerprints; the product
verifier, not this QA projection, checks the attestation cryptographically.
`supplied_inputs` in all protected reports contains field names only.

The report also separates case failures into `product`, `infrastructure`, and
`runner` totals. Transport failures cannot be counted as selector or action
contract failures.

## Stale Score 2.0 Paper Probe

`score2_stale_paper` is an explicit, one-shot protected QA profile. It requires
`manifest_id=none` and both fixture authorization inputs set to `true`; it
cannot run through a public endpoint or a scheduled job. The existing QA Agent
starts it only when its active scope authorizes this synthetic production test.
The runner first verifies the live SHA and the bound protected QA account.

The probe creates a separate, inactive, random-password synthetic owner marked with
the run namespace and no exchange keys. The regular bot dispatcher cannot
select this inactive owner. It writes only rows scoped to that temporary
owner: fresh DXY and RSI readings, plus a `change_24h` reading first proven
scoreable while fresh and then aged to 30 days,
one Smart-DCA setup and strategy, and one manual Paper bot with virtual cash.
It never inserts global market history or changes a normal user's data. The
canonical Score 2.0 builder and bot assessment are then called for exactly
that owner and bot. The assessment uses the production code in the protected
host process; the local Celery probe remains the separate worker-path proof.

The profile passes only if Macro and Technical score, Market stays unknown,
the persisted decision is Hold for EUR 0, the score-driven amount is
unavailable, there are no bot orders or ledger entries, and virtual cash is
unchanged. It checks that the old source still exists after assessment;
if a refresh races the fixture, the run fails instead of claiming a pass. The
Paper bot is deactivated before the temporary owner and its rows are removed
after a passing check. A failed check quarantines the bot and retains the
evidence for a separately authorized fixture reset. If cleanup fails, the run
fails and the bot is deactivated. The artifact emits
only these safe outcomes, with no owner or bot IDs, tokens, raw readings, or
database rows.

Example for the existing QA Agent after a user-approved scope and live Build
candidate:

```bash
FINN_QA_ALLOW_FIXTURE_ACTIONS=true FINN_QA_ALLOW_FIXTURE_EXECUTION=true \
  ./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> score2_stale_paper none qa-score2-stale-paper
```

For a proposal/action case, `expected_missing_inputs` may list the canonical
required fields that are intentionally absent on that turn. A matching typed
`missing_inputs` response is a valid guided-flow outcome, not
`proposal_missing`; a later case using the same conversation key can supply
the missing values and require the resulting proposal lifecycle.

## Automatic Paper Trade History Probe

`auto_paper_trade_history` is a separate one-shot protected QA profile. It
requires `manifest_id=none`, an empty manifest bundle, and both fixture
authorization inputs set to `true`. Only independent QA starts it for an
explicit user-approved Paper-order goal after the exact live SHA is recorded
as a complete candidate in `FINN_RELEASE_STATUS.md`. It does not widen the
general FINN safe-execution operation allowlist.

The probe checks the bound QA fixture, then creates one inactive, random-
password synthetic owner with a run namespace and no exchange keys. It seeds
one auto Paper bot with EUR 100 virtual funding, a plan-revision-bound buy
decision, and one EUR 50 proposed order. The production automatic Paper
executor must fill exactly that order. The probe then checks the owner-scoped
order, execution, ledger, virtual cash and the same account trade-history
service used by `/api/bot/trades/all`: one `paper` / `auto` / `filled` entry
for EUR 50 and EUR 50 remaining cash. This proves the automatic Paper executor
and history projection, not the market scoring/decision scheduler or browser
rendering. There are no broker credentials, Live calls, shared market writes,
or ordinary user writes.

The inactive owner is outside the regular bot dispatcher. On success, the
probe durably deactivates the bot before deleting only rows under the
run-namespace-checked synthetic owner. On failure it deactivates the bot and
keeps the rows for a separately authorized fixture reset. Cleanup failure
fails the run and leaves the owner inactive and bot deactivated. The sanitized
artifact contains only fixed outcome fields, not owner/bot/order IDs or raw
database rows.

QA invocation after the candidate is live:

```bash
FINN_QA_ALLOW_FIXTURE_ACTIONS=true FINN_QA_ALLOW_FIXTURE_EXECUTION=true \
  ./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> auto_paper_trade_history none qa-auto-paper-history
```

## Paper Portfolio FX And Replay Probe

`portfolio_paper_fx` is a separate one-shot protected QA profile. It requires
`manifest_id=none`, an empty manifest bundle, and both fixture authorization
inputs set to `true`. Independent QA may start it only for an explicit
user-authorized Portfolio 2.0 Paper goal on the exact live SHA. Before writing
anything, it requires an existing, recently observed BTC quote in USD or USDT
and a dated, valid conversion to EUR. It never inserts or changes shared market
or FX rows. If those sources are unavailable, the run fails without creating
an owner or order.

The probe verifies the bound QA fixture and creates one inactive, random-
password synthetic owner with no exchange keys. It gives one auto Paper bot
EUR 100 virtual funding and runs exactly one EUR 50-targeted Paper buy through
the production executor. Its supplied estimated price is deliberately EUR 1;
the fill must use the server's dated EUR-converted price instead. A replay of
the same decision must be rejected without a second fill. The owner-scoped
shared FINN/web portfolio adapter must show one valued non-EUR position, the
dated source price and FX conversion, cash separated from the bot limit, and
an internally consistent EUR total. This protected probe does not itself
exercise an authenticated browser or FINN chat call; independent QA verifies
those runtime surfaces separately. It does not test Live execution or the
bot's market-scoring scheduler.

The inactive owner cannot be scheduled by the regular bot dispatcher. On
success, cleanup deactivates the bot before deleting only this exact
run-namespace owner and its rows. On failure, it deactivates the bot and
retains evidence for separately authorized reset. The sanitized result omits
owner, bot, decision and order IDs.

QA invocation after the candidate is live and authorized:

```bash
FINN_QA_ALLOW_FIXTURE_ACTIONS=true FINN_QA_ALLOW_FIXTURE_EXECUTION=true \
  ./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> portfolio_paper_fx none qa-portfolio-paper-fx
```

## Paper FX Schema Metadata

`portfolio_paper_fx_schema` is a protected, read-only profile. It requires
`manifest_id=none`, no encrypted bundle, and both fixture-action flags set to
`false`. After release and QA-auth preflight, it reads only `data_type`,
`numeric_precision`, and `numeric_scale` for
`bot_orders.executed_price_eur` and `bot_ledger.price_eur` from
`information_schema.columns`. It neither reads fixture rows nor creates a
Paper order. The artifact contains only these two allowlisted column names
and their bounded type metadata.

```bash
./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> portfolio_paper_fx_schema none qa-paper-fx-schema
```

## Typed Entry Paper Probe

`typed_entry_paper` is a separate protected QA profile for the saved typed
entry rules. It requires `manifest_id=none`, an empty manifest bundle, and
both fixture authorization inputs set to `true`. Because it writes a new kind
of protected Paper fixture, independent QA needs explicit user authorization
for this profile before its first official run. Build cannot run it against
the protected QA fixture.

The probe verifies the bound QA user and creates four isolated inactive QA
owners and four random inactive asset-catalog records, one per case. Each
temporary exact EUR market is active only during its direct assessment. It
does not change BTC, ETH, shared market quotes, or ordinary accounts. Each
bot is Paper, has no exchange key, and receives EUR 100 virtual cash. The
cases are: a closed-candle SMA crossing with a virtual filled buy; no SMA
crossing with Hold and no order; a crossing with an incomplete Score 2.0
benchmark with Hold and no order; and a closed-candle trendline crossing with
a virtual filled buy. The decision and order must refer to the temporary
exact market. Successful fixtures are deleted; failed fixtures are
quarantined by deactivating their bot and market. Results contain no user or
order identifiers.

This profile proves the saved rule and Paper executor with controlled candles.
It does not prove the natural FINN chat, proposal confirmation, web display,
or Live execution; QA assesses those separately on the same live SHA.

QA invocation after the candidate is live and explicitly authorized:

```bash
FINN_QA_ALLOW_FIXTURE_ACTIONS=true FINN_QA_ALLOW_FIXTURE_EXECUTION=true \
  ./ops/qa/run_finn_production_qa.sh \
  <FULL_LIVE_SHA> typed_entry_paper none qa-typed-entry-paper
```

## Confirmed Lesson Pair Probe (QA Candidate)

`confirmed_lesson_pair_journey` is an isolated QA-only candidate. Do not run
it on production until its fixture DML has an independent Security review,
the profile is merged and deployed on the exact release SHA, and QA has
separately approved its one-shot scope. It creates one inactive child owner,
two BTC watchlist markets (EUR and USDT), one BTC/USDT setup and strategy,
one inactive manual Paper bot, and one synthetic review with an active lesson.
No ledger, order, fill, botworker or Live action is created. The synthetic
review is a read-path fixture, not evidence that the lesson was confirmed
through the user-facing workflow.

The probe asks the same child a BTC/USDT question and a BTC/EUR question.
The first must show the saved lesson; the second must not borrow it across
pairs. Both must finish without proposals or executions. The child remains
inactive throughout. Success performs exact-namespace cleanup; failure
quarantines the child. `confirmed_lesson_pair_fixture_audit` is read-only.
Operators audit before cleanup; the cleanup path independently rechecks the
exact child, expected row set and terminal runs under a lock. Recovery uses the
currently deployed full SHA for checkout identity and the original exact
namespace as run label. For the one failed run from 47200820958/1, the
protected code binds that namespace to its original fixture SHA. Other runs
remain bound to the current release SHA.

The run and cleanup require `manifest_id=none`, no bundle, fixture actions on,
and safe fixture execution off. The audit requires both action flags off.
The dedicated `FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR` and
`FINN_QA_ALLOW_CONFIRMED_LESSON_PAIR_RECOVERY` flags are set only for their
respective workflow profiles. This candidate does not prove browser display,
end-user lesson confirmation, or public HTTP polling/SSE parity.
# FINN learning memory protected QA (candidate)

`finn_learning_memory_journey` is a QA-only, nonfinancial profile. It creates
one permanently inactive child under the bound QA owner, asks an ordinary
profile question with an explicit preference, checks the separate memory
offer, asks for a confirmable profile proposal, confirms once, checks an
idempotent replay, reads the saved preference again, edits and withdraws the
saved note, then performs exact guarded cleanup. It does not create a setup,
strategy, bot, order, key, portfolio entry, or Live action.

Use `manifest_id=none`, `allow_fixture_actions=true`, and
`allow_safe_fixture_execution=false`. The workflow enables only
`FINN_QA_ALLOW_LEARNING_MEMORY` for this profile. On failure, the child stays
inactive. Use `finn_learning_memory_fixture_audit` with both fixture flags
false and the exact namespace from the failed run label. Only if the audit
reports `safe_to_cleanup=true`, use `finn_learning_memory_fixture_cleanup`
with actions=true and execution=false, followed by another audit for
`NO_RETAINED_FIXTURE`. Cleanup locks the exact child and requires the owner,
namespace, release SHA, no keys/trade rows, bounded terminal runs and expected
memory/proposal rows. Unknown rows or failed deletion roll back.
For a failed fixture from release X, audit and cleanup may run on later code
release Y: checkout identity remains Y, while the child's full origin SHA is
read from its exact marker/namespace/bound-owner record and must match the
SHA prefix embedded in the prior namespace. A mismatched child is not cleaned.

This profile tests the preference lifecycle and a later profile read. It does
not prove exact BTC-pair selection, visible browser UI, public polling/SSE, or
the advice-to-Paper-result learning chain. Those require separate, reviewed
profiles and acceptance.
