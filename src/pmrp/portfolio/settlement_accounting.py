"""Atomic accounting for an already-recorded settlement on one position."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import localcontext
from typing import Final, Protocol

from pmrp.clock import Clock
from pmrp.portfolio.balances import apply_journal_to_cash_balance
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, require_ledger_amount
from pmrp.portfolio.errors import PortfolioProjectionError
from pmrp.portfolio.events import PortfolioCanonicalEvent, PortfolioEventFactory
from pmrp.portfolio.settlement import (
    apply_settlement_to_position_v2,
    build_settlement_journal_entry_v2,
    derive_settlement_correction_journal_entry_id,
    derive_settlement_journal_entry_id,
)
from pmrp.portfolio.settlement_corrections import (
    SettlementPosting,
    project_settlement_payout_correction,
    validate_settlement_payout_history,
)
from pmrp.portfolio.workflow import PortfolioEventStore, PortfolioEventUnitOfWork
from pmrp.schemas.events import (
    CashBalanceChangedEvent,
    PositionChangedEvent,
    PositionChangedEventV2,
)
from pmrp.schemas.identifiers import AccountId, CorrelationId, EventId, PositionId, SettlementId
from pmrp.schemas.numeric import validate_currency
from pmrp.schemas.portfolio import (
    AccountingJournalEntry,
    CashBalance,
    Position,
    PositionV2,
    Settlement,
)

_MAX_CORRECTION_STEPS: Final = 64
_MAX_CORRECTION_CHILDREN: Final = 128


class _PositionStore(Protocol):
    async def get_for_update(self, position_id: PositionId) -> Position | PositionV2 | None: ...

    async def save(self, position: PositionV2, *, expected_version: int) -> None: ...


class _SettlementStore(Protocol):
    async def get(self, settlement_id: SettlementId) -> Settlement | None: ...

    async def list_corrections(
        self, settlement_id: SettlementId, *, limit: int
    ) -> tuple[Settlement, ...]: ...


class _JournalStore(Protocol):
    async def get(self, journal_entry_id: str) -> AccountingJournalEntry | None: ...

    async def add(self, journal_entry: AccountingJournalEntry) -> None: ...


class _VersionedCashBalance(Protocol):
    @property
    def balance(self) -> CashBalance: ...

    @property
    def aggregate_version(self) -> int: ...


class _CashStore(Protocol):
    async def get_by_account_currency_record(
        self, *, exchange: str, account_id: AccountId, currency: str
    ) -> _VersionedCashBalance | None: ...

    async def save(self, balance: CashBalance, *, expected_version: int) -> None: ...


class SettlementAccountingUnitOfWork(PortfolioEventUnitOfWork, Protocol):
    """Repositories sharing one settlement accounting transaction."""

    @property
    def positions(self) -> _PositionStore: ...

    @property
    def settlements(self) -> _SettlementStore: ...

    @property
    def journal_entries(self) -> _JournalStore: ...

    @property
    def cash_balances(self) -> _CashStore: ...


class _PositionEvidenceStore(PortfolioEventStore, Protocol):
    async def get_position_change(
        self, event_id: EventId
    ) -> PositionChangedEvent | PositionChangedEventV2 | None: ...


class SettlementCorrectionUnitOfWork(SettlementAccountingUnitOfWork, Protocol):
    @property
    def canonical_events(self) -> _PositionEvidenceStore: ...


@dataclass(frozen=True, slots=True)
class SettlementPostingResult:
    """The original journal is returned even when a posting is retried."""

    journal_entry: AccountingJournalEntry
    applied: bool


@dataclass(frozen=True, slots=True)
class SettlementAccountingWorkflow:
    """Commit position, cash, journal, canonical event and outbox changes together."""

    unit_of_work_factory: Callable[[], SettlementAccountingUnitOfWork]
    event_factory: PortfolioEventFactory
    clock: Clock

    async def apply(
        self,
        *,
        position_id: PositionId,
        settlement_id: SettlementId,
        currency: str,
        source_event_id: EventId,
        correlation_id: CorrelationId | None = None,
    ) -> SettlementPostingResult:
        """Post a settlement. The source event must identify this individual posting."""

        currency = validate_currency(currency)
        async with self.unit_of_work_factory() as unit:
            previous = await unit.positions.get_for_update(position_id)
            if not isinstance(previous, PositionV2):
                raise PortfolioProjectionError(
                    "settlement accounting requires verified position basis"
                )
            if previous.carrying_cost.currency != currency:
                raise PortfolioProjectionError("settlement currency does not match the position")
            settlement = await unit.settlements.get(settlement_id)
            if settlement is None:
                raise PortfolioProjectionError(
                    "settlement accounting requires a recorded settlement"
                )
            journal_id = derive_settlement_journal_entry_id(previous, settlement)
            original = await unit.journal_entries.get(journal_id)
            if original is not None:
                return SettlementPostingResult(original, applied=False)

            projection = apply_settlement_to_position_v2(
                position=previous, settlement=settlement, currency=currency
            )
            journal = build_settlement_journal_entry_v2(
                position=previous,
                settlement=settlement,
                currency=currency,
                source_event_id=source_event_id,
                created_at=self.clock.now(),
            )
            position_event = self.event_factory.build_position_changed_event_v2(
                current_position=projection.position,
                previous_position=previous,
                correlation_id=correlation_id,
                causation_id=source_event_id,
            )
            events: list[PortfolioCanonicalEvent] = [position_event]
            await unit.positions.save(
                projection.position, expected_version=previous.aggregate_version
            )
            if projection.settlement_accounting.cash_delta.amount:
                events.append(
                    await _update_settlement_cash(
                        unit.cash_balances,
                        event_factory=self.event_factory,
                        position=previous,
                        journal=journal,
                        currency=currency,
                        reason="settlement",
                        correlation_id=position_event.envelope.correlation_id,
                    )
                )
            await unit.journal_entries.add(journal)
            await unit.canonical_events.add_events(events)
            await unit.outbox_messages.add_events(events)
            await unit.commit()
            return SettlementPostingResult(journal, applied=True)


@dataclass(frozen=True, slots=True)
class SettlementCorrectionWorkflow:
    """Post a payout correction against the latest recorded position history."""

    unit_of_work_factory: Callable[[], SettlementCorrectionUnitOfWork]
    event_factory: PortfolioEventFactory
    clock: Clock

    async def apply(
        self,
        *,
        position_id: PositionId,
        original_settlement_id: SettlementId,
        original_position_event_id: EventId,
        corrected_settlement_id: SettlementId,
        source_event_id: EventId,
        correlation_id: CorrelationId | None = None,
    ) -> SettlementPostingResult:
        """Resolve immutable posting evidence and publish all effects in one transaction."""

        async with self.unit_of_work_factory() as unit:
            position = await unit.positions.get_for_update(position_id)
            if not isinstance(position, PositionV2):
                raise PortfolioProjectionError(
                    "settlement correction requires verified position basis"
                )
            event = await unit.canonical_events.get_position_change(original_position_event_id)
            if event is None or event.current_position.position_id != position_id:
                raise PortfolioProjectionError("original settlement position event is unavailable")
            original = await unit.settlements.get(original_settlement_id)
            if original is None:
                raise PortfolioProjectionError("original settlement is unavailable")
            original_journal = await unit.journal_entries.get(
                derive_settlement_journal_entry_id(position, original)
            )
            if (
                original_journal is None
                or original_journal.source_event_id != event.envelope.causation_id
            ):
                raise PortfolioProjectionError(
                    "original settlement journal is unavailable or unlinked"
                )
            root = SettlementPosting(original, original_journal)
            prior = await _posted_correction_history(unit, position, root)
            for posting in prior:
                if posting.settlement.settlement_id == corrected_settlement_id:
                    validate_settlement_payout_history(
                        original=root, original_position_event=event, prior_corrections=prior
                    )
                    return SettlementPostingResult(posting.journal, applied=False)
            if len(prior) == _MAX_CORRECTION_STEPS:
                raise PortfolioProjectionError("settlement correction history is at capacity")
            corrected = await unit.settlements.get(corrected_settlement_id)
            if corrected is None:
                raise PortfolioProjectionError("corrected settlement is unavailable")
            projection = project_settlement_payout_correction(
                position=position,
                original=root,
                original_position_event=event,
                prior_corrections=prior,
                corrected_settlement=corrected,
                source_event_id=source_event_id,
                created_at=self.clock.now(),
            )
            journal = projection.journal_entry
            evidence = projection.correction
            position_event = self.event_factory.build_position_changed_event_v2(
                current_position=projection.position,
                previous_position=position,
                correlation_id=correlation_id,
                causation_id=source_event_id,
                attributes={
                    "original_position_event_id": evidence.original_position_event_id,
                    "original_position_schema_version": evidence.original_position_schema_version,
                    "original_settlement_journal_id": evidence.original_journal_entry_id,
                    "previous_settlement_journal_id": evidence.previous_journal_entry_id,
                },
            )
            events: list[PortfolioCanonicalEvent] = [position_event]
            await unit.positions.save(
                projection.position, expected_version=position.aggregate_version
            )
            if evidence.cash_delta.amount:
                events.append(
                    await _update_settlement_cash(
                        unit.cash_balances,
                        event_factory=self.event_factory,
                        position=position,
                        journal=journal,
                        currency=evidence.cash_delta.currency,
                        reason="settlement_correction",
                        correlation_id=position_event.envelope.correlation_id,
                    )
                )
            await unit.journal_entries.add(journal)
            await unit.canonical_events.add_events(events)
            await unit.outbox_messages.add_events(events)
            await unit.commit()
            return SettlementPostingResult(journal, applied=True)


async def _posted_correction_history(
    unit: SettlementCorrectionUnitOfWork,
    position: PositionV2,
    original: SettlementPosting,
) -> tuple[SettlementPosting, ...]:
    history: list[SettlementPosting] = []
    previous = original.settlement
    seen = {previous.settlement_id}
    for _ in range(_MAX_CORRECTION_STEPS + 1):
        candidates = await unit.settlements.list_corrections(
            previous.settlement_id, limit=_MAX_CORRECTION_CHILDREN + 1
        )
        if len(candidates) > _MAX_CORRECTION_CHILDREN:
            raise PortfolioProjectionError("settlement correction history exceeds the lookup limit")
        successor: SettlementPosting | None = None
        for candidate in candidates:
            journal = await unit.journal_entries.get(
                derive_settlement_correction_journal_entry_id(
                    original_position=position,
                    previous_settlement=previous,
                    corrected_settlement=candidate,
                )
            )
            if journal is None:
                continue
            if successor is not None or candidate.settlement_id in seen:
                raise PortfolioProjectionError(
                    "settlement correction history has ambiguous postings"
                )
            successor = SettlementPosting(candidate, journal)
        if successor is None:
            return tuple(history)
        history.append(successor)
        previous = successor.settlement
        seen.add(previous.settlement_id)
    raise PortfolioProjectionError("settlement correction history exceeds the lookup limit")


async def _update_settlement_cash(
    store: _CashStore,
    *,
    event_factory: PortfolioEventFactory,
    position: PositionV2,
    journal: AccountingJournalEntry,
    currency: str,
    reason: str,
    correlation_id: CorrelationId,
) -> CashBalanceChangedEvent:
    cash = await store.get_by_account_currency_record(
        exchange=position.exchange, account_id=position.account_id, currency=currency
    )
    if cash is None:
        raise PortfolioProjectionError("settlement payout requires an existing cash balance")
    with localcontext(ledger_arithmetic_context()):
        updated = apply_journal_to_cash_balance(cash.balance, journal).balance
    require_ledger_amount(updated.available, "available balance")
    require_ledger_amount(updated.total, "total balance")
    await store.save(updated, expected_version=cash.aggregate_version)
    return event_factory.build_cash_balance_changed_event(
        current_balance=updated,
        previous_balance=cash.balance,
        reason=reason,
        correlation_id=correlation_id,
        causation_id=journal.source_event_id,
    )
