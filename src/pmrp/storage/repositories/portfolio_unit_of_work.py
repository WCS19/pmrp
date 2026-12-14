"""SQLAlchemy unit-of-work adapter for portfolio persistence repositories."""

from __future__ import annotations

from types import TracebackType
from typing import Literal, Self

from pmrp.storage.errors import UnitOfWorkStateError
from pmrp.storage.repositories.canonical_events import CanonicalEventRepository
from pmrp.storage.repositories.cash_balances import CashBalanceRepository
from pmrp.storage.repositories.fills import FillRepository
from pmrp.storage.repositories.journal_entries import JournalEntryRepository
from pmrp.storage.repositories.kill_switches import KillSwitchRepository
from pmrp.storage.repositories.orders import OrderRepository
from pmrp.storage.repositories.outbox import OutboxMessageRepository
from pmrp.storage.repositories.paper_account_seeds import PaperAccountSeedRepository
from pmrp.storage.repositories.paper_accounts import PaperAccountRepository
from pmrp.storage.repositories.pnl_attributions import PnlAttributionRepository
from pmrp.storage.repositories.positions import PositionRepository
from pmrp.storage.repositories.reconciliation_results import ReconciliationResultRepository
from pmrp.storage.repositories.settlements import SettlementRepository
from pmrp.storage.session import AsyncSessionFactory
from pmrp.storage.transactions import SqlAlchemyUnitOfWork


class SqlAlchemyPortfolioUnitOfWork:
    """Wire portfolio repositories into one explicit SQLAlchemy transaction."""

    def __init__(self, *, session_factory: AsyncSessionFactory) -> None:
        self._unit_of_work = SqlAlchemyUnitOfWork(session_factory=session_factory)
        self._canonical_events: CanonicalEventRepository | None = None
        self._cash_balances: CashBalanceRepository | None = None
        self._fills: FillRepository | None = None
        self._journal_entries: JournalEntryRepository | None = None
        self._kill_switches: KillSwitchRepository | None = None
        self._orders: OrderRepository | None = None
        self._outbox_messages: OutboxMessageRepository | None = None
        self._paper_accounts: PaperAccountRepository | None = None
        self._paper_account_seeds: PaperAccountSeedRepository | None = None
        self._pnl_attributions: PnlAttributionRepository | None = None
        self._positions: PositionRepository | None = None
        self._reconciliation_results: ReconciliationResultRepository | None = None
        self._settlements: SettlementRepository | None = None

    async def __aenter__(self) -> Self:
        await self._unit_of_work.__aenter__()
        session = self._unit_of_work.session
        self._canonical_events = CanonicalEventRepository(session)
        self._cash_balances = CashBalanceRepository(session)
        self._fills = FillRepository(session)
        self._journal_entries = JournalEntryRepository(session)
        self._kill_switches = KillSwitchRepository(session)
        self._orders = OrderRepository(session)
        self._outbox_messages = OutboxMessageRepository(session)
        self._paper_accounts = PaperAccountRepository(session)
        self._paper_account_seeds = PaperAccountSeedRepository(session)
        self._pnl_attributions = PnlAttributionRepository(session)
        self._positions = PositionRepository(session)
        self._reconciliation_results = ReconciliationResultRepository(session)
        self._settlements = SettlementRepository(session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        try:
            await self._unit_of_work.__aexit__(exc_type, exc, traceback)
            return False
        finally:
            self._canonical_events = None
            self._cash_balances = None
            self._fills = None
            self._journal_entries = None
            self._kill_switches = None
            self._orders = None
            self._outbox_messages = None
            self._paper_accounts = None
            self._paper_account_seeds = None
            self._pnl_attributions = None
            self._positions = None
            self._reconciliation_results = None
            self._settlements = None

    @property
    def canonical_events(self) -> CanonicalEventRepository:
        """Return the active canonical event repository."""

        if self._canonical_events is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._canonical_events

    @property
    def cash_balances(self) -> CashBalanceRepository:
        """Return the active cash balance repository."""

        if self._cash_balances is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._cash_balances

    @property
    def fills(self) -> FillRepository:
        """Return the active canonical fill repository."""

        if self._fills is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._fills

    @property
    def journal_entries(self) -> JournalEntryRepository:
        """Return the active accounting journal repository."""

        if self._journal_entries is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._journal_entries

    @property
    def kill_switches(self) -> KillSwitchRepository:
        """Return the kill-switch repository on the same transaction as portfolio writes."""

        if self._kill_switches is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._kill_switches

    @property
    def orders(self) -> OrderRepository:
        """Return the active order claim and execution history repository."""

        if self._orders is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._orders

    @property
    def outbox_messages(self) -> OutboxMessageRepository:
        """Return the active transactional outbox repository."""

        if self._outbox_messages is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._outbox_messages

    @property
    def paper_accounts(self) -> PaperAccountRepository:
        """Return the simulated-account registry on this transaction."""

        if self._paper_accounts is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._paper_accounts

    @property
    def paper_account_seeds(self) -> PaperAccountSeedRepository:
        """Return the opening-funds claims on this transaction."""

        if self._paper_account_seeds is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._paper_account_seeds

    @property
    def pnl_attributions(self) -> PnlAttributionRepository:
        """Return the active PnL attribution repository."""

        if self._pnl_attributions is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._pnl_attributions

    @property
    def positions(self) -> PositionRepository:
        """Return the active position repository."""

        if self._positions is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._positions

    @property
    def reconciliation_results(self) -> ReconciliationResultRepository:
        """Return the active reconciliation result repository."""

        if self._reconciliation_results is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._reconciliation_results

    @property
    def settlements(self) -> SettlementRepository:
        """Return the active settlement repository."""

        if self._settlements is None:
            raise UnitOfWorkStateError("portfolio unit of work is not active")
        _ = self._unit_of_work.session
        return self._settlements

    async def commit(self) -> None:
        """Commit the active portfolio transaction."""

        await self._unit_of_work.commit()

    async def rollback(self) -> None:
        """Roll back the active portfolio transaction."""

        await self._unit_of_work.rollback()
