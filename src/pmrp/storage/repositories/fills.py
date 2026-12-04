"""Append-only persistence for canonical execution fills."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation

from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.enums import LiquidityRole, Side
from pmrp.schemas.identifiers import (
    AccountId,
    ContractId,
    EventId,
    FillId,
    MarketId,
    OrderId,
    OutcomeId,
)
from pmrp.schemas.numeric import Money
from pmrp.schemas.orders import Fill
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import FillIdRow, FillRow
from pmrp.storage.repositories.fill_ids import FillIdRepository

_DATABASE_QUANTUM = Decimal("0.000000000000000001")


@dataclass(frozen=True, slots=True)
class FillRecord:
    """A persisted canonical fill and its source-event lineage."""

    fill: Fill
    source_event_id: EventId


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

    async def get_by_exchange_key(
        self, *, exchange: str, account_id: AccountId, exchange_fill_id: str
    ) -> FillRecord | None:
        """Resolve an exchange fill key through the registry and partition timestamp."""

        statement = (
            select(FillIdRow.fill_id, FillRow)
            .select_from(FillIdRow)
            .outerjoin(
                FillRow,
                and_(
                    FillRow.fill_id == FillIdRow.fill_id,
                    FillRow.exchange_occurred_at == FillIdRow.exchange_occurred_at,
                    FillRow.exchange == FillIdRow.exchange,
                    FillRow.account_id == FillIdRow.account_id,
                    FillRow.exchange_fill_id == FillIdRow.exchange_fill_id,
                ),
            )
            .where(
                FillIdRow.exchange == exchange,
                FillIdRow.account_id == str(account_id),
                FillIdRow.exchange_fill_id == exchange_fill_id,
            )
        )
        try:
            result = (await self._session.execute(statement)).one_or_none()
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from exc
        if result is None:
            return None
        fill_id, row = result
        if row is None:
            raise InvariantViolationError(
                "fill registry entry has no matching canonical fill", context={"fill_id": fill_id}
            )
        return _fill_from_row(row)


def _fill_from_row(row: FillRow) -> FillRecord:
    try:
        fill = Fill(
            fill_id=FillId(row.fill_id),
            exchange_fill_id=row.exchange_fill_id,
            order_id=OrderId(row.order_id),
            exchange_order_id=row.exchange_order_id,
            client_order_id=row.client_order_id,
            exchange=row.exchange,
            account_id=AccountId(row.account_id),
            market_id=MarketId(row.market_id),
            contract_id=ContractId(row.contract_id),
            outcome_id=OutcomeId(row.outcome_id),
            side=Side(row.side),
            price=row.price,
            quantity=row.quantity,
            liquidity_role=LiquidityRole(row.liquidity_role),
            fee=_optional_money(row.fee_amount, row.fee_currency),
            rebate=_optional_money(row.rebate_amount, row.rebate_currency),
            exchange_occurred_at=row.exchange_occurred_at,
            received_at=row.received_at,
            trade_id=row.trade_id,
        )
        return FillRecord(fill=fill, source_event_id=EventId(row.source_event_id))
    except (TypeError, ValueError) as exc:
        raise InvariantViolationError(
            "invalid canonical fill record", context={"fill_id": row.fill_id}
        ) from exc


def _optional_money(amount: Decimal | None, currency: str | None) -> Money | None:
    if amount is None and currency is None:
        return None
    if amount is None or currency is None:
        raise ValueError("fill money requires an amount and currency")
    return Money(amount=amount, currency=currency)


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
