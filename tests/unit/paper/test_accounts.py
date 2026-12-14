"""Tests for transactional paper opening funds."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from pmrp.clock import FrozenClock
from pmrp.events import EventFactory, default_event_type_registry
from pmrp.paper.accounts import PaperAccountBootstrap, PaperAccountSeed
from pmrp.schemas.enums import ExchangeName
from pmrp.schemas.identifiers import AccountId
from pmrp.schemas.numeric import Money
from pmrp.simulation.errors import SimulationInputError

pytestmark = pytest.mark.unit


def test_seed_identity_ignores_equivalent_decimal_scales() -> None:
    _, _, seed = _bootstrap()
    a = replace(seed, opening_funds=Money(amount="25.0", currency="USD"))
    b = replace(seed, opening_funds=Money(amount="25.00", currency="USD"))
    assert a.fingerprint == b.fingerprint


async def test_paper_bootstrap_journals_opening_funds_once_and_replays_current_balance() -> None:
    unit, bootstrap, seed = _bootstrap()
    opened = await bootstrap.open(seed)
    event = unit.canonical_events.add_events.await_args.args[0][0]
    journal = unit.journal_entries.add.await_args.args[0]
    assert opened.available == Decimal("25.012345678901234567")
    assert event.current_balance == opened
    assert journal.source_event_id == event.envelope.event_id
    assert tuple(line.amount for line in journal.lines) == (opened.total, -opened.total)
    unit.outbox_messages.add_events.assert_awaited_once_with((event,))
    unit.commit.assert_awaited_once()

    current = opened.model_copy(update={"available": Decimal(12), "total": Decimal(12)})
    unit.paper_account_seeds.claim.return_value = False
    unit.cash_balances.get_by_account_currency.return_value = current
    assert await bootstrap.open(seed) == current
    unit.cash_balances.add.assert_awaited_once_with(opened)
    unit.commit.assert_awaited_once()


async def test_claim_without_balance_fails_closed() -> None:
    unit, bootstrap, seed = _bootstrap()
    unit.paper_account_seeds.claim.return_value = False
    unit.cash_balances.get_by_account_currency.return_value = None
    with pytest.raises(SimulationInputError, match="no opening balance"):
        await bootstrap.open(seed)
    unit.commit.assert_not_awaited()


async def test_outbox_failure_does_not_commit_opening_funds() -> None:
    unit, bootstrap, seed = _bootstrap()
    unit.outbox_messages.add_events.side_effect = RuntimeError("outbox failed")
    with pytest.raises(RuntimeError, match="outbox failed"):
        await bootstrap.open(seed)
    unit.commit.assert_not_awaited()


def _bootstrap() -> tuple[MagicMock, PaperAccountBootstrap, PaperAccountSeed]:
    unit = MagicMock()
    unit.__aenter__.return_value = unit
    unit.paper_account_seeds.claim = AsyncMock(return_value=True)
    unit.cash_balances.add = AsyncMock()
    unit.cash_balances.get_by_account_currency = AsyncMock()
    unit.journal_entries.add = AsyncMock()
    unit.canonical_events.add_events = AsyncMock()
    unit.outbox_messages.add_events = AsyncMock()
    unit.commit = AsyncMock()
    clock = FrozenClock(datetime(2026, 10, 20, tzinfo=UTC))
    factory = EventFactory(clock=clock, registry=default_event_type_registry())
    seed = PaperAccountSeed(
        ExchangeName.KALSHI,
        AccountId("acct_paper_seed"),
        Money(amount="25.012345678901234567", currency="USD"),
    )
    return unit, PaperAccountBootstrap(lambda: unit, factory, clock), seed
