"""Read durable simulated-account bindings without credential material."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.enums import ExchangeName
from pmrp.schemas.identifiers import AccountId
from pmrp.storage.errors import classify_storage_error
from pmrp.storage.models import ExchangeAccountRow


class PaperAccountRepository:
    """Match enabled, explicitly simulated accounts for one transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_paper_account(self, *, account_id: AccountId, exchange: ExchangeName) -> bool:
        """Prevent changes to the paper-account binding until the order transaction ends."""

        if not isinstance(account_id, AccountId) or not isinstance(exchange, ExchangeName):
            raise TypeError("paper account lookup requires canonical account and exchange")
        statement = (
            select(ExchangeAccountRow.account_id)
            .where(
                ExchangeAccountRow.account_id == str(account_id),
                ExchangeAccountRow.exchange == exchange.value,
                ExchangeAccountRow.environment == "paper",
                ExchangeAccountRow.enabled.is_(True),
                ExchangeAccountRow.external_account_id.is_(None),
            )
            .with_for_update(read=True)
        )
        try:
            return await self._session.scalar(statement) == str(account_id)
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
