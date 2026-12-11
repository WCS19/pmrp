"""Fill accounting composes with a caller-owned order transaction."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from pmrp.clock import FrozenClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.portfolio import FillAccountingWorkflow, PortfolioEventFactory, PortfolioProjectionError
from pmrp.schemas.enums import LiquidityRole, Side
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.orders import Fill

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
SOURCE = EventId("evt_transaction_fill")


async def test_existing_transaction_does_not_open_or_commit_another_transaction() -> None:
    workflow, unit, factory = _workflow()
    result = await workflow.apply_in_transaction(
        unit, _fill(), currency="USD", source_event_id=SOURCE
    )

    assert result.applied
    assert result.journal_entry.source_event_id == SOURCE
    factory.assert_not_called()
    unit.commit.assert_not_awaited()
    unit.positions.add.assert_awaited_once()
    unit.journal_entries.add.assert_awaited_once_with(result.journal_entry)
    assert unit.canonical_events.add_events.await_args == unit.outbox_messages.add_events.await_args


async def test_standalone_workflow_still_commits_newly_applied_fill() -> None:
    workflow, unit, factory = _workflow()
    assert (await workflow.apply(_fill(), currency="USD", source_event_id=SOURCE)).applied
    factory.assert_called_once()
    unit.commit.assert_awaited_once()


async def test_existing_transaction_can_require_cash_balance() -> None:
    workflow, unit, factory = _workflow()
    with pytest.raises(PortfolioProjectionError, match="requires an existing cash balance"):
        await workflow.apply_in_transaction(
            unit, _fill(), currency="USD", source_event_id=SOURCE, require_cash_balance=True
        )
    factory.assert_not_called()
    unit.commit.assert_not_awaited()
    unit.journal_entries.add.assert_not_awaited()
    unit.canonical_events.add_events.assert_not_awaited()


def _workflow() -> tuple[FillAccountingWorkflow, MagicMock, MagicMock]:
    unit = MagicMock()
    unit.__aenter__.return_value = unit
    unit.fills.add_once = AsyncMock(return_value=True)
    unit.positions.get_by_contract = AsyncMock(return_value=None)
    unit.positions.add = AsyncMock()
    unit.cash_balances.get_by_account_currency_record = AsyncMock(return_value=None)
    unit.journal_entries.add = AsyncMock()
    unit.canonical_events.add_events = AsyncMock()
    unit.outbox_messages.add_events = AsyncMock()
    unit.commit = AsyncMock()
    factory = MagicMock(return_value=unit)
    clock = FrozenClock(NOW)
    event_factory = PortfolioEventFactory(
        EventFactory(
            clock=clock,
            registry=default_event_type_registry(),
            identifier_generator=DeterministicEventIdentifierGenerator(),
        )
    )
    return FillAccountingWorkflow(factory, event_factory, clock), unit, factory


def _fill() -> Fill:
    return Fill(
        fill_id="fill_transaction_composition",
        exchange_fill_id="transaction-composition",
        order_id="ord_transaction_composition",
        client_order_id="client-transaction-composition",
        exchange="kalshi",
        account_id="acct_paper_transaction",
        market_id="mkt_transaction_composition",
        contract_id="ctr_transaction_composition",
        outcome_id="out_yes",
        side=Side.BUY,
        price=Decimal("0.4"),
        quantity=Decimal("2"),
        liquidity_role=LiquidityRole.TAKER,
        exchange_occurred_at=NOW,
        received_at=NOW,
    )
