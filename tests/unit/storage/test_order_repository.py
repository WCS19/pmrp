"""Order claims and audit history share the caller's unit of work."""

from datetime import UTC, datetime
from decimal import Decimal, Inexact, localcontext
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from pmrp.schemas.enums import OrderStatus, OrderType, Side, TimeInForce
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.orders import Order, OrderStateTransition
from pmrp.storage.errors import InvariantViolationError
from pmrp.storage.models import OrderRow
from pmrp.storage.repositories import OrderRepository
from pmrp.storage.repositories.orders import order_from_row

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
STATUSES = (
    OrderStatus.CREATED,
    OrderStatus.RISK_PENDING,
    OrderStatus.APPROVED,
    OrderStatus.SUBMITTING,
    OrderStatus.SUBMITTED,
    OrderStatus.ACCEPTED,
    OrderStatus.FILLED,
)


async def test_order_claim_uses_the_durable_id_without_committing() -> None:
    order = _order()
    session = MagicMock()
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.side_effect = [str(order.order_id), None]
    session.execute = AsyncMock(return_value=result)
    repository = OrderRepository(session)
    assert await repository.claim(order, _history(order))
    assert not await repository.claim(order, _history(order))
    (statement,) = session.execute.await_args.args
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (order_id) DO NOTHING RETURNING" in sql
    assert session.add.call_count == len(STATUSES)
    session.flush.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_order_claim_rejects_ledger_rounding_before_sql() -> None:
    session = MagicMock()
    session.execute = AsyncMock()
    repository = OrderRepository(session)
    order = _order().model_copy(update={"average_fill_price": Decimal("0.3000000000000000001")})
    with pytest.raises(InvariantViolationError, match="cannot be stored exactly"):
        await repository.claim(order, _history(order))
    session.execute.assert_not_awaited()


async def test_initial_order_history_must_be_contiguous_and_reach_the_projection() -> None:
    order = _order()
    transitions = _history(order)
    session = MagicMock()
    session.execute = AsyncMock()
    repository = OrderRepository(session)
    with pytest.raises(InvariantViolationError, match="not contiguous"):
        await repository.claim(order, transitions[1:])
    with pytest.raises(InvariantViolationError, match="does not match"):
        await repository.claim(order, transitions[:-1])
    invalid = transitions[1].model_copy(update={"current_status": OrderStatus.FILLED})
    with pytest.raises(InvariantViolationError, match="invalid status transition"):
        await repository.claim(order, (transitions[0], invalid))
    session.execute.assert_not_awaited()
    session.add.assert_not_called()


def _history(order: Order) -> tuple[OrderStateTransition, ...]:
    return tuple(
        OrderStateTransition(
            transition_id=f"transition_paper_history_{index}",
            order_id=order.order_id,
            previous_status=STATUSES[index - 1] if index else None,
            current_status=status,
            occurred_at=NOW,
            source_event_id=EventId(f"evt_paper_history_{index}"),
            aggregate_version_before=index,
            aggregate_version_after=index + 1,
        )
        for index, status in enumerate(STATUSES)
    )


def test_order_readback_is_independent_of_caller_decimal_context() -> None:
    order = _order()
    row = OrderRow(**order.model_dump())
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        assert order_from_row(row) == order


def _order() -> Order:
    return Order(
        order_id="ord_paper_history",
        exchange="kalshi",
        account_id="acct_paper_history",
        market_id="mkt_paper_history",
        contract_id="ctr_paper_history",
        outcome_id="out_yes",
        side=Side.BUY,
        quantity="4.123",
        filled_quantity="4.123",
        remaining_quantity="0",
        limit_price="0.5",
        average_fill_price="0.4",
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.IOC,
        post_only=False,
        reduce_only=False,
        status=OrderStatus.FILLED,
        client_order_id="paper-order-history",
        created_at=NOW,
        last_updated_at=NOW,
        aggregate_version=len(STATUSES),
    )
