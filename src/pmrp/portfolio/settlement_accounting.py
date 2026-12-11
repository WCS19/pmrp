"""Atomic accounting for an already-recorded settlement on one position."""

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
from pmrp.portfolio.settlement import (
    apply_settlement_to_position_v2,
    build_settlement_journal_entry_v2,
    derive_settlement_journal_entry_id,
)
from pmrp.portfolio.workflow import PortfolioEventUnitOfWork
from pmrp.schemas.identifiers import AccountId, CorrelationId, EventId, PositionId, SettlementId
from pmrp.schemas.numeric import validate_currency
from pmrp.schemas.portfolio import (
    AccountingJournalEntry,
    CashBalance,
    Position,
    PositionV2,
    Settlement,
)


class _PositionStore(Protocol):
    async def get_for_update(self, position_id: PositionId) -> Position | PositionV2 | None: ...

    async def save(self, position: PositionV2, *, expected_version: int) -> None: ...


class _SettlementStore(Protocol):
    async def get(self, settlement_id: SettlementId) -> Settlement | None: ...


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
                cash = await unit.cash_balances.get_by_account_currency_record(
                    exchange=previous.exchange, account_id=previous.account_id, currency=currency
                )
                if cash is None:
                    raise PortfolioProjectionError(
                        "settlement payout requires an existing cash balance"
                    )
                with localcontext(ledger_arithmetic_context()):
                    updated = apply_journal_to_cash_balance(cash.balance, journal).balance
                require_ledger_amount(updated.available, "available balance")
                require_ledger_amount(updated.total, "total balance")
                await unit.cash_balances.save(updated, expected_version=cash.aggregate_version)
                events.append(
                    self.event_factory.build_cash_balance_changed_event(
                        current_balance=updated,
                        previous_balance=cash.balance,
                        reason="settlement",
                        correlation_id=position_event.envelope.correlation_id,
                        causation_id=source_event_id,
                    )
                )
            await unit.journal_entries.add(journal)
            await unit.canonical_events.add_events(events)
            await unit.outbox_messages.add_events(events)
            await unit.commit()
            return SettlementPostingResult(journal, applied=True)
