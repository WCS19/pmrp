"""Append-only persistence for canonical execution fills."""

from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.identifiers import EventId
from pmrp.schemas.orders import Fill
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import FillRow
from pmrp.storage.repositories.fill_ids import FillIdRepository

_DATABASE_QUANTUM = Decimal("0.000000000000000001")


class FillRepository:
    """Claim and append canonical fills within a caller-owned transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._fill_ids = FillIdRepository(session)

    async def add_once(self, fill: Fill, *, source_event_id: EventId) -> bool:
        """Append a newly claimed fill. Return false when its exchange key exists."""

        row = _fill_to_row(fill, source_event_id=source_event_id)
        if not await self._fill_ids.claim(fill):
            return False
        try:
            self._session.add(row)
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from exc
        return True


def _fill_to_row(fill: Fill, *, source_event_id: EventId) -> FillRow:
    return FillRow(
        exchange_occurred_at=fill.exchange_occurred_at,
        fill_id=str(fill.fill_id),
        exchange_fill_id=fill.exchange_fill_id,
        order_id=str(fill.order_id),
        exchange_order_id=fill.exchange_order_id,
        client_order_id=fill.client_order_id,
        exchange=fill.exchange,
        account_id=str(fill.account_id),
        market_id=str(fill.market_id),
        contract_id=str(fill.contract_id),
        outcome_id=str(fill.outcome_id),
        side=fill.side.value,
        price=_exact_database_decimal(fill.price, "price"),
        quantity=_exact_database_decimal(fill.quantity, "quantity"),
        liquidity_role=fill.liquidity_role.value,
        fee_amount=_exact_database_decimal(fill.fee.amount, "fee") if fill.fee else None,
        fee_currency=fill.fee.currency if fill.fee else None,
        rebate_amount=_exact_database_decimal(fill.rebate.amount, "rebate")
        if fill.rebate
        else None,
        rebate_currency=fill.rebate.currency if fill.rebate else None,
        received_at=fill.received_at,
        trade_id=fill.trade_id,
        source_event_id=str(source_event_id),
    )


def _exact_database_decimal(value: Decimal, field_name: str) -> Decimal:
    context = Context(prec=38, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation])
    try:
        stored_value = value.quantize(_DATABASE_QUANTUM, context=context)
    except InvalidOperation as exc:
        raise InvariantViolationError(
            "fill decimal exceeds database precision",
            context={"field_name": field_name},
        ) from exc
    if stored_value != value:
        raise InvariantViolationError(
            "fill decimal exceeds database scale",
            context={"field_name": field_name},
        )
    return stored_value
