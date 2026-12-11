"""Verify legacy position basis against the journal before promotion."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Final

from pmrp.portfolio.carrying_cost import (
    ledger_arithmetic_context,
    reporting_average,
    require_ledger_amount,
)
from pmrp.portfolio.errors import PortfolioProjectionError
from pmrp.portfolio.journal import (
    ACCOUNT_CASH,
    ACCOUNT_FEES_PAID,
    ACCOUNT_POSITION_COST,
    ACCOUNT_REALIZED_TRADING_PNL,
    ACCOUNT_REBATES_RECEIVED,
    FILL_REFERENCE_TYPE,
    derive_fill_journal_entry_id_from_fill_id,
)
from pmrp.schemas.enums import Side
from pmrp.schemas.events import PositionChangedEvent
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.numeric import Money
from pmrp.schemas.orders import Fill
from pmrp.schemas.portfolio import AccountingJournalEntry, Position, PositionV2
from pmrp.schemas.serialization import canonical_sha256

POSITION_BACKFILL_MAX_POSTINGS: Final = 1024
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class LegacyFillPosting:
    """One durable legacy position transition and its immutable journal entry."""

    event: PositionChangedEvent
    journal: AccountingJournalEntry
    original_fill: Fill


@dataclass(frozen=True, slots=True)
class VerifiedPositionBackfill:
    """Position promotion and an audit pointer for its complete evidence chain."""

    position: PositionV2
    last_legacy_event_id: EventId
    posting_count: int
    evidence_sha256: str


def verify_legacy_position_basis(
    position: Position,
    postings: tuple[LegacyFillPosting, ...],
) -> VerifiedPositionBackfill:
    """Verify a complete legacy fill history without consulting its reporting average."""

    if not isinstance(position, Position):
        raise PortfolioProjectionError("carrying cost backfill requires a legacy position")
    if not postings or len(postings) > POSITION_BACKFILL_MAX_POSTINGS:
        raise PortfolioProjectionError(
            "legacy position evidence is missing or exceeds the lookup limit"
        )
    if len(postings) != position.aggregate_version:
        raise PortfolioProjectionError("legacy position history does not cover every version")

    currency = position.realized_pnl.currency
    evidence: list[dict[str, str]] = []
    seen: set[str] = set()
    prior: Position | None = None
    signed_basis = _ZERO
    with localcontext(ledger_arithmetic_context()):
        for version, posting in enumerate(postings, start=1):
            event = posting.event
            journal = posting.journal
            after = _validate_posting(posting, prior=prior, version=version, currency=currency)
            if journal.journal_entry_id in seen:
                raise PortfolioProjectionError("legacy position history repeats a posting")
            seen.add(journal.journal_entry_id)
            signed_basis += _check_journal_projection(
                posting, prior=prior, signed_basis=signed_basis, currency=currency
            )
            require_ledger_amount(signed_basis, "historical carrying cost")
            require_ledger_amount(after.quantity, "historical quantity")
            if (
                (after.quantity == 0 and signed_basis != 0)
                or (after.quantity > 0 and signed_basis < 0)
                or (after.quantity < 0 and signed_basis > 0)
            ):
                raise PortfolioProjectionError("legacy position cost account does not reconcile")
            prior = after
            evidence.append(
                {
                    "event_id": str(event.envelope.event_id),
                    "event_hash": canonical_sha256(event),
                    "journal_id": journal.journal_entry_id,
                    "journal_hash": canonical_sha256(journal),
                    "original_fill_hash": canonical_sha256(posting.original_fill),
                }
            )
        if not _same_legacy_projection(prior, position):
            raise PortfolioProjectionError(
                "legacy position history does not reach the current projection"
            )
        basis = signed_basis.copy_abs()
        average = reporting_average(basis, open_quantity=position.quantity.copy_abs())

    return VerifiedPositionBackfill(
        position=PositionV2.model_validate(
            {
                **position.model_dump(),
                "carrying_cost": Money(amount=basis, currency=currency),
                "average_entry_price": average,
                "aggregate_version": position.aggregate_version + 1,
            }
        ),
        last_legacy_event_id=postings[-1].event.envelope.event_id,
        posting_count=len(evidence),
        evidence_sha256=canonical_sha256(
            {"algorithm": "pmrp.legacy_position_basis.v1", "postings": evidence}
        ),
    )


def _validate_posting(
    posting: LegacyFillPosting, *, prior: Position | None, version: int, currency: str
) -> Position:
    event, journal = posting.event, posting.journal
    fill = posting.original_fill
    after = event.current_position
    envelope = event.envelope
    if (
        not isinstance(event, PositionChangedEvent)
        or not _same_legacy_projection(event.previous_position, prior)
        or after.aggregate_version != version
        or after.last_updated_at != journal.occurred_at
        or envelope.occurred_at != journal.occurred_at
        or (prior is not None and prior.last_updated_at > journal.occurred_at)
        or envelope.replay_session_id is not None
        or envelope.simulation_session_id is not None
        or envelope.causation_id != journal.source_event_id
        or event.source_fill_id is None
        or journal.reference_type != FILL_REFERENCE_TYPE
        or journal.reference_id != event.source_fill_id
        or fill.fill_id != event.source_fill_id
        or fill.exchange != after.exchange
        or fill.account_id != after.account_id
        or fill.market_id != after.market_id
        or fill.contract_id != after.contract_id
        or fill.outcome_id != after.outcome_id
        or fill.exchange_occurred_at != journal.occurred_at
        or journal.journal_entry_id
        != derive_fill_journal_entry_id_from_fill_id(event.source_fill_id)
    ):
        raise PortfolioProjectionError("legacy position has unverifiable fill posting lineage")
    for money in (
        after.realized_pnl,
        after.unrealized_pnl,
        after.fees_paid,
        after.rebates_received,
    ):
        if money.currency != currency:
            raise PortfolioProjectionError("legacy position history uses multiple currencies")
        require_ledger_amount(money.amount, "historical projection amount")
    return after


def _same_legacy_projection(left: Position | None, right: Position | None) -> bool:
    if left is None or right is None:
        return left is right
    # Historical event averages may have more digits than the materialized row.
    return left.model_dump(exclude={"average_entry_price"}) == right.model_dump(
        exclude={"average_entry_price"}
    )


def _check_journal_projection(
    posting: LegacyFillPosting, *, prior: Position | None, signed_basis: Decimal, currency: str
) -> Decimal:
    totals: dict[str, Decimal] = {}
    cost_legs = []
    for line in posting.journal.lines:
        if line.currency != currency:
            raise PortfolioProjectionError("legacy position journal uses a different currency")
        require_ledger_amount(line.amount, "historical journal line")
        totals[line.account_code] = totals.get(line.account_code, _ZERO) + line.amount
        if line.account_code == ACCOUNT_POSITION_COST:
            cost_legs.append(line.amount)
    if ACCOUNT_POSITION_COST not in totals or sum(totals.values(), _ZERO):
        raise PortfolioProjectionError(
            "legacy position journal has missing or unbalanced cost postings"
        )
    after = posting.event.current_position
    _check_economic_legs(
        posting.original_fill,
        tuple((line.account_code, line.amount) for line in posting.journal.lines),
        tuple(cost_legs),
        before_quantity=prior.quantity if prior else _ZERO,
        after_quantity=after.quantity,
        signed_basis=signed_basis,
        currency=currency,
    )
    if (
        after.realized_pnl.amount - (prior.realized_pnl.amount if prior else _ZERO)
        != -totals.get(ACCOUNT_REALIZED_TRADING_PNL, _ZERO)
        or after.fees_paid.amount - (prior.fees_paid.amount if prior else _ZERO)
        != totals.get(ACCOUNT_FEES_PAID, _ZERO)
        or after.rebates_received.amount - (prior.rebates_received.amount if prior else _ZERO)
        != -totals.get(ACCOUNT_REBATES_RECEIVED, _ZERO)
    ):
        raise PortfolioProjectionError(
            "legacy position journal does not match projected accounting"
        )
    return totals[ACCOUNT_POSITION_COST]


def _check_economic_legs(
    fill: Fill,
    actual: tuple[tuple[str, Decimal], ...],
    cost_legs: tuple[Decimal, ...],
    *,
    before_quantity: Decimal,
    after_quantity: Decimal,
    signed_basis: Decimal,
    currency: str,
) -> None:
    require_ledger_amount(fill.quantity, "original fill quantity")
    require_ledger_amount(fill.price, "original fill price")
    direction = Decimal(1) if fill.side == Side.BUY else Decimal(-1)
    if after_quantity != before_quantity + direction * fill.quantity:
        raise PortfolioProjectionError("legacy quantity change does not match the original fill")
    closing = (
        min(before_quantity.copy_abs(), fill.quantity) if before_quantity * direction < 0 else _ZERO
    )
    opening = fill.quantity - closing
    closing_value, opening_value = closing * fill.price, opening * fill.price
    require_ledger_amount(closing_value, "original closing cash leg")
    require_ledger_amount(opening_value, "original opening cash leg")
    fee = _original_money(fill.fee, currency)
    rebate = _original_money(fill.rebate, currency)
    if len(cost_legs) != int(bool(closing)) + int(bool(opening)):
        raise PortfolioProjectionError("legacy journal does not match the original economic legs")
    expected = [(ACCOUNT_CASH, -direction * (closing_value + opening_value))]
    if closing:
        closed_basis = cost_legs[0]
        if (
            (closing == before_quantity.copy_abs() and closed_basis != -signed_basis)
            or closed_basis * signed_basis > 0
            or closed_basis.copy_abs() > signed_basis.copy_abs()
        ):
            raise PortfolioProjectionError(
                "legacy close does not reconcile the prior position basis"
            )
        expected.extend(
            (
                (ACCOUNT_POSITION_COST, closed_basis),
                (ACCOUNT_REALIZED_TRADING_PNL, direction * closing_value - closed_basis),
            )
        )
    if opening:
        expected.append((ACCOUNT_POSITION_COST, direction * opening_value))
    if fee:
        expected.extend(((ACCOUNT_CASH, -fee), (ACCOUNT_FEES_PAID, fee)))
    if rebate:
        expected.extend(((ACCOUNT_CASH, rebate), (ACCOUNT_REBATES_RECEIVED, -rebate)))
    if actual != tuple(expected):
        raise PortfolioProjectionError("legacy journal does not match the individual economic legs")


def _original_money(value: Money | None, currency: str) -> Decimal:
    if value is None:
        return _ZERO
    if value.currency != currency:
        raise PortfolioProjectionError("original fill uses a different currency")
    require_ledger_amount(value.amount, "original fill fee or rebate")
    return value.amount
