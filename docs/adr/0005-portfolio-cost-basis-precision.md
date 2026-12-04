# ADR-0005: Durable Portfolio Cost Basis Precision

- Status: Proposed
- Owners: PMRP maintainers
- Related milestone: M12

## Context

The architecture and engineering specifications require Decimal accounting and
place exchange-specific rounding at adapter boundaries (architecture section
38.3 and engineering sections 16.3-16.4). The implementation plan requires
weighted-average cost by default (section 30.3). The database specification stores
average entry price and journal line amounts as `NUMERIC(38,18)` (sections 41 and
44) and requires every durable journal entry to balance by currency (section
66).

A portfolio average is calculated after the adapter has normalized the fill.
It can require more precision than either normalized fill. Buying one contract
at 0.30 and two at 0.20 gives a total cost of 0.70 and an average of 0.70 / 3.
PostgreSQL stores the average as 0.233333333333333333. Closing three contracts
using that stored average reconstructs 0.699999999999999999 of cost basis,
leaving 0.000000000000000001 of the original cost unaccounted for.

Rounding each journal line independently can also turn a balanced in-memory
entry into an unbalanced durable entry. For example, 6e-19, 6e-19, and -12e-19
sum to zero, but casting each to `NUMERIC(38,18)` gives 1e-18, 1e-18, and
-1e-18. The current specs give no policy for these portfolio-derived values.
Adapter rounding cannot resolve them.

## Proposed Decision

- Keep venue tick, fee, quantity, and payout rounding at the adapter boundary.
  Define portfolio cost allocation separately because it uses accumulated state.
- Persist the nonnegative remaining carrying cost in the position currency as
  the authoritative basis. Treat average entry price as a derived value for
  display and reporting. For a nonzero position, round carrying cost divided
  by absolute quantity to an increment of 1e-18 currency units per contract
  using half-even rounding. A flat position has no average. Never reconstruct
  carrying cost from the stored average. Keep direction in the signed quantity.
- For a partial close, allocate the remaining basis proportionally to the
  closed quantity. Round the allocation once to a quantum of 1e-18 in the
  position currency using half-even rounding, then subtract that amount from
  the stored basis. For a full close, consume the entire remaining basis.
  Apply the same close rule to the closing leg of reversals and settlements.
  Start the new position's basis from the opening leg of a reversal.
- Derive realized PnL and journal lines from the same allocated cost and cash
  amounts. Validate that all persisted amounts are representable and that
  journal lines sum to zero per currency before commit. Require exact
  representability at the ledger scale for each economic cash leg, including
  both legs of a reversal even if their sum is representable. Apply the same
  requirement to fees, rebates, and payouts until a separate reviewed policy
  covers them. The reporting average and carrying-cost allocation use the
  explicit rounding rules above.
- Link settlement corrections to the immutable original settlement posting and
  its versioned pre-settlement position inputs. Use the basis actually consumed
  by that posting and compute a delta against its recorded proceeds, including
  any already-applied corrections. A payout-only correction must leave the
  position-cost account cleared. Across migration, retain the original posting
  and its projection version. If the historical inputs cannot be recovered,
  hold the correction for reconciliation.
- Use explicit Decimal arithmetic independent of caller context. Compute the
  proportional allocation with one rounding step, including at half-even tie
  boundaries. Preserve the source fill values and event lineage for replay.

## Alternatives Considered

- Store a rounded average as the sole basis. This requires fewer schema changes
  but cannot recover the original carrying cost on final close.
- Widen average entry price precision. This postpones divergence and cannot
  represent repeating averages exactly at any finite scale.
- Reconstruct carrying cost from the journal for each fill. This can recover
  the basis, but requires a transactional read of historical postings or a
  separate materialized aggregate for every fill.

## Consequences and Migration

Approval requires updating the architecture and engineering exception for
portfolio-derived allocation and adding the carrying-cost field to the
canonical position and database specifications. A migration must use an
auditable replay or journal-derived backfill for existing positions. An
unverifiable backfill must fail without deriving basis from the rounded
average. Version the changed projection semantics so existing replay results
retain their meaning.

## Acceptance Tests

- Round trip the example above through PostgreSQL. Closing the position must
  consume all 0.70 of basis without a residual journal balance.
- Demonstrate conservation across partial closes, a final close, a reversal,
  and a settlement. Include half-even ties and both position directions.
- Reject a reversal with two cash legs of 5e-19 even when the total is 1e-18.
- Round trip a settlement and a payout correction. Verify that the position
  cost account clears at settlement and stays cleared after the correction.
- Verify that an unrepresentable cash or journal amount rejects the entire
  transaction, including its fill claim, and that duplicate fills leave the
  balances and journal unchanged.
- Verify exact per-currency journal balancing after reading the committed
  amounts back from PostgreSQL and identical outputs on deterministic replay.
