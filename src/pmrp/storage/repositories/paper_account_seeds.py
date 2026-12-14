"""Atomic durable claims for simulated-account opening funds."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.paper.accounts import PaperAccountSeed
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import PaperAccountSeedRow
from pmrp.storage.repositories.paper_accounts import PaperAccountRepository


class PaperAccountSeedRepository:
    """Claim immutable opening-funds terms once per simulated account."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(self, seed: PaperAccountSeed) -> bool:
        """Insert a seed or verify an identical prior claim; conflicts fail closed."""

        statement = (
            insert(PaperAccountSeedRow)
            .values(
                account_id=str(seed.account_id),
                exchange=seed.exchange.value,
                currency=seed.opening_funds.currency,
                opening_amount=seed.opening_funds.amount,
                seed_hash=seed.fingerprint,
            )
            .on_conflict_do_nothing(index_elements=[PaperAccountSeedRow.account_id])
            .returning(PaperAccountSeedRow.account_id)
        )
        if not await PaperAccountRepository(self._session).lock_paper_account(
            account_id=seed.account_id, exchange=seed.exchange
        ):
            raise InvariantViolationError("opening funds require an enabled simulated account")
        try:
            if await self._session.scalar(statement) is not None:
                return True
            existing = await self._session.scalar(
                select(PaperAccountSeedRow).where(
                    PaperAccountSeedRow.account_id == str(seed.account_id)
                )
            )
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
        if existing is None:
            raise InvariantViolationError("paper account seed claim disappeared")
        if (
            existing.exchange != seed.exchange.value
            or existing.currency != seed.opening_funds.currency
            or existing.opening_amount != seed.opening_funds.amount
            or existing.seed_hash != seed.fingerprint
        ):
            raise InvariantViolationError("paper account seed conflicts with its original funding")
        return False
