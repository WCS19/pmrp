"""Test paper-only account claims and funding conflict detection."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects.postgresql import dialect

from pmrp.paper.accounts import PaperAccountSeed
from pmrp.schemas.enums import ExchangeName
from pmrp.schemas.identifiers import AccountId
from pmrp.schemas.numeric import Money
from pmrp.storage.errors import InvariantViolationError
from pmrp.storage.models import PaperAccountSeedRow
from pmrp.storage.repositories.paper_account_seeds import PaperAccountSeedRepository

pytestmark = pytest.mark.unit
SEED = PaperAccountSeed(
    ExchangeName.KALSHI, AccountId("acct_paper"), Money(amount="25", currency="USD")
)


async def test_claim_checks_paper_binding_then_claims_once() -> None:
    session = AsyncMock()
    session.scalar.side_effect = [str(SEED.account_id), str(SEED.account_id)]
    assert await PaperAccountSeedRepository(session).claim(SEED)
    binding, insert = (
        str(call.args[0].compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
        for call in session.scalar.await_args_list
    )
    assert "environment = 'paper'" in binding
    assert "external_account_id IS NULL" in binding
    assert "FOR SHARE" in binding
    assert "ON CONFLICT (account_id) DO NOTHING" in insert


async def test_claim_rejects_unbound_account_before_insert() -> None:
    session = AsyncMock()
    session.scalar.return_value = None
    with pytest.raises(InvariantViolationError, match="enabled simulated account"):
        await PaperAccountSeedRepository(session).claim(SEED)
    session.scalar.assert_awaited_once()


@pytest.mark.parametrize("stored_amount", [Decimal("25"), Decimal("26")])
async def test_existing_seed_must_match_original_terms(stored_amount: Decimal) -> None:
    stored = PaperAccountSeedRow(
        account_id=str(SEED.account_id),
        exchange="kalshi",
        currency="USD",
        opening_amount=stored_amount,
        seed_hash=SEED.fingerprint,
    )
    session = AsyncMock()
    session.scalar.side_effect = [str(SEED.account_id), None, stored]
    if stored_amount == SEED.opening_funds.amount:
        assert not await PaperAccountSeedRepository(session).claim(SEED)
    else:
        with pytest.raises(InvariantViolationError, match="original funding"):
            await PaperAccountSeedRepository(session).claim(SEED)
