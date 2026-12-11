"""Exact payout corrections based on immutable settlement postings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext

from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, require_ledger_amount
from pmrp.portfolio.errors import PortfolioProjectionError
from pmrp.portfolio.journal import ACCOUNT_CASH, ACCOUNT_POSITION_COST, ACCOUNT_SETTLEMENT_PNL
from pmrp.portfolio.settlement import (
    SETTLEMENT_REFERENCE_TYPE,
    derive_settlement_correction_journal_entry_id,
    derive_settlement_journal_entry_id,
)
from pmrp.schemas.events import PositionChangedEvent, PositionChangedEventV2
from pmrp.schemas.identifiers import EventId, SettlementId
from pmrp.schemas.numeric import Money
from pmrp.schemas.portfolio import (
    AccountingJournalEntry,
    JournalLine,
    Position,
    PositionV2,
    Settlement,
    SettlementStatus,
)

_ZERO = Decimal(0)
_ACCOUNTS = frozenset({ACCOUNT_CASH, ACCOUNT_POSITION_COST, ACCOUNT_SETTLEMENT_PNL})


@dataclass(frozen=True, slots=True)
class SettlementPosting:
    """One already-applied settlement and its unmodified journal."""

    settlement: Settlement
    journal: AccountingJournalEntry


@dataclass(frozen=True, slots=True)
class SettlementPayoutCorrection:
    """Exact deltas and the posting history they depend on."""

    original_journal_entry_id: str
    previous_journal_entry_id: str
    original_position_event_id: EventId
    original_position_schema_version: int
    cash_delta: Money
    realized_pnl_delta: Money
    previous_realized_pnl: Money


@dataclass(frozen=True, slots=True)
class SettlementCorrectionProjection:
    """Exact position and journal changes derived from the recorded posting history."""

    position: PositionV2
    journal_entry: AccountingJournalEntry
    correction: SettlementPayoutCorrection


@dataclass(frozen=True, slots=True)
class _PostedPayoutHistory:
    position: Position | PositionV2
    previous: SettlementPosting
    proceeds: Decimal
    previous_realized: Decimal
    settlement_ids: frozenset[SettlementId]


def validate_settlement_payout_history(
    *,
    original: SettlementPosting,
    original_position_event: PositionChangedEvent | PositionChangedEventV2,
    prior_corrections: tuple[SettlementPosting, ...],
) -> None:
    """Reject invalid historical postings before acknowledging a redelivery."""

    with localcontext(ledger_arithmetic_context()):
        _read_posted_history(original, original_position_event, prior_corrections)


def calculate_settlement_payout_correction(
    *,
    original: SettlementPosting,
    original_position_event: PositionChangedEvent | PositionChangedEventV2,
    prior_corrections: tuple[SettlementPosting, ...],
    corrected_settlement: Settlement,
) -> SettlementPayoutCorrection:
    """Calculate a payout-only delta from a contiguous history of actual postings."""

    with localcontext(ledger_arithmetic_context()):
        history = _read_posted_history(original, original_position_event, prior_corrections)
        position = history.position
        currency = position.realized_pnl.currency
        _validate_correction_successor(history.previous.settlement, corrected_settlement)
        if corrected_settlement.settlement_id in history.settlement_ids:
            raise PortfolioProjectionError("settlement correction history repeats a settlement")
        payout = corrected_settlement.payout_per_unit
        assert payout is not None
        require_ledger_amount(payout, "corrected payout per unit")
        corrected_proceeds = (
            position.quantity * payout
            if position.outcome_id in corrected_settlement.winning_outcome_ids
            else _ZERO
        )
        require_ledger_amount(corrected_proceeds, "corrected settlement proceeds")
        delta = corrected_proceeds - history.proceeds
        require_ledger_amount(delta, "settlement payout correction")
        money_delta = Money(amount=delta, currency=currency)
    return SettlementPayoutCorrection(
        original_journal_entry_id=original.journal.journal_entry_id,
        previous_journal_entry_id=history.previous.journal.journal_entry_id,
        original_position_event_id=original_position_event.envelope.event_id,
        original_position_schema_version=original_position_event.envelope.schema_version,
        cash_delta=money_delta,
        realized_pnl_delta=money_delta,
        previous_realized_pnl=Money(amount=history.previous_realized, currency=currency),
    )


def _read_posted_history(
    original: SettlementPosting,
    original_position_event: PositionChangedEvent | PositionChangedEventV2,
    prior_corrections: tuple[SettlementPosting, ...],
) -> _PostedPayoutHistory:
    event = original_position_event
    position = event.previous_position
    settled_position = event.current_position
    settlement = original.settlement
    journal = original.journal
    if (
        position is None
        or not position.quantity
        or settled_position.quantity
        or settled_position.aggregate_version != position.aggregate_version + 1
        or event.source_fill_id is not None
        or event.envelope.causation_id != journal.source_event_id
        or settled_position.last_updated_at != journal.occurred_at
        or settled_position.last_updated_at < position.last_updated_at
        or settlement.status is not SettlementStatus.SETTLED
        or settlement.exchange != position.exchange
        or settlement.market_id != position.market_id
    ):
        raise PortfolioProjectionError("cannot verify the original settlement position history")

    currency = position.realized_pnl.currency
    require_ledger_amount(position.quantity, "recorded settlement quantity")
    recorded = _posting_amounts(
        original,
        journal_id=derive_settlement_journal_entry_id(position, settlement),
        currency=currency,
    )
    require_ledger_amount(position.realized_pnl.amount, "pre-settlement realized PnL")
    require_ledger_amount(settled_position.realized_pnl.amount, "post-settlement realized PnL")
    if (
        settled_position.realized_pnl.currency != currency
        or settled_position.realized_pnl.amount - position.realized_pnl.amount
        != -recorded[ACCOUNT_SETTLEMENT_PNL]
    ):
        raise PortfolioProjectionError("original journal does not match posted realized PnL")
    if isinstance(event, PositionChangedEventV2):
        assert event.previous_position is not None
        basis = event.previous_position.carrying_cost.amount
        require_ledger_amount(basis, "recorded carrying cost")
        signed_basis = basis if position.quantity > 0 else -basis
        if recorded[ACCOUNT_POSITION_COST] != -signed_basis:
            raise PortfolioProjectionError("original journal did not clear verified basis")

    proceeds = recorded[ACCOUNT_CASH]
    previous = original
    seen_settlement_ids = {original.settlement.settlement_id}
    for posting in prior_corrections:
        _validate_correction_successor(previous.settlement, posting.settlement)
        if posting.settlement.settlement_id in seen_settlement_ids:
            raise PortfolioProjectionError("settlement correction history repeats a settlement")
        seen_settlement_ids.add(posting.settlement.settlement_id)
        amounts = _posting_amounts(
            posting,
            journal_id=derive_settlement_correction_journal_entry_id(
                original_position=position,
                previous_settlement=previous.settlement,
                corrected_settlement=posting.settlement,
            ),
            currency=currency,
        )
        if amounts[ACCOUNT_POSITION_COST]:
            raise PortfolioProjectionError("prior payout correction changed position cost")
        proceeds += amounts[ACCOUNT_CASH]
        require_ledger_amount(proceeds, "previous settlement proceeds")
        previous = posting

    previous_realized = settled_position.realized_pnl.amount + (proceeds - recorded[ACCOUNT_CASH])
    require_ledger_amount(previous_realized, "previous realized PnL")
    return _PostedPayoutHistory(
        position, previous, proceeds, previous_realized, frozenset(seen_settlement_ids)
    )


def project_settlement_payout_correction(
    *,
    position: PositionV2,
    original: SettlementPosting,
    original_position_event: PositionChangedEvent | PositionChangedEventV2,
    prior_corrections: tuple[SettlementPosting, ...],
    corrected_settlement: Settlement,
    source_event_id: EventId,
    created_at: datetime,
) -> SettlementCorrectionProjection:
    """Project a verified flat position and a payout-only journal delta."""

    accounted = original_position_event.current_position
    previous = prior_corrections[-1] if prior_corrections else original
    if (
        not isinstance(position, PositionV2)
        or position.quantity
        or position.carrying_cost.amount
        or position.position_id != accounted.position_id
        or position.exchange != accounted.exchange
        or position.account_id != accounted.account_id
        or position.market_id != accounted.market_id
        or position.contract_id != accounted.contract_id
        or position.outcome_id != accounted.outcome_id
        or position.aggregate_version != accounted.aggregate_version + len(prior_corrections)
        or position.last_updated_at != previous.journal.occurred_at
    ):
        raise PortfolioProjectionError("current position does not match posted settlement history")
    correction = calculate_settlement_payout_correction(
        original=original,
        original_position_event=original_position_event,
        prior_corrections=prior_corrections,
        corrected_settlement=corrected_settlement,
    )
    if position.realized_pnl != correction.previous_realized_pnl:
        raise PortfolioProjectionError("current realized PnL does not match posted history")
    currency = correction.cash_delta.currency
    occurred_at = corrected_settlement.settled_at
    assert occurred_at is not None
    with localcontext(ledger_arithmetic_context()):
        realized_pnl = position.realized_pnl.amount + correction.realized_pnl_delta.amount
        require_ledger_amount(realized_pnl, "corrected cumulative realized PnL")
        journal = AccountingJournalEntry(
            journal_entry_id=derive_settlement_correction_journal_entry_id(
                original_position=accounted,
                previous_settlement=previous.settlement,
                corrected_settlement=corrected_settlement,
            ),
            occurred_at=occurred_at,
            source_event_id=source_event_id,
            reference_type=SETTLEMENT_REFERENCE_TYPE,
            reference_id=corrected_settlement.settlement_id,
            lines=(
                JournalLine(
                    account_code=ACCOUNT_CASH,
                    amount=correction.cash_delta.amount,
                    currency=currency,
                    description="Settlement correction cash delta.",
                ),
                JournalLine(
                    account_code=ACCOUNT_POSITION_COST,
                    amount=_ZERO,
                    currency=currency,
                    description="Settlement correction leaves position cost cleared.",
                ),
                JournalLine(
                    account_code=ACCOUNT_SETTLEMENT_PNL,
                    amount=-correction.realized_pnl_delta.amount,
                    currency=currency,
                    description="Settlement correction PnL delta.",
                ),
            ),
            description=f"Settlement payout correction for {position.position_id}.",
            created_at=created_at,
        )
    updated = PositionV2.model_validate(
        {
            **position.model_dump(),
            "realized_pnl": Money(amount=realized_pnl, currency=currency),
            "last_updated_at": occurred_at,
            "aggregate_version": position.aggregate_version + 1,
        }
    )
    return SettlementCorrectionProjection(updated, journal, correction)


def _posting_amounts(
    posting: SettlementPosting, *, journal_id: str, currency: str
) -> dict[str, Decimal]:
    journal = posting.journal
    if (
        journal.journal_entry_id != journal_id
        or journal.reference_type != SETTLEMENT_REFERENCE_TYPE
        or journal.reference_id != posting.settlement.settlement_id
        or journal.occurred_at != posting.settlement.settled_at
    ):
        raise PortfolioProjectionError("settlement posting lineage does not match its journal")
    amounts: dict[str, Decimal] = {}
    for line in journal.lines:
        if line.currency != currency or line.account_code not in _ACCOUNTS:
            raise PortfolioProjectionError("settlement journal has unexpected accounts or currency")
        if line.account_code in amounts:
            raise PortfolioProjectionError("settlement journal repeats an account")
        require_ledger_amount(line.amount, "settlement journal line")
        amounts[line.account_code] = line.amount
    if amounts.keys() != _ACCOUNTS or sum(amounts.values(), _ZERO):
        raise PortfolioProjectionError("settlement journal is incomplete or unbalanced")
    return amounts


def _validate_correction_successor(previous: Settlement, successor: Settlement) -> None:
    if (
        successor.status is not SettlementStatus.CORRECTED
        or successor.correction_of_settlement_id != previous.settlement_id
        or successor.settlement_id == previous.settlement_id
        or successor.exchange != previous.exchange
        or successor.market_id != previous.market_id
        or successor.settled_at is None
        or previous.settled_at is None
        or successor.settled_at < previous.settled_at
    ):
        raise PortfolioProjectionError("settlement correction history is not contiguous")
