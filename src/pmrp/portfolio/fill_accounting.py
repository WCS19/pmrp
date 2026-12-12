"""Atomic portfolio accounting for an already-observed exchange fill."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import localcontext
from typing import Protocol

from pmrp.clock import Clock
from pmrp.portfolio.balances import apply_journal_to_cash_balance
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, require_ledger_amount
from pmrp.portfolio.errors import PortfolioProjectionError
from pmrp.portfolio.events import PortfolioCanonicalEvent, PortfolioEventFactory
from pmrp.portfolio.journal import build_fill_journal_entry, derive_fill_journal_entry_id
from pmrp.portfolio.positions import apply_fill_to_position_v2
from pmrp.portfolio.workflow import PortfolioEventUnitOfWork
from pmrp.schemas.events import CashBalanceChangedEvent
from pmrp.schemas.identifiers import AccountId, ContractId, CorrelationId, EventId
from pmrp.schemas.orders import Fill
from pmrp.schemas.portfolio import AccountingJournalEntry, CashBalance, Position, PositionV2


class _StoredFill(Protocol):
    @property
    def fill(self) -> Fill: ...

    @property
    def source_event_id(self) -> EventId: ...


class _FillStore(Protocol):
    async def add_once(self, fill: Fill, *, source_event_id: EventId) -> bool: ...

    async def get_by_exchange_key(
        self, *, exchange: str, account_id: AccountId, exchange_fill_id: str
    ) -> _StoredFill | None: ...


class _PositionStore(Protocol):
    async def get_by_contract(
        self, *, exchange: str, account_id: AccountId, contract_id: ContractId
    ) -> Position | PositionV2 | None: ...

    async def add(self, position: PositionV2) -> None: ...

    async def save(self, position: PositionV2, *, expected_version: int) -> None: ...


class _JournalStore(Protocol):
    async def add(self, journal_entry: AccountingJournalEntry) -> None: ...

    async def get_by_source_event(
        self, source_event_id: EventId
    ) -> AccountingJournalEntry | None: ...


class _VersionedCashBalance(Protocol):
    @property
    def balance(self) -> CashBalance: ...

    @property
    def aggregate_version(self) -> int: ...


class FillCashBalanceStore(Protocol):
    async def get_by_account_currency_record(
        self, *, exchange: str, account_id: AccountId, currency: str
    ) -> _VersionedCashBalance | None: ...

    async def save(self, balance: CashBalance, *, expected_version: int) -> None: ...


class FillAccountingUnitOfWork(PortfolioEventUnitOfWork, Protocol):
    """Shared transaction boundary for fill and portfolio writes."""

    @property
    def fills(self) -> _FillStore: ...

    @property
    def positions(self) -> _PositionStore: ...

    @property
    def journal_entries(self) -> _JournalStore: ...

    @property
    def cash_balances(self) -> FillCashBalanceStore: ...


@dataclass(frozen=True, slots=True)
class FillAccountingResult:
    """The original journal is returned even when a fill is delivered twice."""

    journal_entry: AccountingJournalEntry
    applied: bool


@dataclass(frozen=True, slots=True)
class FillAccountingWorkflow:
    """Write v2 portfolio effects and publication rows in one transaction."""

    unit_of_work_factory: Callable[[], FillAccountingUnitOfWork]
    event_factory: PortfolioEventFactory
    clock: Clock

    async def apply(
        self,
        fill: Fill,
        *,
        currency: str,
        source_event_id: EventId,
        correlation_id: CorrelationId | None = None,
    ) -> FillAccountingResult:
        async with self.unit_of_work_factory() as unit_of_work:
            result = await self.apply_in_transaction(
                unit_of_work,
                fill,
                currency=currency,
                source_event_id=source_event_id,
                correlation_id=correlation_id,
            )
            if result.applied:
                await unit_of_work.commit()
            return result

    async def apply_in_transaction(
        self,
        unit_of_work: FillAccountingUnitOfWork,
        fill: Fill,
        *,
        currency: str,
        source_event_id: EventId,
        correlation_id: CorrelationId | None = None,
        require_cash_balance: bool = False,
    ) -> FillAccountingResult:
        """Post one fill inside an active transaction. The caller owns commit and rollback."""

        if not await unit_of_work.fills.add_once(fill, source_event_id=source_event_id):
            return await _original_result(unit_of_work, fill)
        previous = await unit_of_work.positions.get_by_contract(
            exchange=fill.exchange, account_id=fill.account_id, contract_id=fill.contract_id
        )
        if isinstance(previous, Position):
            raise PortfolioProjectionError("fill accounting requires verified position basis")
        projection = apply_fill_to_position_v2(previous, fill, currency=currency)
        journal = build_fill_journal_entry(
            fill=fill,
            projection=projection,
            source_event_id=source_event_id,
            created_at=self.clock.now(),
        )
        if previous is None:
            await unit_of_work.positions.add(projection.position)
        else:
            await unit_of_work.positions.save(
                projection.position, expected_version=previous.aggregate_version
            )

        position_event = self.event_factory.build_position_changed_event_v2(
            current_position=projection.position,
            previous_position=previous,
            source_fill_id=fill.fill_id,
            correlation_id=correlation_id,
            causation_id=source_event_id,
        )
        events: list[PortfolioCanonicalEvent] = [position_event]
        cash_event = await self._update_cash(
            unit_of_work,
            fill,
            journal,
            currency=currency,
            correlation_id=position_event.envelope.correlation_id,
            require_cash_balance=require_cash_balance,
        )
        if cash_event is not None:
            events.append(cash_event)

        await unit_of_work.journal_entries.add(journal)
        await unit_of_work.canonical_events.add_events(events)
        await unit_of_work.outbox_messages.add_events(events)
        return FillAccountingResult(journal, applied=True)

    async def _update_cash(
        self,
        unit_of_work: FillAccountingUnitOfWork,
        fill: Fill,
        journal: AccountingJournalEntry,
        *,
        currency: str,
        correlation_id: CorrelationId,
        require_cash_balance: bool,
    ) -> CashBalanceChangedEvent | None:
        previous = await unit_of_work.cash_balances.get_by_account_currency_record(
            exchange=fill.exchange, account_id=fill.account_id, currency=currency
        )
        if previous is None:
            if require_cash_balance:
                raise PortfolioProjectionError("fill accounting requires an existing cash balance")
            return None
        with localcontext(ledger_arithmetic_context()):
            updated = apply_journal_to_cash_balance(previous.balance, journal).balance
        require_ledger_amount(updated.available, "available balance")
        require_ledger_amount(updated.total, "total balance")
        await unit_of_work.cash_balances.save(updated, expected_version=previous.aggregate_version)
        return self.event_factory.build_cash_balance_changed_event(
            current_balance=updated,
            previous_balance=previous.balance,
            reason="fill",
            correlation_id=correlation_id,
            causation_id=journal.source_event_id,
        )


async def _original_result(
    unit_of_work: FillAccountingUnitOfWork, fill: Fill
) -> FillAccountingResult:
    original = await unit_of_work.fills.get_by_exchange_key(
        exchange=fill.exchange, account_id=fill.account_id, exchange_fill_id=fill.exchange_fill_id
    )
    if original is None:
        raise PortfolioProjectionError("duplicate fill could not be resolved")
    journal = await unit_of_work.journal_entries.get_by_source_event(original.source_event_id)
    if journal is None or journal.journal_entry_id != derive_fill_journal_entry_id(original.fill):
        raise PortfolioProjectionError("duplicate fill has no matching accounting journal")
    return FillAccountingResult(journal, applied=False)
