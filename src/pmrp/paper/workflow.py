"""Atomically persist a paper order and apply only its winning fill plan."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Protocol

from pmrp.paper.authorization import PaperApprovalStore, PaperAuthorizationTransaction
from pmrp.paper.execution import PaperFillPlanner
from pmrp.paper.lifecycle import PaperOrderFillEvent, PaperOrderLifecycle
from pmrp.portfolio import FillAccountingWorkflow, PortfolioCanonicalEvent
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context
from pmrp.portfolio.fill_accounting import FillAccountingUnitOfWork, FillCashBalanceStore
from pmrp.portfolio.workflow import PortfolioEventStore
from pmrp.risk.events import MARKET_DATA_EVENT_ID_ATTRIBUTE, MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE
from pmrp.schemas.enums import Side
from pmrp.schemas.events import RiskApprovedEvent
from pmrp.schemas.identifiers import AccountId, EventId, OrderId
from pmrp.schemas.market_data import OrderBookSnapshot
from pmrp.schemas.orders import Order, OrderStateTransition
from pmrp.schemas.portfolio import CashBalance
from pmrp.schemas.serialization import canonical_sha256
from pmrp.simulation.errors import SimulationInputError

_ZERO = Decimal(0)


class _PaperOrderStore(Protocol):
    async def claim(self, order: Order, transitions: tuple[OrderStateTransition, ...]) -> bool: ...

    async def get(self, order_id: OrderId) -> Order | None: ...

    async def list_history(self, order_id: OrderId) -> tuple[OrderStateTransition, ...]: ...


class _PaperCashStore(FillCashBalanceStore, Protocol):
    async def get_by_account_currency_for_update(
        self, *, exchange: str, account_id: AccountId, currency: str
    ) -> CashBalance | None: ...


class _PaperEventStore(PortfolioEventStore, Protocol):
    async def add_events(
        self, events: Iterable[PortfolioCanonicalEvent | PaperOrderFillEvent]
    ) -> None: ...


class _PaperCanonicalEventStore(_PaperEventStore, PaperApprovalStore, Protocol):
    pass


class PaperExecutionUnitOfWork(FillAccountingUnitOfWork, PaperAuthorizationTransaction, Protocol):
    @property
    def orders(self) -> _PaperOrderStore: ...

    @property
    def cash_balances(self) -> _PaperCashStore: ...

    @property
    def canonical_events(self) -> _PaperCanonicalEventStore: ...

    @property
    def outbox_messages(self) -> _PaperEventStore: ...


class PaperExecutionGate(Protocol):
    """Current authorization boundary for new paper execution."""

    async def authorize(
        self,
        approval: RiskApprovedEvent,
        transaction: PaperAuthorizationTransaction,
        *,
        lifetime: AsyncExitStack,
    ) -> None:
        """Hold authoritative paper risk and stop controls through the order commit."""
        ...


@dataclass(frozen=True, slots=True)
class PaperExecutionResult:
    """The recorded order and whether this call won its durable claim."""

    order: Order
    applied: bool


@dataclass(frozen=True, slots=True)
class PaperExecutionWorkflow:
    """Persist history, simulated fills, journals, and events in one transaction."""

    unit_of_work_factory: Callable[[], PaperExecutionUnitOfWork]
    planner: PaperFillPlanner
    lifecycle: PaperOrderLifecycle
    accounting: FillAccountingWorkflow
    gate: PaperExecutionGate

    async def execute(
        self, approval: RiskApprovedEvent, book: OrderBookSnapshot
    ) -> PaperExecutionResult:
        """Post one logical paper order, or return the existing order without replanning."""

        order = approval.approved_order
        if order.account_id != self.planner.account_id or order.exchange != self.planner.exchange:
            raise SimulationInputError(
                "approval does not match the paper account", reason_code="paper_account_mismatch"
            )
        # The permit must outlive transaction exit, including rollback after a failed post.
        async with AsyncExitStack() as permit, self.unit_of_work_factory() as unit:
            existing = await unit.orders.get(order.order_id)
            if existing is not None:
                return await _existing_result(unit.orders, approval, existing)
            balance = await unit.cash_balances.get_by_account_currency_for_update(
                exchange=order.exchange,
                account_id=order.account_id,
                currency=self.planner.currency,
            )
            existing = await unit.orders.get(order.order_id)
            if existing is not None:
                return await _existing_result(unit.orders, approval, existing)
            if balance is None:
                raise SimulationInputError(
                    "paper account must have a seeded balance", reason_code="paper_balance_missing"
                )
            _require_approved_book(approval, book)
            await self.gate.authorize(approval, unit, lifetime=permit)
            outcome = self.lifecycle.project(approval, book, planner=self.planner)
            if not await unit.orders.claim(outcome.order, outcome.transitions):
                return await _existing_result(
                    unit.orders, approval, await unit.orders.get(order.order_id)
                )
            await self._post_fills(unit, balance, outcome.fill_events)
            await unit.commit()
            return PaperExecutionResult(outcome.order, applied=True)

    async def _post_fills(
        self,
        unit: PaperExecutionUnitOfWork,
        balance: CashBalance,
        events: tuple[PaperOrderFillEvent, ...],
    ) -> None:
        _require_spendable_cash(balance, events)
        for event in events:
            await unit.canonical_events.add_events((event,))
            await unit.outbox_messages.add_events((event,))
            applied = await self.accounting.apply_in_transaction(
                unit,
                event.fill,
                currency=self.planner.currency,
                source_event_id=event.envelope.event_id,
                correlation_id=event.envelope.correlation_id,
                require_cash_balance=True,
            )
            if not applied.applied:
                raise SimulationInputError(
                    "paper fill already belongs to a different posting",
                    reason_code="paper_fill_conflict",
                )


def _require_approved_book(approval: RiskApprovedEvent, book: OrderBookSnapshot) -> None:
    envelope = approval.envelope
    attributes = envelope.attributes
    try:
        EventId.validate(attributes.get(MARKET_DATA_EVENT_ID_ATTRIBUTE))
    except (TypeError, ValueError):
        raise SimulationInputError(
            "paper execution requires a risk-linked book event",
            reason_code="paper_book_evidence_missing",
        ) from None
    if not isinstance(envelope.causation_id, EventId) or attributes.get(
        MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE
    ) != canonical_sha256(book):
        raise SimulationInputError(
            "paper execution book does not match the risk approval",
            reason_code="paper_book_evidence_mismatch",
        )


async def _existing_result(
    orders: _PaperOrderStore, approval: RiskApprovedEvent, recorded: Order | None
) -> PaperExecutionResult:
    approved = approval.approved_order
    history = await orders.list_history(approved.order_id)
    fields = (
        "order_id",
        "intent_id",
        "strategy_id",
        "risk_decision_id",
        "exchange",
        "account_id",
        "market_id",
        "contract_id",
        "outcome_id",
        "side",
        "quantity",
        "limit_price",
        "order_type",
        "time_in_force",
        "post_only",
        "reduce_only",
        "client_order_id",
    )
    if (
        recorded is None
        or not history
        or history[0].source_event_id != approval.envelope.event_id
        or history[0].reason_code != "paper_approval_evidence"
        or history[0].reason_text != canonical_sha256(approval)
        or any(getattr(approved, field) != getattr(recorded, field) for field in fields)
        or (
            recorded.created_at != approved.approved_at
            or recorded.expires_at != approved.approval_expires_at
        )
    ):
        raise SimulationInputError(
            "order claim does not match the paper approval", reason_code="paper_order_conflict"
        )
    return PaperExecutionResult(recorded, applied=False)


def _require_spendable_cash(balance: CashBalance, events: tuple[PaperOrderFillEvent, ...]) -> None:
    with localcontext(ledger_arithmetic_context()):
        available = balance.available
        for event in events:
            fill = event.fill
            notional = fill.price * fill.quantity
            fee = fill.fee.amount if fill.fee is not None else _ZERO
            rebate = fill.rebate.amount if fill.rebate is not None else _ZERO
            available += (-notional if fill.side is Side.BUY else notional) - fee + rebate
            if available < _ZERO:
                raise SimulationInputError(
                    "paper fill would overdraw available cash",
                    reason_code="paper_insufficient_cash",
                )
