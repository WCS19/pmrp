"""Open a simulated account once with auditable, exact starting funds."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from types import TracebackType
from typing import Protocol, Self

from pmrp.clock import Clock
from pmrp.events import EventFactory
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, require_ledger_amount
from pmrp.portfolio.journal import ACCOUNT_CASH
from pmrp.portfolio.workflow import PortfolioEventStore
from pmrp.schemas.enums import ExchangeName
from pmrp.schemas.events import PORTFOLIO_CASH_BALANCE_CHANGED_EVENT_TYPE, CashBalanceChangedEvent
from pmrp.schemas.identifiers import AccountId, CorrelationId, EventId
from pmrp.schemas.numeric import Money
from pmrp.schemas.portfolio import AccountingJournalEntry, CashBalance, JournalLine
from pmrp.schemas.serialization import canonical_sha256
from pmrp.schemas.time import parse_utc_datetime
from pmrp.simulation.errors import SimulationInputError


@dataclass(frozen=True, slots=True)
class PaperAccountSeed:
    """Immutable account identity and its original opening funds."""

    exchange: ExchangeName
    account_id: AccountId
    opening_funds: Money

    def __post_init__(self) -> None:
        if not isinstance(self.exchange, ExchangeName) or not isinstance(
            self.account_id, AccountId
        ):
            raise TypeError("paper seed requires canonical exchange and account identifiers")
        if not isinstance(self.opening_funds, Money) or self.opening_funds.amount <= 0:
            raise ValueError("paper opening funds must be positive Money")
        require_ledger_amount(self.opening_funds.amount, "paper opening funds")

    @property
    def fingerprint(self) -> str:
        with localcontext(ledger_arithmetic_context()):
            amount = self.opening_funds.amount.normalize()
        return canonical_sha256(
            {
                "schema": "pmrp.paper.account_seed.v1",
                "exchange": self.exchange,
                "account_id": self.account_id,
                "opening_amount": amount,
                "currency": self.opening_funds.currency,
            }
        )


class PaperAccountRegistry(Protocol):
    async def claim(self, seed: PaperAccountSeed) -> bool:
        """Claim a new registry row or verify a prior identical seed; reject conflicts."""
        ...


class _OpeningCashStore(Protocol):
    async def add(self, balance: CashBalance) -> None: ...

    async def get_by_account_currency(
        self, *, exchange: str, account_id: AccountId, currency: str
    ) -> CashBalance | None: ...


class _OpeningJournalStore(Protocol):
    async def add(self, entry: AccountingJournalEntry) -> None: ...


class PaperAccountUnitOfWork(Protocol):
    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None: ...

    @property
    def paper_account_seeds(self) -> PaperAccountRegistry: ...

    @property
    def cash_balances(self) -> _OpeningCashStore: ...

    @property
    def journal_entries(self) -> _OpeningJournalStore: ...

    @property
    def canonical_events(self) -> PortfolioEventStore: ...

    @property
    def outbox_messages(self) -> PortfolioEventStore: ...

    async def commit(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PaperAccountBootstrap:
    """Atomically provision the account, opening journal, balance and events."""

    unit_of_work_factory: Callable[[], PaperAccountUnitOfWork]
    event_factory: EventFactory
    clock: Clock

    async def open(self, seed: PaperAccountSeed) -> CashBalance:
        """Return the current durable balance; retries do not deposit opening funds again."""

        async with self.unit_of_work_factory() as unit:
            if not await unit.paper_account_seeds.claim(seed):
                balance = await unit.cash_balances.get_by_account_currency(
                    exchange=seed.exchange.value,
                    account_id=seed.account_id,
                    currency=seed.opening_funds.currency,
                )
                if balance is None:
                    raise SimulationInputError(
                        "seeded paper account has no opening balance",
                        reason_code="paper_seed_incomplete",
                    )
                return balance
            event, journal = self._opening_records(seed)
            await unit.cash_balances.add(event.current_balance)
            await unit.journal_entries.add(journal)
            await unit.canonical_events.add_events((event,))
            await unit.outbox_messages.add_events((event,))
            await unit.commit()
            return event.current_balance

    def _opening_records(
        self, seed: PaperAccountSeed
    ) -> tuple[CashBalanceChangedEvent, AccountingJournalEntry]:
        now = parse_utc_datetime(self.clock.now())
        suffix = seed.fingerprint.removeprefix("sha256:")[:32]
        amount, currency = seed.opening_funds.amount, seed.opening_funds.currency
        balance = CashBalance(
            balance_id=f"cash_paper_{suffix}",
            exchange=seed.exchange.value,
            account_id=seed.account_id,
            currency=currency,
            available=amount,
            total=amount,
            reserved=Decimal(0),
            captured_at=now,
        )
        event = CashBalanceChangedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=PORTFOLIO_CASH_BALANCE_CHANGED_EVENT_TYPE,
                event_id=EventId(f"evt_paper_seed_{suffix}"),
                correlation_id=CorrelationId(f"corr_paper_seed_{suffix}"),
                producer="paper",
                exchange=balance.exchange,
                account_id=balance.account_id,
                occurred_at=now,
                received_at=now,
                published_at=now,
                attributes={"execution_mode": "paper", "account_seed_hash": seed.fingerprint},
            ),
            previous_balance=None,
            current_balance=balance,
            reason="paper_opening_funds",
        )
        with localcontext(ledger_arithmetic_context()):
            journal = AccountingJournalEntry(
                journal_entry_id=f"journal_paper_seed_{suffix}",
                occurred_at=now,
                created_at=now,
                source_event_id=event.envelope.event_id,
                reference_type="paper_account_seed",
                reference_id=str(seed.account_id),
                lines=(
                    JournalLine(account_code=ACCOUNT_CASH, amount=amount, currency=currency),
                    JournalLine(
                        account_code="paper_opening_equity", amount=-amount, currency=currency
                    ),
                ),
                description="Open a simulated account with configured cash",
            )
        return event, journal
