# ADR-0005: Durable Portfolio Cost Basis Precision

- Status: Proposed
- Owners: PMRP maintainers
- Related milestone: M12

## Context

The architecture and engineering specifications require Decimal accounting and
place exchange-specific rounding at adapter boundaries (architecture section
38.3 and engineering sections 16.3-16.4). The implementation plan requires
weighted-average cost (sections 30.3 and 31). The database specification stores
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
  display and reporting. Never reconstruct carrying cost from the stored
  average. Keep position direction in the signed quantity.
- For a partial close, allocate the remaining basis proportionally to the
  closed quantity. Round the allocation once to a quantum of 1e-18 in the
  position currency using half-even rounding, then subtract that amount from
  the stored basis. For a full close, consume the entire remaining basis.
  Apply the same close rule to the closing leg of reversals and settlements.
  Start the new position's basis from the opening leg of a reversal.
- Derive realized PnL and journal lines from the same allocated cost and cash
  amounts. Validate that all persisted amounts are representable and that
  journal lines sum to zero per currency before commit. Reject fill cash,
  fees, rebates, or payouts that cannot be represented at the ledger scale
  until a separate reviewed policy covers them.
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
- Verify that an unrepresentable cash or journal amount rejects the entire
  transaction, including its fill claim, and that duplicate fills leave the
  balances and journal unchanged.
- Verify exact per-currency journal balancing after reading the committed
  amounts back from PostgreSQL and identical outputs on deterministic replay.
