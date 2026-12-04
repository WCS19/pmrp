"""Durable exchange fill identity claims."""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.orders import Fill
from pmrp.storage.errors import classify_storage_error
from pmrp.storage.models import FillIdRow


class FillIdRepository:
    """Claim exchange fill identities inside a caller-owned transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(self, fill: Fill) -> bool:
        """Return whether the exchange/account/fill key was newly claimed."""

        statement = (
            insert(FillIdRow)
            .values(
                exchange=fill.exchange,
                account_id=str(fill.account_id),
                exchange_fill_id=fill.exchange_fill_id,
                fill_id=str(fill.fill_id),
                exchange_occurred_at=fill.exchange_occurred_at,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    FillIdRow.exchange,
                    FillIdRow.account_id,
                    FillIdRow.exchange_fill_id,
                ]
            )
            .returning(FillIdRow.fill_id)
        )
        try:
            result = await self._session.execute(statement)
            return result.scalar_one_or_none() is not None
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from exc
