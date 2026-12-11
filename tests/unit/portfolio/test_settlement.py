"""Unit tests for settlement accounting journals."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import pmrp.portfolio.settlement_accounting as settlement_accounting
from pmrp.clock import FrozenClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.portfolio import (
    ACCOUNT_CASH,
    ACCOUNT_POSITION_COST,
    ACCOUNT_SETTLEMENT_PNL,
    SETTLEMENT_REFERENCE_TYPE,
    PortfolioEventFactory,
    PortfolioProjectionError,
    SettlementAccountingWorkflow,
    SettlementCorrectionWorkflow,
    apply_settlement_correction_once,
    apply_settlement_once,
    apply_settlement_to_position,
    apply_settlement_to_position_v2,
    build_journal_pnl_attribution,
    build_settlement_accounting_result,
    build_settlement_correction_accounting_result,
    build_settlement_correction_journal_entry,
    build_settlement_journal_entry,
    build_settlement_journal_entry_v2,
    derive_cash_balance_id,
    derive_settlement_correction_journal_entry_id,
    derive_settlement_journal_entry_id,
)
from pmrp.portfolio.settlement_corrections import (
    SettlementPosting,
    calculate_settlement_payout_correction,
    project_settlement_payout_correction,
)
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.numeric import Money
from pmrp.schemas.portfolio import (
    AccountingJournalEntry,
    CashBalance,
    Position,
    PositionV2,
    Settlement,
    SettlementStatus,
)

pytestmark = pytest.mark.unit

OPENED_AT = datetime(2026, 9, 25, 14, 0, tzinfo=UTC)
UPDATED_AT = datetime(2026, 9, 25, 14, 5, tzinfo=UTC)
RESOLVED_AT = datetime(2026, 9, 26, 14, 0, tzinfo=UTC)
FINALIZED_AT = datetime(2026, 9, 26, 14, 5, tzinfo=UTC)
SETTLED_AT = datetime(2026, 9, 26, 14, 10, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 26, 14, 10, 1, tzinfo=UTC)
SOURCE_EVENT_ID = EventId("evt_settlement_journal_001")


@pytest.mark.parametrize(
    ("quantity", "winner", "cash", "signed_basis", "pnl"),
    [
        ("3", "out_yes", "3", "1", "2"),
        ("3", "out_no", "0", "1", "-1"),
        ("-3", "out_yes", "-3", "-1", "-2"),
        ("-3", "out_no", "0", "-1", "1"),
    ],
)
def test_verified_settlement_clears_full_basis(
    quantity: str, winner: str, cash: str, signed_basis: str, pnl: str
) -> None:
    position = _verified_position(
        quantity=quantity, average_entry_price="0.333333333333333333", carrying_cost="1"
    )
    settlement = _settlement(winning_outcome_ids=(winner,), payout_per_unit="1")
    projected = apply_settlement_to_position_v2(
        position=position, settlement=settlement, currency="USD"
    )
    journal = build_settlement_journal_entry_v2(
        position=position,
        settlement=settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    accounting = projected.settlement_accounting
    assert accounting.cash_delta == _money(cash)
    assert accounting.position_cost_basis == _money(signed_basis)
    assert accounting.settlement_pnl == _money(pnl)
    assert accounting.settled_quantity == Decimal("3")
    assert projected.position.quantity == Decimal("0")
    assert projected.position.carrying_cost == _money("0")
    assert projected.position.realized_pnl == _money(pnl)
    assert projected.position.average_entry_price is None
    assert projected.position.opened_at is None
    assert projected.position.aggregate_version == position.aggregate_version + 1
    assert projected.position.last_updated_at == SETTLED_AT
    assert _line_amounts(journal) == [
        (ACCOUNT_CASH, Decimal(cash)),
        (ACCOUNT_POSITION_COST, Decimal(signed_basis).copy_negate()),
        (ACCOUNT_SETTLEMENT_PNL, Decimal(pnl).copy_negate()),
    ]
    assert journal.journal_entry_id == derive_settlement_journal_entry_id(position, settlement)


def test_verified_settlement_retains_wide_basis_under_low_ambient_precision() -> None:
    position = _verified_position(
        quantity="10000000000000000000",
        average_entry_price="0.4",
        carrying_cost="4000000000000000000.000000000000000001",
        realized_pnl=_money("0.000000000000000003"),
    )
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    with localcontext() as context:
        context.prec = 4
        result = apply_settlement_to_position_v2(
            position=position, settlement=settlement, currency="USD"
        )
        journal = build_settlement_journal_entry_v2(
            position=position,
            settlement=settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )

    assert result.position.realized_pnl == _money("6000000000000000000.000000000000000002")
    assert _line_amounts(journal) == [
        (ACCOUNT_CASH, Decimal("10000000000000000000")),
        (ACCOUNT_POSITION_COST, Decimal("-4000000000000000000.000000000000000001")),
        (ACCOUNT_SETTLEMENT_PNL, Decimal("-5999999999999999999.999999999999999999")),
    ]


def test_verified_settlement_rejects_unpostable_cash_leg() -> None:
    position = _verified_position(
        quantity="0.000000000000000001", average_entry_price="0", carrying_cost="0"
    )
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="0.5")
    with pytest.raises(PortfolioProjectionError, match="settlement cash leg exceeds ledger scale"):
        apply_settlement_to_position_v2(position=position, settlement=settlement, currency="USD")


def test_verified_settlement_rejects_unverified_position() -> None:
    position = _position(quantity="3", average_entry_price="0.33")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    with pytest.raises(PortfolioProjectionError, match="requires a verified carrying cost"):
        apply_settlement_to_position_v2(
            position=cast("PositionV2", position), settlement=settlement, currency="USD"
        )


def test_verified_settlement_rejects_stale_settlement() -> None:
    position = _verified_position(
        quantity="3",
        average_entry_price="0.33",
        carrying_cost="1",
        last_updated_at=SETTLED_AT + timedelta(seconds=1),
    )
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    with pytest.raises(PortfolioProjectionError, match="older than the position update horizon"):
        apply_settlement_to_position_v2(position=position, settlement=settlement, currency="USD")
    with pytest.raises(PortfolioProjectionError, match="older than the position update horizon"):
        build_settlement_journal_entry_v2(
            position=position,
            settlement=settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


@pytest.mark.parametrize(
    ("field", "label"), [("fees_paid", "fees paid"), ("rebates_received", "rebates received")]
)
def test_verified_settlement_rejects_unpostable_carried_amount(field: str, label: str) -> None:
    position = _verified_position(quantity="3", average_entry_price="0.33", carrying_cost="1")
    position = PositionV2.model_validate({**position.model_dump(), field: _money("1e-19")})
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    with pytest.raises(PortfolioProjectionError, match=f"{label} exceeds ledger scale"):
        apply_settlement_to_position_v2(position=position, settlement=settlement, currency="USD")


def test_payout_correction_uses_recorded_proceeds_instead_of_repricing_original() -> None:
    position = _verified_position(quantity="-3", average_entry_price="0.33", carrying_cost="1")
    settled = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    originally_paid = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="0.75")
    event = _portfolio_event_factory().build_position_changed_event_v2(
        current_position=apply_settlement_to_position_v2(
            position=position, settlement=originally_paid, currency="USD"
        ).position,
        previous_position=position,
        causation_id=SOURCE_EVENT_ID,
    )
    journal = build_settlement_journal_entry_v2(
        position=position,
        settlement=originally_paid,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    corrected = _corrected_settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    result = calculate_settlement_payout_correction(
        original=SettlementPosting(settled, journal),
        original_position_event=event,
        prior_corrections=(),
        corrected_settlement=corrected,
    )
    assert result.cash_delta == _money("2.25")
    assert result.realized_pnl_delta == _money("2.25")
    assert result.original_position_event_id == event.envelope.event_id
    assert result.original_position_schema_version == 2
    assert result.original_journal_entry_id == journal.journal_entry_id
    assert result.previous_journal_entry_id == journal.journal_entry_id
    corrected_position = project_settlement_payout_correction(
        position=event.current_position,
        original=SettlementPosting(settled, journal),
        original_position_event=event,
        prior_corrections=(),
        corrected_settlement=corrected,
        source_event_id=EventId("evt_payout_correction"),
        created_at=CREATED_AT,
    )
    assert corrected_position.position.realized_pnl == _money("1")
    assert corrected_position.position.quantity == 0
    assert corrected_position.position.carrying_cost == _money("0")
    assert corrected_position.position.aggregate_version == 3
    assert _line_amounts(corrected_position.journal_entry) == [
        (ACCOUNT_CASH, Decimal("2.25")),
        (ACCOUNT_POSITION_COST, Decimal("0")),
        (ACCOUNT_SETTLEMENT_PNL, Decimal("-2.25")),
    ]
    with pytest.raises(PortfolioProjectionError, match="current position does not match"):
        project_settlement_payout_correction(
            position=corrected_position.position,
            original=SettlementPosting(settled, journal),
            original_position_event=event,
            prior_corrections=(),
            corrected_settlement=corrected,
            source_event_id=EventId("evt_payout_correction"),
            created_at=CREATED_AT,
        )
    incorrect_position = event.current_position.model_copy(update={"realized_pnl": _money("0")})
    incorrect_event = event.model_copy(update={"current_position": incorrect_position})
    with pytest.raises(PortfolioProjectionError, match="does not match posted realized PnL"):
        calculate_settlement_payout_correction(
            original=SettlementPosting(settled, journal),
            original_position_event=incorrect_event,
            prior_corrections=(),
            corrected_settlement=corrected,
        )

    later_position = position.model_copy(
        update={"last_updated_at": SETTLED_AT + timedelta(seconds=1)}
    )
    stale_event = event.model_copy(update={"previous_position": later_position})
    with pytest.raises(PortfolioProjectionError, match="cannot verify the original"):
        calculate_settlement_payout_correction(
            original=SettlementPosting(settled, journal),
            original_position_event=stale_event,
            prior_corrections=(),
            corrected_settlement=corrected,
        )


def test_payout_correction_includes_original_v1_and_prior_posting() -> None:
    position = _position(quantity="3", average_entry_price="0.33")
    settled = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    first = _corrected_settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    second = _corrected_settlement(
        settlement_id="set_settlement_correction_002",
        correction_of_settlement_id=first.settlement_id,
        winning_outcome_ids=("out_yes",),
        payout_per_unit="0.5",
    )
    event = _portfolio_event_factory().build_position_changed_event(
        previous_position=position,
        current_position=apply_settlement_to_position(
            position=position, settlement=settled, currency="USD"
        ).position,
        causation_id=SOURCE_EVENT_ID,
    )
    journal = build_settlement_journal_entry(
        position=position,
        settlement=settled,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    first_journal = build_settlement_correction_journal_entry(
        original_position=position,
        previous_settlement=settled,
        corrected_settlement=first.model_copy(update={"payout_per_unit": Decimal("0.8")}),
        currency="USD",
        source_event_id=EventId("evt_previous_correction"),
        created_at=CREATED_AT,
    )
    original = SettlementPosting(settled, journal)
    with pytest.raises(PortfolioProjectionError, match="history is not contiguous"):
        calculate_settlement_payout_correction(
            original=original,
            original_position_event=event,
            prior_corrections=(),
            corrected_settlement=second,
        )
    result = calculate_settlement_payout_correction(
        original=original,
        original_position_event=event,
        prior_corrections=(SettlementPosting(first, first_journal),),
        corrected_settlement=second,
    )
    assert result.cash_delta == _money("-0.9")
    assert result.realized_pnl_delta == _money("-0.9")
    assert result.original_position_schema_version == 1
    assert result.previous_journal_entry_id == first_journal.journal_entry_id
    cash, basis, pnl = first_journal.lines
    invalid_lines = (
        cash,
        basis.model_copy(update={"amount": Decimal("0.1")}),
        pnl.model_copy(update={"amount": Decimal("-2.5")}),
    )
    invalid_journal = AccountingJournalEntry.model_validate(
        {**first_journal.model_dump(), "lines": invalid_lines}
    )
    with pytest.raises(
        PortfolioProjectionError, match="prior payout correction changed position cost"
    ):
        calculate_settlement_payout_correction(
            original=original,
            original_position_event=event,
            prior_corrections=(SettlementPosting(first, invalid_journal),),
            corrected_settlement=second,
        )


@pytest.mark.asyncio
async def test_settlement_workflow_returns_existing_journal_without_any_writes() -> None:
    position = _verified_position(quantity="3", average_entry_price="0.33", carrying_cost="1")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    original = build_settlement_journal_entry_v2(
        position=position,
        settlement=settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    closed = apply_settlement_to_position_v2(
        position=position, settlement=settlement, currency="USD"
    ).position
    workflow, unit = _settlement_workflow(stored_position=closed, settlement=settlement)
    unit.journal_entries.get.return_value = original
    result = await workflow.apply(
        position_id=position.position_id,
        settlement_id=settlement.settlement_id,
        currency="USD",
        source_event_id=EventId("evt_settlement_redelivery"),
    )
    assert not result.applied
    assert result.journal_entry is original
    unit.journal_entries.get.assert_awaited_once_with(original.journal_entry_id)
    unit.positions.save.assert_not_awaited()
    unit.journal_entries.add.assert_not_awaited()
    unit.cash_balances.get_by_account_currency_record.assert_not_awaited()
    unit.canonical_events.add_events.assert_not_awaited()
    unit.outbox_messages.add_events.assert_not_awaited()
    unit.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_settlement_workflow_posts_zero_cash_without_cash_projection() -> None:
    position = _verified_position(quantity="3", average_entry_price="0.33", carrying_cost="1")
    settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    workflow, unit = _settlement_workflow(stored_position=position, settlement=settlement)
    result = await workflow.apply(
        position_id=position.position_id,
        settlement_id=settlement.settlement_id,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
    )
    assert result.applied
    unit.cash_balances.get_by_account_currency_record.assert_not_awaited()
    unit.journal_entries.add.assert_awaited_once_with(result.journal_entry)
    unit.commit.assert_awaited_once()
    (events,) = unit.canonical_events.add_events.await_args.args
    unit.outbox_messages.add_events.assert_awaited_once_with(events)
    (position_event,) = events
    assert position_event.envelope.causation_id == SOURCE_EVENT_ID
    assert position_event.current_position.carrying_cost == _money("0")
    assert position_event.previous_position == position
    unit.positions.save.assert_awaited_once_with(
        position_event.current_position, expected_version=position.aggregate_version
    )


@pytest.mark.asyncio
async def test_correction_workflow_checks_latest_posted_history_and_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = _verified_position(quantity="3", average_entry_price="0.33", carrying_cost="1")
    original = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    corrected = _corrected_settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    sibling = _corrected_settlement(
        settlement_id="set_settlement_correction_sibling",
        winning_outcome_ids=("out_no",),
        payout_per_unit="1",
    )
    closed = apply_settlement_to_position_v2(
        position=initial, settlement=original, currency="USD"
    ).position
    factory = _portfolio_event_factory()
    event = factory.build_position_changed_event_v2(
        current_position=closed, previous_position=initial, causation_id=SOURCE_EVENT_ID
    )
    journal = build_settlement_journal_entry_v2(
        position=initial,
        settlement=original,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    _, unit = _settlement_workflow(stored_position=closed, settlement=original)
    unit.canonical_events.get_position_change = AsyncMock(return_value=event)
    settlements = {item.settlement_id: item for item in (original, corrected, sibling)}
    unit.settlements.get.side_effect = settlements.get
    unit.settlements.list_corrections = AsyncMock(
        side_effect=lambda settlement_id, **_: (
            (corrected, sibling) if settlement_id == original.settlement_id else ()
        )
    )
    posted = {journal.journal_entry_id: journal}
    unit.journal_entries.get.side_effect = posted.get
    workflow = SettlementCorrectionWorkflow(lambda: unit, factory, FrozenClock(CREATED_AT))
    source = EventId("evt_correction_workflow")

    async def apply(settlement: Settlement) -> AccountingJournalEntry:
        result = await workflow.apply(
            position_id=closed.position_id,
            original_settlement_id=original.settlement_id,
            original_position_event_id=event.envelope.event_id,
            corrected_settlement_id=settlement.settlement_id,
            source_event_id=source,
        )
        return result.journal_entry

    correction = await apply(corrected)
    posted[correction.journal_entry_id] = correction
    (corrected_position,) = unit.positions.save.await_args.args
    unit.positions.get_for_update.return_value = corrected_position
    assert await apply(corrected) == correction
    with pytest.raises(PortfolioProjectionError, match="history is not contiguous"):
        await apply(sibling)
    with monkeypatch.context() as limits:
        limits.setattr(settlement_accounting, "_MAX_CORRECTION_STEPS", 1)
        assert await apply(corrected) == correction
        with pytest.raises(PortfolioProjectionError, match="history is at capacity"):
            await apply(sibling)
    posted[correction.journal_entry_id] = correction.model_copy(
        update={"reference_id": sibling.settlement_id}
    )
    with pytest.raises(PortfolioProjectionError, match="lineage does not match"):
        await apply(corrected)
    posted[correction.journal_entry_id] = correction
    sibling_journal_id = derive_settlement_correction_journal_entry_id(
        original_position=initial, previous_settlement=original, corrected_settlement=sibling
    )
    posted[sibling_journal_id] = correction.model_copy(
        update={"journal_entry_id": sibling_journal_id, "reference_id": sibling.settlement_id}
    )
    with pytest.raises(PortfolioProjectionError, match="ambiguous postings"):
        await apply(corrected)
    unit.commit.assert_awaited_once()
    unit.journal_entries.add.assert_awaited_once_with(correction)
    (position_event,) = unit.canonical_events.add_events.await_args.args[0]
    assert (
        position_event.envelope.attributes["original_position_event_id"] == event.envelope.event_id
    )
    assert (
        position_event.envelope.attributes["previous_settlement_journal_id"]
        == journal.journal_entry_id
    )


def _settlement_workflow(
    *, stored_position: PositionV2, settlement: Settlement
) -> tuple[SettlementAccountingWorkflow, MagicMock]:
    unit = MagicMock()
    unit.__aenter__.return_value = unit
    unit.positions.get_for_update = AsyncMock(return_value=stored_position)
    unit.positions.save = AsyncMock()
    unit.settlements.get = AsyncMock(return_value=settlement)
    unit.journal_entries.get = AsyncMock(return_value=None)
    unit.journal_entries.add = AsyncMock()
    unit.cash_balances.get_by_account_currency_record = AsyncMock()
    unit.canonical_events.add_events = AsyncMock()
    unit.outbox_messages.add_events = AsyncMock()
    unit.commit = AsyncMock()
    clock = FrozenClock(CREATED_AT)
    return SettlementAccountingWorkflow(lambda: unit, _portfolio_event_factory(), clock), unit


def _portfolio_event_factory() -> PortfolioEventFactory:
    return PortfolioEventFactory(
        EventFactory(
            clock=FrozenClock(CREATED_AT),
            registry=default_event_type_registry(),
            identifier_generator=DeterministicEventIdentifierGenerator(),
        )
    )


def test_build_settlement_journal_entry_balances_long_win() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    result = build_settlement_accounting_result(
        position=position,
        settlement=settlement,
        currency="USD",
    )
    journal = build_settlement_journal_entry(
        position=position,
        settlement=settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    assert result.cash_delta == _money("10")
    assert result.position_cost_basis == _money("4.00")
    assert result.settlement_pnl == _money("6.00")
    assert result.settled_quantity == Decimal("10")
    assert result.winning_position is True
    assert journal.journal_entry_id == derive_settlement_journal_entry_id(position, settlement)
    assert journal.occurred_at == SETTLED_AT
    assert journal.reference_type == SETTLEMENT_REFERENCE_TYPE
    assert journal.reference_id == settlement.settlement_id
    assert _line_amounts(journal) == [
        (ACCOUNT_CASH, Decimal("10")),
        (ACCOUNT_POSITION_COST, Decimal("-4.00")),
        (ACCOUNT_SETTLEMENT_PNL, Decimal("-6.00")),
    ]
    assert _journal_total(journal) == Decimal("0")


def test_build_settlement_journal_entry_balances_long_loss() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")

    result = build_settlement_accounting_result(
        position=position,
        settlement=settlement,
        currency="USD",
    )
    journal = build_settlement_journal_entry(
        position=position,
        settlement=settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    assert result.cash_delta == _money("0")
    assert result.position_cost_basis == _money("4.00")
    assert result.settlement_pnl == _money("-4.00")
    assert result.winning_position is False
    assert _line_amounts(journal) == [
        (ACCOUNT_CASH, Decimal("0")),
        (ACCOUNT_POSITION_COST, Decimal("-4.00")),
        (ACCOUNT_SETTLEMENT_PNL, Decimal("4.00")),
    ]
    assert _journal_total(journal) == Decimal("0")


def test_build_settlement_journal_entry_balances_short_win_and_loss() -> None:
    position = _position(quantity="-10", average_entry_price="0.70")
    winning_settlement = _settlement(
        settlement_id="set_settlement_short_win",
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )
    losing_settlement = _settlement(
        settlement_id="set_settlement_short_loss",
        winning_outcome_ids=("out_no",),
        payout_per_unit="1",
    )

    winning_result = build_settlement_accounting_result(
        position=position,
        settlement=winning_settlement,
        currency="USD",
    )
    losing_result = build_settlement_accounting_result(
        position=position,
        settlement=losing_settlement,
        currency="USD",
    )

    assert winning_result.cash_delta == _money("-10")
    assert winning_result.position_cost_basis == _money("-7.00")
    assert winning_result.settlement_pnl == _money("-3.00")
    assert losing_result.cash_delta == _money("0")
    assert losing_result.position_cost_basis == _money("-7.00")
    assert losing_result.settlement_pnl == _money("7.00")


def test_build_journal_pnl_attribution_includes_settlement_pnl_lines() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    journal = build_settlement_journal_entry(
        position=position,
        settlement=settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    attribution = build_journal_pnl_attribution(
        journal_entries=(journal,),
        currency="USD",
        starts_at=SETTLED_AT - timedelta(seconds=1),
        ends_at=SETTLED_AT + timedelta(seconds=1),
    )

    assert attribution.settlement_pnl == _money("6.00")
    assert attribution.total_pnl == _money("6.00")


def test_apply_settlement_to_position_closes_position_and_realizes_settlement_pnl() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    result = apply_settlement_to_position(
        position=position,
        settlement=settlement,
        currency="USD",
    )

    assert result.settlement_accounting.settlement_pnl == _money("6.00")
    assert result.position.position_id == position.position_id
    assert result.position.quantity == Decimal("0")
    assert result.position.average_entry_price is None
    assert result.position.realized_pnl == _money("6.00")
    assert result.position.unrealized_pnl == _money("0")
    assert result.position.fees_paid == position.fees_paid
    assert result.position.rebates_received == position.rebates_received
    assert result.position.opened_at is None
    assert result.position.last_updated_at == SETTLED_AT
    assert result.position.aggregate_version == position.aggregate_version + 1


def test_apply_settlement_once_projects_position_cash_and_journal() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    result = apply_settlement_once(
        position=position,
        cash_balance=cash_balance,
        settlement=settlement,
        applied_journal_entry_ids=frozenset(),
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    expected_journal_id = derive_settlement_journal_entry_id(position, settlement)
    assert result.applied is True
    assert result.duplicate_settlement is False
    assert result.position.quantity == Decimal("0")
    assert result.cash_balance.available == Decimal("110.00")
    assert result.cash_balance.reserved == Decimal("5.00")
    assert result.cash_balance.total == Decimal("115.00")
    assert result.position_projection is not None
    assert result.cash_projection is not None
    assert result.journal_entry is not None
    assert result.journal_entry.journal_entry_id == expected_journal_id
    assert result.applied_journal_entry_ids == frozenset({expected_journal_id})


def test_apply_settlement_once_returns_noop_for_duplicate_journal_id() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")
    first = apply_settlement_once(
        position=position,
        cash_balance=cash_balance,
        settlement=settlement,
        applied_journal_entry_ids=frozenset(),
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    duplicate = apply_settlement_once(
        position=first.position,
        cash_balance=first.cash_balance,
        settlement=settlement,
        applied_journal_entry_ids=first.applied_journal_entry_ids,
        currency="USD",
        source_event_id=EventId("evt_settlement_journal_duplicate"),
        created_at=CREATED_AT + timedelta(seconds=1),
    )

    assert duplicate.applied is False
    assert duplicate.duplicate_settlement is True
    assert duplicate.position == first.position
    assert duplicate.cash_balance == first.cash_balance
    assert duplicate.position_projection is None
    assert duplicate.cash_projection is None
    assert duplicate.journal_entry is None
    assert duplicate.applied_journal_entry_ids == first.applied_journal_entry_ids


def test_build_settlement_correction_journal_entry_balances_loss_to_win_delta() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    previous_settlement = _settlement(
        winning_outcome_ids=("out_no",),
        payout_per_unit="1",
    )
    corrected_settlement = _corrected_settlement(
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )

    result = build_settlement_correction_accounting_result(
        original_position=position,
        previous_settlement=previous_settlement,
        corrected_settlement=corrected_settlement,
        currency="USD",
    )
    journal = build_settlement_correction_journal_entry(
        original_position=position,
        previous_settlement=previous_settlement,
        corrected_settlement=corrected_settlement,
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )

    assert result.previous_accounting.settlement_pnl == _money("-4.00")
    assert result.corrected_accounting.settlement_pnl == _money("6.00")
    assert result.cash_delta == _money("10")
    assert result.position_cost_basis_delta == _money("0.00")
    assert result.settlement_pnl_delta == _money("10.00")
    assert journal.journal_entry_id == derive_settlement_correction_journal_entry_id(
        original_position=position,
        previous_settlement=previous_settlement,
        corrected_settlement=corrected_settlement,
    )
    assert journal.occurred_at == corrected_settlement.settled_at
    assert journal.reference_type == SETTLEMENT_REFERENCE_TYPE
    assert journal.reference_id == corrected_settlement.settlement_id
    assert _line_amounts(journal) == [
        (ACCOUNT_CASH, Decimal("10")),
        (ACCOUNT_POSITION_COST, Decimal("0.00")),
        (ACCOUNT_SETTLEMENT_PNL, Decimal("-10.00")),
    ]
    assert _journal_total(journal) == Decimal("0")


def test_apply_settlement_correction_once_updates_cash_and_flat_position_pnl() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00")
    previous_settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    first = apply_settlement_once(
        position=position,
        cash_balance=cash_balance,
        settlement=previous_settlement,
        applied_journal_entry_ids=frozenset(),
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    corrected_settlement = _corrected_settlement(
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )

    result = apply_settlement_correction_once(
        original_position=position,
        settled_position=first.position,
        cash_balance=first.cash_balance,
        previous_settlement=previous_settlement,
        corrected_settlement=corrected_settlement,
        applied_journal_entry_ids=first.applied_journal_entry_ids,
        currency="USD",
        source_event_id=EventId("evt_settlement_correction_001"),
        created_at=CREATED_AT + timedelta(seconds=1),
    )

    expected_journal_id = derive_settlement_correction_journal_entry_id(
        original_position=position,
        previous_settlement=previous_settlement,
        corrected_settlement=corrected_settlement,
    )
    assert result.applied is True
    assert result.duplicate_correction is False
    assert result.position.quantity == Decimal("0")
    assert result.position.average_entry_price is None
    assert result.position.realized_pnl == _money("6.00")
    assert result.position.last_updated_at == corrected_settlement.settled_at
    assert result.position.aggregate_version == first.position.aggregate_version + 1
    assert result.cash_balance.available == Decimal("110.00")
    assert result.cash_balance.reserved == Decimal("5.00")
    assert result.cash_balance.total == Decimal("115.00")
    assert result.journal_entry is not None
    assert result.journal_entry.journal_entry_id == expected_journal_id
    assert result.applied_journal_entry_ids == first.applied_journal_entry_ids | {
        expected_journal_id
    }


def test_apply_settlement_correction_once_returns_noop_for_duplicate_correction() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00")
    previous_settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    first = apply_settlement_once(
        position=position,
        cash_balance=cash_balance,
        settlement=previous_settlement,
        applied_journal_entry_ids=frozenset(),
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    corrected_settlement = _corrected_settlement(
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )
    applied_journal_entry_ids = first.applied_journal_entry_ids | {
        derive_settlement_correction_journal_entry_id(
            original_position=position,
            previous_settlement=previous_settlement,
            corrected_settlement=corrected_settlement,
        )
    }

    duplicate = apply_settlement_correction_once(
        original_position=position,
        settled_position=first.position,
        cash_balance=first.cash_balance,
        previous_settlement=previous_settlement,
        corrected_settlement=_corrected_settlement(
            winning_outcome_ids=("out_yes",),
            payout_per_unit="1",
            settled_at=first.position.last_updated_at - timedelta(seconds=1),
        ),
        applied_journal_entry_ids=applied_journal_entry_ids,
        currency="USD",
        source_event_id=EventId("evt_settlement_correction_duplicate"),
        created_at=CREATED_AT + timedelta(seconds=1),
    )

    assert duplicate.applied is False
    assert duplicate.duplicate_correction is True
    assert duplicate.position == first.position
    assert duplicate.cash_balance == first.cash_balance
    assert duplicate.correction_accounting is None
    assert duplicate.cash_projection is None
    assert duplicate.journal_entry is None
    assert duplicate.applied_journal_entry_ids == applied_journal_entry_ids


def test_build_settlement_correction_journal_entry_rejects_wrong_correction_reference() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    previous_settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    corrected_settlement = _corrected_settlement(
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
        correction_of_settlement_id="set_other_settlement",
    )

    with pytest.raises(PortfolioProjectionError, match="reference previous settlement"):
        build_settlement_correction_journal_entry(
            original_position=position,
            previous_settlement=previous_settlement,
            corrected_settlement=corrected_settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


def test_apply_settlement_correction_once_rejects_stale_correction() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00")
    previous_settlement = _settlement(winning_outcome_ids=("out_no",), payout_per_unit="1")
    first = apply_settlement_once(
        position=position,
        cash_balance=cash_balance,
        settlement=previous_settlement,
        applied_journal_entry_ids=frozenset(),
        currency="USD",
        source_event_id=SOURCE_EVENT_ID,
        created_at=CREATED_AT,
    )
    corrected_settlement = _corrected_settlement(
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
        settled_at=first.position.last_updated_at - timedelta(seconds=1),
    )

    with pytest.raises(PortfolioProjectionError, match="older than the position update horizon"):
        apply_settlement_correction_once(
            original_position=position,
            settled_position=first.position,
            cash_balance=first.cash_balance,
            previous_settlement=previous_settlement,
            corrected_settlement=corrected_settlement,
            applied_journal_entry_ids=first.applied_journal_entry_ids,
            currency="USD",
            source_event_id=EventId("evt_settlement_correction_stale"),
            created_at=CREATED_AT + timedelta(seconds=1),
        )


def test_apply_settlement_to_position_rejects_stale_settlement() -> None:
    position = _position(
        quantity="10",
        average_entry_price="0.40",
        last_updated_at=SETTLED_AT + timedelta(seconds=1),
    )
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    with pytest.raises(PortfolioProjectionError, match="older than the position update horizon"):
        apply_settlement_to_position(
            position=position,
            settlement=settlement,
            currency="USD",
        )


def test_apply_settlement_to_position_rejects_position_currency_mismatch() -> None:
    position = _position(
        quantity="10",
        average_entry_price="0.40",
        realized_pnl=Money(amount=Decimal("0"), currency="EUR"),
    )
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    with pytest.raises(PortfolioProjectionError, match="realized_pnl currency"):
        apply_settlement_to_position(
            position=position,
            settlement=settlement,
            currency="USD",
        )


def test_apply_settlement_once_rejects_cash_balance_mismatch() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    cash_balance = _cash_balance(available="100.00", reserved="5.00", account_id="acct_other")
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    with pytest.raises(PortfolioProjectionError, match="cash balance account_id"):
        apply_settlement_once(
            position=position,
            cash_balance=cash_balance,
            settlement=settlement,
            applied_journal_entry_ids=frozenset(),
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


def test_build_settlement_journal_entry_rejects_unsettled_settlement() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(
        status=SettlementStatus.FINALIZED,
        settled_at=None,
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )

    with pytest.raises(PortfolioProjectionError, match=r"status in \{settled\}"):
        build_settlement_journal_entry(
            position=position,
            settlement=settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


def test_build_settlement_journal_entry_rejects_mismatched_market() -> None:
    position = _position(quantity="10", average_entry_price="0.40")
    settlement = _settlement(
        market_id="mkt_other_settlement",
        winning_outcome_ids=("out_yes",),
        payout_per_unit="1",
    )

    with pytest.raises(PortfolioProjectionError, match="market_id"):
        build_settlement_journal_entry(
            position=position,
            settlement=settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


def test_build_settlement_journal_entry_rejects_missing_average_entry_price() -> None:
    position = _position(quantity="10", average_entry_price=None)
    settlement = _settlement(winning_outcome_ids=("out_yes",), payout_per_unit="1")

    with pytest.raises(PortfolioProjectionError, match="average_entry_price"):
        build_settlement_journal_entry(
            position=position,
            settlement=settlement,
            currency="USD",
            source_event_id=SOURCE_EVENT_ID,
            created_at=CREATED_AT,
        )


def _position(
    *,
    quantity: str,
    average_entry_price: str | None,
    market_id: str = "mkt_settlement_001",
    outcome_id: str = "out_yes",
    exchange: str = "kalshi",
    last_updated_at: datetime = UPDATED_AT,
    realized_pnl: Money | None = None,
) -> Position:
    return Position(
        position_id="pos_settlement_001",
        exchange=exchange,
        account_id="acct_settlement_001",
        market_id=market_id,
        contract_id="ctr_settlement_001",
        outcome_id=outcome_id,
        quantity=quantity,
        average_entry_price=average_entry_price,
        realized_pnl=realized_pnl or _money("0"),
        unrealized_pnl=_money("0"),
        fees_paid=_money("0"),
        rebates_received=_money("0"),
        opened_at=OPENED_AT,
        last_updated_at=last_updated_at,
        aggregate_version=1,
    )


def _verified_position(
    *,
    quantity: str,
    average_entry_price: str,
    carrying_cost: str,
    realized_pnl: Money | None = None,
    last_updated_at: datetime = UPDATED_AT,
) -> PositionV2:
    legacy = _position(
        quantity=quantity,
        average_entry_price=average_entry_price,
        realized_pnl=realized_pnl,
        last_updated_at=last_updated_at,
    )
    return PositionV2.model_validate(
        {**legacy.model_dump(), "carrying_cost": _money(carrying_cost)}
    )


def _settlement(
    *,
    settlement_id: str = "set_settlement_001",
    market_id: str = "mkt_settlement_001",
    exchange: str = "kalshi",
    status: SettlementStatus = SettlementStatus.SETTLED,
    winning_outcome_ids: tuple[str, ...],
    payout_per_unit: str,
    settled_at: datetime | None = SETTLED_AT,
    correction_of_settlement_id: str | None = None,
) -> Settlement:
    return Settlement(
        settlement_id=settlement_id,
        market_id=market_id,
        exchange=exchange,
        status=status,
        winning_outcome_ids=winning_outcome_ids,
        resolved_at=RESOLVED_AT,
        finalized_at=FINALIZED_AT,
        settled_at=settled_at,
        payout_per_unit=payout_per_unit,
        source="exchange",
        source_reference="settlement-source-001",
        correction_of_settlement_id=correction_of_settlement_id,
    )


def _corrected_settlement(
    *,
    settlement_id: str = "set_settlement_correction_001",
    winning_outcome_ids: tuple[str, ...],
    payout_per_unit: str,
    settled_at: datetime | None = CREATED_AT,
    correction_of_settlement_id: str | None = "set_settlement_001",
) -> Settlement:
    return _settlement(
        settlement_id=settlement_id,
        status=SettlementStatus.CORRECTED,
        winning_outcome_ids=winning_outcome_ids,
        payout_per_unit=payout_per_unit,
        settled_at=settled_at,
        correction_of_settlement_id=correction_of_settlement_id,
    )


def _money(amount: str) -> Money:
    return Money(amount=Decimal(amount), currency="USD")


def _cash_balance(
    *,
    available: str,
    reserved: str,
    account_id: str = "acct_settlement_001",
) -> CashBalance:
    available_decimal = Decimal(available)
    reserved_decimal = Decimal(reserved)
    return CashBalance(
        balance_id=derive_cash_balance_id(
            exchange="kalshi",
            account_id=account_id,
            currency="USD",
        ),
        exchange="kalshi",
        account_id=account_id,
        currency="USD",
        available=available_decimal,
        reserved=reserved_decimal,
        total=available_decimal + reserved_decimal,
        captured_at=UPDATED_AT,
    )


def _line_amounts(journal: AccountingJournalEntry) -> list[tuple[str, Decimal]]:
    return [(line.account_code, line.amount) for line in journal.lines]


def _journal_total(journal: AccountingJournalEntry) -> Decimal:
    return sum((line.amount for line in journal.lines), start=Decimal("0"))
