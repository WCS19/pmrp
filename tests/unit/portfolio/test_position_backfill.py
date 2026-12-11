"""Legacy basis verification uses posted cost instead of a rounded average."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

import pytest

from pmrp.clock import FrozenClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.portfolio import (
    PortfolioEventFactory,
    PortfolioProjectionError,
    apply_fill_to_position,
    build_fill_journal_entry,
)
from pmrp.portfolio.position_backfill import LegacyFillPosting, verify_legacy_position_basis
from pmrp.schemas.enums import LiquidityRole, Side
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.numeric import Money
from pmrp.schemas.orders import Fill
from pmrp.schemas.portfolio import Position

pytestmark = pytest.mark.unit
NOW = datetime(2026, 10, 5, 12, tzinfo=UTC)


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
def test_backfill_uses_exact_posted_cost_for_both_position_directions(side: Side) -> None:
    position, postings = _history((side, "1", "1"), (side, "2", "0"))
    stored = position.model_copy(update={"average_entry_price": Decimal("0.333333333333333333")})
    with localcontext() as context:
        context.prec = 4
        result = verify_legacy_position_basis(stored, postings)
    assert result.position.carrying_cost.amount == Decimal("1")
    assert result.position.average_entry_price == Decimal("0.333333333333333333")
    assert result.position.quantity == position.quantity
    assert result.position.aggregate_version == position.aggregate_version + 1
    assert result.last_legacy_event_id == postings[-1].event.envelope.event_id
    assert result.posting_count == 2
    assert (
        verify_legacy_position_basis(position, postings).evidence_sha256 == result.evidence_sha256
    )


def test_backfill_accepts_a_fully_cleared_flat_ledger() -> None:
    position, postings = _history((Side.BUY, "2", "0.5"), (Side.SELL, "2", "0.75"))
    result = verify_legacy_position_basis(position, postings)
    assert result.position.quantity == 0
    assert result.position.carrying_cost.amount == 0
    assert result.position.average_entry_price is None
    assert result.position.realized_pnl.amount == Decimal("0.5")


def test_backfill_holds_missing_out_of_order_or_unmatched_history() -> None:
    position, postings = _history((Side.BUY, "1", "1"), (Side.BUY, "2", "0"))
    with pytest.raises(PortfolioProjectionError, match="does not cover every version"):
        verify_legacy_position_basis(position, postings[1:])
    with pytest.raises(PortfolioProjectionError, match="unverifiable fill posting"):
        verify_legacy_position_basis(position, tuple(reversed(postings)))
    mismatched = position.model_copy(update={"quantity": Decimal("4")})
    with pytest.raises(PortfolioProjectionError, match="does not reach the current projection"):
        verify_legacy_position_basis(mismatched, postings)


def test_backfill_holds_a_nonzero_residual_after_a_complete_close() -> None:
    position, (opened, closed) = _history((Side.BUY, "2", "0.5"), (Side.SELL, "2", "0.75"))
    cash, cost, pnl = closed.journal.lines
    journal = closed.journal.model_copy(
        update={
            "lines": (
                cash,
                cost.model_copy(update={"amount": Decimal("-0.9")}),
                pnl.model_copy(update={"amount": Decimal("-0.6")}),
            )
        }
    )
    with pytest.raises(PortfolioProjectionError, match="close does not reconcile"):
        verify_legacy_position_basis(
            position, (opened, LegacyFillPosting(closed.event, journal, closed.original_fill))
        )


def test_backfill_holds_inexact_posted_amounts_instead_of_rounding() -> None:
    position, (opened,) = _history((Side.BUY, "1e-10", "1e-9"))
    with pytest.raises(
        PortfolioProjectionError, match="historical journal line exceeds ledger scale"
    ):
        verify_legacy_position_basis(position, (opened,))
    rounded = opened.journal.model_copy(
        update={
            "lines": tuple(
                line.model_copy(update={"amount": Decimal("0")}) for line in opened.journal.lines
            )
        }
    )
    with pytest.raises(
        PortfolioProjectionError, match="original opening cash leg exceeds ledger scale"
    ):
        verify_legacy_position_basis(
            position, (LegacyFillPosting(opened.event, rounded, opened.original_fill),)
        )


def test_backfill_does_not_offset_residual_close_basis_with_a_reversal_opening() -> None:
    position, (opened, reversed_posting) = _history((Side.BUY, "2", "0.5"), (Side.SELL, "3", "0.5"))
    assert verify_legacy_position_basis(
        position, (opened, reversed_posting)
    ).position.carrying_cost.amount == Decimal("0.5")
    cash, closing_cost, pnl, opening_cost = reversed_posting.journal.lines
    wrong = reversed_posting.journal.model_copy(
        update={
            "lines": (
                cash,
                closing_cost.model_copy(update={"amount": Decimal("-0.999999999999999999")}),
                pnl.model_copy(update={"amount": Decimal("-1e-18")}),
                opening_cost,
            )
        }
    )
    with pytest.raises(PortfolioProjectionError, match="close does not reconcile"):
        verify_legacy_position_basis(
            position,
            (
                opened,
                LegacyFillPosting(reversed_posting.event, wrong, reversed_posting.original_fill),
            ),
        )


def test_backfill_rejects_offsetting_errors_in_separate_cash_lines() -> None:
    position, (opened,) = _history(
        (Side.BUY, "2", "0.5"), fee=Money(amount=Decimal("0.1"), currency="USD")
    )
    trade_cash, cost, fee_cash, fee = opened.journal.lines
    changed = opened.journal.model_copy(
        update={
            "lines": (
                trade_cash.model_copy(update={"amount": Decimal("-1.01")}),
                cost,
                fee_cash.model_copy(update={"amount": Decimal("-0.09")}),
                fee,
            )
        }
    )
    with pytest.raises(PortfolioProjectionError, match="individual economic legs"):
        verify_legacy_position_basis(
            position, (LegacyFillPosting(opened.event, changed, opened.original_fill),)
        )


def _history(
    *inputs: tuple[Side, str, str],
    fee: Money | None = None,
) -> tuple[Position, tuple[LegacyFillPosting, ...]]:
    factory = PortfolioEventFactory(
        EventFactory(
            clock=FrozenClock(NOW + timedelta(minutes=1)),
            registry=default_event_type_registry(),
            identifier_generator=DeterministicEventIdentifierGenerator(),
        )
    )
    prior = None
    postings = []
    for sequence, (side, quantity, price) in enumerate(inputs):
        occurred = NOW + timedelta(seconds=sequence)
        fill = Fill(
            fill_id=f"fill_backfill_{sequence}",
            exchange_fill_id=f"exchange_fill_{sequence}",
            order_id="ord_backfill",
            client_order_id="client_backfill",
            exchange="kalshi",
            account_id="acct_backfill",
            market_id="mkt_backfill",
            contract_id="ctr_backfill",
            outcome_id="out_yes",
            side=side,
            price=Decimal(price),
            quantity=Decimal(quantity),
            liquidity_role=LiquidityRole.UNKNOWN,
            fee=fee,
            exchange_occurred_at=occurred,
            received_at=occurred,
        )
        source = EventId(f"evt_backfill_source_{sequence}")
        projection = apply_fill_to_position(prior, fill, currency="USD")
        journal = build_fill_journal_entry(
            fill=fill, projection=projection, source_event_id=source, created_at=occurred
        )
        event = factory.build_position_changed_event(
            current_position=projection.position,
            previous_position=prior,
            source_fill_id=fill.fill_id,
            causation_id=source,
        )
        postings.append(LegacyFillPosting(event, journal, fill))
        prior = projection.position
    assert prior is not None
    return prior, tuple(postings)
