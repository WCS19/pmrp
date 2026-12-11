"""Canonical order fill events bind portfolio effects to one execution transition."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from pmrp.events import default_event_type_registry
from pmrp.schemas import (
    ORDER_FILLED_EVENT_TYPE,
    ORDER_PARTIALLY_FILLED_EVENT_TYPE,
    EventEnvelope,
    Fill,
    Order,
    OrderFilledEvent,
    OrderPartiallyFilledEvent,
    OrderStateTransition,
    Side,
    get_schema_model,
)
from pmrp.schemas.enums import LiquidityRole, OrderStatus, OrderType, TimeInForce
from pmrp.schemas.serialization import canonical_json

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("model", "status", "event_type"),
    [
        (
            OrderPartiallyFilledEvent,
            OrderStatus.PARTIALLY_FILLED,
            ORDER_PARTIALLY_FILLED_EVENT_TYPE,
        ),
        (OrderFilledEvent, OrderStatus.FILLED, ORDER_FILLED_EVENT_TYPE),
    ],
)
def test_canonical_fill_contract_round_trips_and_is_registered(
    model: type[OrderPartiallyFilledEvent] | type[OrderFilledEvent],
    status: OrderStatus,
    event_type: str,
) -> None:
    envelope, fill, order, transition = _fixtures(status, event_type)
    event = model(envelope=envelope, fill=fill, order=order, transition=transition)
    registration = default_event_type_registry().get(event_type)
    assert get_schema_model(registration.schema_name, registration.schema_version) is model
    assert model.model_validate_json(canonical_json(event)) == event


@pytest.mark.parametrize(
    ("target", "update", "error"),
    [
        ("envelope", {"account_id": "acct_other"}, "account_id"),
        ("envelope", {"schema_version": 2}, "schema version"),
        ("fill", {"side": Side.SELL}, "fill identity"),
        ("fill", {"price": Decimal("0.8")}, "respect the order limit"),
        ("fill", {"quantity": Decimal("4")}, "quantities"),
        ("transition", {"source_event_id": "evt_other"}, "transition must advance"),
        ("transition", {"previous_status": OrderStatus.CANCELLED}, "transition must advance"),
        ("transition", {"aggregate_version_before": 1}, "transition must advance"),
    ],
)
def test_fill_event_rejects_inconsistent_execution_evidence(
    target: str, update: dict[str, object], error: str
) -> None:
    envelope, fill, order, transition = _fixtures(
        OrderStatus.PARTIALLY_FILLED, ORDER_PARTIALLY_FILLED_EVENT_TYPE
    )
    values = {"envelope": envelope, "fill": fill, "order": order, "transition": transition}
    values[target] = values[target].model_copy(update=update)
    with pytest.raises(ValidationError, match=error):
        OrderPartiallyFilledEvent.model_validate(values)


def test_fill_event_rejects_fabricated_or_missing_prior_fills() -> None:
    envelope, fill, order, transition = _fixtures(OrderStatus.FILLED, ORDER_FILLED_EVENT_TYPE)
    with pytest.raises(ValidationError, match="quantities"):
        OrderFilledEvent(
            envelope=envelope,
            fill=fill.model_copy(update={"quantity": Decimal("1")}),
            order=order,
            transition=transition,
        )
    with pytest.raises(ValidationError, match="quantities"):
        OrderFilledEvent(
            envelope=envelope,
            fill=fill,
            order=order,
            transition=transition.model_copy(
                update={"previous_status": OrderStatus.PARTIALLY_FILLED}
            ),
        )


@pytest.mark.parametrize("quantity", [Decimal("1"), Decimal("3")])
def test_cancel_race_can_complete_an_order_with_or_without_prior_fills(quantity: Decimal) -> None:
    envelope, fill, order, transition = _fixtures(OrderStatus.FILLED, ORDER_FILLED_EVENT_TYPE)
    event = OrderFilledEvent(
        envelope=envelope,
        fill=fill.model_copy(update={"quantity": quantity}),
        order=order,
        transition=transition.model_copy(update={"previous_status": OrderStatus.CANCELLING}),
    )
    assert event.fill.quantity == quantity


def _fixtures(
    status: OrderStatus, event_type: str
) -> tuple[EventEnvelope, Fill, Order, OrderStateTransition]:
    complete = status is OrderStatus.FILLED
    order = Order(
        order_id="ord_paper_event",
        intent_id="intent_paper_event",
        strategy_id="strat_paper_event",
        risk_decision_id="risk_paper_event",
        exchange="kalshi",
        account_id="acct_paper_event",
        market_id="mkt_paper_event",
        contract_id="ctr_paper_event",
        outcome_id="out_yes",
        side=Side.BUY,
        quantity="3",
        filled_quantity="3" if complete else "1",
        remaining_quantity="0" if complete else "2",
        limit_price="0.5",
        average_fill_price="0.4",
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.IOC,
        post_only=False,
        reduce_only=False,
        status=status,
        client_order_id="paper-order-event-client",
        created_at=NOW,
        last_updated_at=NOW,
        aggregate_version=4,
    )
    envelope = EventEnvelope(
        event_id="evt_paper_order_fill",
        event_type=event_type,
        schema_version=1,
        occurred_at=NOW,
        received_at=NOW,
        published_at=NOW,
        producer="paper",
        exchange=order.exchange,
        account_id=order.account_id,
        order_id=order.order_id,
        market_id=order.market_id,
        strategy_id=order.strategy_id,
        correlation_id="corr_paper_event",
        causation_id="evt_paper_risk_approval",
    )
    fill = Fill(
        fill_id="fill_paper_event",
        exchange_fill_id="paper-event-fill",
        order_id=order.order_id,
        client_order_id=order.client_order_id,
        exchange=order.exchange,
        account_id=order.account_id,
        market_id=order.market_id,
        contract_id=order.contract_id,
        outcome_id=order.outcome_id,
        side=order.side,
        price="0.4",
        quantity="3" if complete else "1",
        liquidity_role=LiquidityRole.TAKER,
        exchange_occurred_at=NOW,
        received_at=NOW,
    )
    transition = OrderStateTransition(
        transition_id="transition_paper_event",
        order_id=order.order_id,
        previous_status=OrderStatus.ACCEPTED,
        current_status=status,
        occurred_at=NOW,
        source_event_id=envelope.event_id,
        aggregate_version_before=3,
        aggregate_version_after=4,
    )
    return envelope, fill, order, transition
