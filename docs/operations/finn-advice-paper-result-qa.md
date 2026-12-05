# Protected FINN advice-to-Paper result QA

This is a separate QA-only lifecycle from `finn_learning_memory_journey`.
It is **not** authorized by a successful nonfinancial memory run.

The `finn_advice_paper_result_journey` profile uses one permanently inactive,
namespace-bound child under `FINN_QA_USER_ID`. It reads the active Binance
BTC/EUR catalog market and creates one trade setup, its strategy, and one
manual, non-Live Paper bot with a €10 budget, zero configured initial cash,
and exactly €10 of virtual fixture funding. It invokes no bot worker. It asks
FINN one read-only, exact-pair coaching question; an explicit `consider`
decision is recorded only for a completed, verified answer with a single
BTC/EUR capture. It then uses the production Paper quote, signed preview, and
manual order service for a buy and full sell. The quote must be provider-dated,
EUR, positive, and no older than 30 minutes at each order. The order must stay
within €10. The probe verifies the exact decision/order link, complete closure,
review evidence, and a user-confirmed lesson. It does not claim that FINN
caused the result or that Paper prices represent real executions.

The owner remains inactive throughout. The bot is immediately deactivated
after the run, including failure paths. A passing run deletes only the exact
child after owner, namespace, origin SHA, bot, market, order, ledger, snapshot,
review, no-key, no-Live, and row-count checks. Any failed invariant leaves the
child inactive for exact-namespace audit. Recovery is split into
`finn_advice_paper_result_fixture_audit` (read-only) and
`finn_advice_paper_result_fixture_cleanup` (guarded child deletion). The
recovery code may be deployed on a later SHA; the child stores its origin SHA,
which must match its exact namespace. No general user cleanup is permitted.

| Profile | Manifest | Fixture actions | Safe fixture execution |
| --- | --- | --- | --- |
| `finn_advice_paper_result_journey` | `none` | `true` | `true` |
| `finn_advice_paper_result_fixture_audit` | `none` | `false` | `false` |
| `finn_advice_paper_result_fixture_cleanup` | `none` | `true` | `false` |

The two recovery profiles require the original `qa-<run>-<attempt>-<sha8>-<nonce>`
namespace as `run_label`. No profile may run until independent Security review,
CI, main merge, Auto Deploy, and exact public SHA parity. A fresh quote or
provider failure can make this profile inconclusive without permitting a
weakened quote gate, synthetic shared market data, or a worker call.
