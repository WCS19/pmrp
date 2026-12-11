# Portfolio Accounting

This guide describes the M12 accounting workflows. It does not authorize live
execution or prescribe how an exchange adapter should translate an observation.
The requirements are in [Architecture](01_ARCHITECTURE.md),
[Schemas](03_SCHEMAS.md), and [ADR-0005](adr/0005-portfolio-cost-basis-precision.md).

## Position and Journal Rules

- A positive quantity is long and a negative quantity is short. The verified
  carrying cost in `PositionV2` is nonnegative for either direction. The
  journal's position-cost account uses the direction of the position.
- On a partial close, allocate the remaining cost proportionally and round
  once to the nearest `1e-18` currency units, with ties to even. A final close
  consumes the remainder. A reversal clears the prior basis and posts the
  new opening leg independently.
- Average entry price is a reporting value derived from verified remaining
  cost and absolute quantity. A flat position has neither an average price
  nor remaining basis. Never substitute an average price for ledger basis.
- Realized trading PnL is `(close value - allocated basis) * sign(prior quantity)`,
  where close value and allocated basis are nonnegative. A short opened at
  `0.70` and covered at `0.40` realizes `+0.30` per contract before fees.
  Fees and rebates post independently of trade PnL. Fill and settlement projections
  clear the stored unrealized mark; a separate marked snapshot should supply
  an observed valuation.
- Every journal must balance by currency. Each economic cash leg must fit
  the ledger's `NUMERIC(38,18)` exactly, even if netting could conceal a
  fractional remainder. An unrepresentable amount is held for review.

## Posting and Retry

`FillAccountingWorkflow` accepts an already-observed canonical fill. Its
transaction claims the fill, writes the journal and verified position, and
publishes the associated event and outbox rows. It updates an existing
matching cash projection when available. A repeated exchange fill key
returns the original journal and writes nothing.

`SettlementAccountingWorkflow` posts one recorded settled market against
one verified position. It consumes all remaining basis and posts the signed
payout, if any. A cash-moving settlement or correction requires an existing
matching cash balance. Settlement and correction callers supply a source event
ID for that individual position posting, not a shared market-wide identifier.

`SettlementCorrectionWorkflow` reads the original position evidence and the
current posted chain. It computes the difference between the new payout and
actual cash already posted, updates realized PnL by the same amount, and
leaves the position-cost account cleared. It does not rewrite original
journals. Recover the original journal, original position event, and
predecessor journal IDs from the correction event's audit attributes.
Duplicate requests return the original correction journal after validating
the chain. Hold stale, forked, incomplete, or oversized histories for
reconciliation.

## Legacy Basis and Reconciliation

An existing position with NULL carrying cost remains unverified. Use
`PositionBackfillWorkflow` only with an ordered, complete legacy fill history
and a trusted replay source that can supply original fills before database
rounding. The normalized fill table is not proof of original precision.
The workflow verifies every posting, promotes only the matching locked
legacy version, and commits a v2 position event with a digest of the
evidence and the ordered legacy event IDs needed to reproduce it. It leaves
cash and historical journal rows unchanged. Gaps,
non-fill transitions, inconsistent postings, or unavailable original inputs
must remain on hold. Do not edit the basis column to clear the hold.

Compare open-order IDs, fill IDs, settlement IDs, positions, and cash against
the exchange observations for the same account and time window. Persist
reconciliation results and events through `ReconciliationEventWorkflow`.
Unknown mismatches must keep the trading gate held until reconciled. The
central risk rule also refuses absent, stale, future-dated, or unresolved
reconciliation state. A passing accounting check alone never enables live
execution.

## Verification

Run focused portfolio and risk tests, then the PostgreSQL migration and
transaction checks against a dedicated test database:

```bash
uv run --locked pytest tests/unit/portfolio tests/unit/risk/test_reconciliation.py
uv run --locked pytest -m database
```

For the database command, configure the disposable database described in
[Database](06_DATABASE.md). A skipped database test is not evidence of
transaction rollback or durable idempotency.
