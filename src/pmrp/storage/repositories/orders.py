"""Typed order claims and append-only execution history."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation, localcontext

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.enums import OrderStatus, OrderType, Side, TimeInForce
from pmrp.schemas.identifiers import OrderId
from pmrp.schemas.orders import Order, OrderStateTransition
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import OrderRow, OrderStateTransitionRow

_MAX_HISTORY = 2048
_QUANTUM = Decimal("1e-18")


class OrderRepository:
    """Claim an order exactly once and read its deterministic history."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(self, order: Order) -> bool:
        """Insert the order in the caller's transaction without overwriting a claim."""

        statement = (
            insert(OrderRow)
            .values(**_order_values(order))
            .on_conflict_do_nothing(index_elements=[OrderRow.order_id])
            .returning(OrderRow.order_id)
        )
        try:
            result = await self._session.execute(statement)
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
        return result.scalar_one_or_none() is not None

    async def get(self, order_id: OrderId | str) -> Order | None:
        """Read a committed or transaction-local order projection."""

        identifier = _normalize_order_id(order_id)
        statement = select(OrderRow).where(OrderRow.order_id == str(identifier))
        try:
            result = await self._session.execute(statement)
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
        row = result.scalar_one_or_none()
        return None if row is None else order_from_row(row)

    async def add_initial_history(
        self, order: Order, transitions: tuple[OrderStateTransition, ...]
    ) -> None:
        """Persist a newly claimed order's full contiguous history without committing."""

        if not transitions or len(transitions) > _MAX_HISTORY:
            raise InvariantViolationError("order history is empty or exceeds its limit")
        previous: OrderStatus | None = None
        occurred_at = order.created_at
        for version, transition in enumerate(transitions):
            if (
                transition.order_id != order.order_id
                or transition.previous_status != previous
                or transition.occurred_at < occurred_at
                or transition.aggregate_version_before != version
                or transition.aggregate_version_after != version + 1
            ):
                raise InvariantViolationError("order history is not contiguous")
            previous = transition.current_status
            occurred_at = transition.occurred_at
        if (
            len(transitions) != order.aggregate_version
            or previous is not order.status
            or occurred_at != order.last_updated_at
        ):
            raise InvariantViolationError("order history does not match the claimed order")
        try:
            for transition in transitions:
                self._session.add(OrderStateTransitionRow(**transition.model_dump()))
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None

    async def list_history(self, order_id: OrderId | str) -> tuple[OrderStateTransition, ...]:
        """Read an order's version-ordered history, refusing a truncated result."""

        identifier = _normalize_order_id(order_id)
        statement = (
            select(OrderStateTransitionRow)
            .where(OrderStateTransitionRow.order_id == str(identifier))
            .order_by(OrderStateTransitionRow.aggregate_version_after)
            .limit(_MAX_HISTORY + 1)
        )
        try:
            result = await self._session.execute(statement)
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
        rows = result.scalars().all()
        if len(rows) > _MAX_HISTORY:
            raise InvariantViolationError("order history exceeds its limit")
        return tuple(
            OrderStateTransition.model_validate(
                {
                    **{field: getattr(row, field) for field in OrderStateTransition.model_fields},
                    "previous_status": (
                        OrderStatus(row.previous_status)
                        if row.previous_status is not None
                        else None
                    ),
                    "current_status": OrderStatus(row.current_status),
                }
            )
            for row in rows
        )


def order_from_row(row: OrderRow) -> Order:
    """Decode exact database quantities and typed canonical enum values."""

    with localcontext(_order_context(prec=80)):
        return Order.model_validate(
            {
                **{field: getattr(row, field) for field in Order.model_fields},
                "status": OrderStatus(row.status),
                "side": Side(row.side),
                "order_type": OrderType(row.order_type),
                "time_in_force": TimeInForce(row.time_in_force),
            }
        )


def _normalize_order_id(order_id: OrderId | str) -> OrderId:
    return order_id if type(order_id) is OrderId else OrderId(order_id)


def _order_values(order: Order) -> dict[str, object]:
    values = order.model_dump()
    context = _order_context(prec=38)
    for name, value in values.items():
        if isinstance(value, Decimal):
            try:
                value.quantize(_QUANTUM, context=context)
            except (Inexact, InvalidOperation):
                raise InvariantViolationError(
                    "order amount cannot be stored exactly", context={"field_name": name}
                ) from None
    return values


def _order_context(*, prec: int) -> Context:
    return Context(
        prec=prec,
        rounding=ROUND_HALF_EVEN,
        Emin=-80,
        Emax=80,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[Inexact, InvalidOperation],
    )
