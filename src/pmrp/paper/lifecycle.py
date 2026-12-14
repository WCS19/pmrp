"""Convert one paper plan into canonical order history and fill events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext

from pmrp.events import EventFactory
from pmrp.paper.execution import PaperFillPlanner
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, reporting_average_from_notional
from pmrp.schemas.enums import OrderStatus, RiskDecisionStatus, TimeInForce
from pmrp.schemas.events import (
    ORDER_FILLED_EVENT_TYPE,
    ORDER_PARTIALLY_FILLED_EVENT_TYPE,
    OrderFilledEvent,
    OrderPartiallyFilledEvent,
    RiskApprovedEvent,
)
from pmrp.schemas.identifiers import EventId, OrderId
from pmrp.schemas.market_data import OrderBookSnapshot
from pmrp.schemas.orders import Order, OrderStateTransition
from pmrp.schemas.serialization import canonical_sha256
from pmrp.simulation.errors import SimulationInputError

type PaperOrderFillEvent = OrderFilledEvent | OrderPartiallyFilledEvent
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class PaperOrderOutcome:
    """A complete proposed order history, with one accounting input per fill."""

    order: Order
    snapshot_hash: str
    transitions: tuple[OrderStateTransition, ...]
    fill_events: tuple[PaperOrderFillEvent, ...]


@dataclass(frozen=True, slots=True)
class PaperOrderLifecycle:
    """Construct immediate paper order projections without persistence or submission."""

    event_factory: EventFactory

    def project(
        self, approval: RiskApprovedEvent, book: OrderBookSnapshot, *, planner: PaperFillPlanner
    ) -> PaperOrderOutcome:
        """Build a candidate from source evidence; callers claim the entire outcome once."""

        approved = approval.approved_order
        decision = approval.decision
        parent = approval.envelope.event_id
        if (
            decision.status is not RiskDecisionStatus.APPROVED
            or approved.risk_decision_id != decision.risk_decision_id
            or approved.quantity != decision.approved_quantity
            or approved.limit_price != decision.approved_limit_price
            or approved.approved_at != decision.evaluated_at
            or approval.envelope.occurred_at != decision.evaluated_at
            or approved.approval_expires_at != decision.approval_expires_at
        ):
            raise SimulationInputError(
                "paper plan does not match the approved order",
                reason_code="paper_plan_lineage_invalid",
            )
        plan = planner.plan(approved, book, claimed_plan=None)
        evaluated = plan.evaluated_at
        transitions: list[OrderStateTransition] = []
        events: list[PaperOrderFillEvent] = []

        def advance(
            status: OrderStatus,
            occurred_at: datetime,
            source: EventId,
            reason: str | None = None,
            evidence: str | None = None,
        ) -> OrderStateTransition:
            transition = _transition(
                approved.order_id,
                transitions,
                status,
                occurred_at,
                source,
                reason=reason,
                reason_text=evidence,
            )
            transitions.append(transition)
            return transition

        def projection(*, filled: Decimal, notional: Decimal) -> Order:
            latest = transitions[-1]
            return Order(
                order_id=approved.order_id,
                intent_id=approved.intent_id,
                strategy_id=approved.strategy_id,
                risk_decision_id=approved.risk_decision_id,
                exchange=approved.exchange,
                account_id=approved.account_id,
                market_id=approved.market_id,
                contract_id=approved.contract_id,
                outcome_id=approved.outcome_id,
                side=approved.side,
                quantity=approved.quantity,
                filled_quantity=filled,
                remaining_quantity=approved.quantity - filled,
                limit_price=approved.limit_price,
                average_fill_price=reporting_average_from_notional(notional, quantity=filled),
                order_type=approved.order_type,
                time_in_force=approved.time_in_force,
                post_only=approved.post_only,
                reduce_only=approved.reduce_only,
                status=latest.current_status,
                client_order_id=approved.client_order_id,
                created_at=approved.approved_at,
                submitted_at=evaluated,
                accepted_at=evaluated,
                last_updated_at=latest.occurred_at,
                expires_at=approved.approval_expires_at,
                aggregate_version=latest.aggregate_version_after,
            )

        with localcontext(ledger_arithmetic_context()):
            if (
                plan.cancelled_quantity < _ZERO
                or sum((fill.quantity for fill in plan.fills), _ZERO) + plan.cancelled_quantity
                != approved.quantity
            ):
                raise SimulationInputError(
                    "paper plan quantities do not account for the order",
                    reason_code="paper_plan_quantity_invalid",
                )
            advance(
                OrderStatus.CREATED,
                approved.approved_at,
                parent,
                "paper_approval_evidence",
                canonical_sha256(approval),
            )
            for status in (OrderStatus.RISK_PENDING, OrderStatus.APPROVED):
                advance(status, approved.approved_at, parent)
            for status in (OrderStatus.SUBMITTING, OrderStatus.SUBMITTED, OrderStatus.ACCEPTED):
                advance(status, evaluated, parent)

            filled, notional = _ZERO, _ZERO
            for fill in plan.fills:
                filled += fill.quantity
                notional += fill.price * fill.quantity
                complete = filled == approved.quantity
                digest = canonical_sha256(
                    {
                        "schema": "pmrp.paper.fill_event.v1",
                        "approval_event_id": parent,
                        "fill_id": fill.fill_id,
                    }
                ).removeprefix("sha256:")
                envelope = self.event_factory.create_envelope(
                    event_type=(
                        ORDER_FILLED_EVENT_TYPE if complete else ORDER_PARTIALLY_FILLED_EVENT_TYPE
                    ),
                    schema_version=1,
                    event_id=EventId(f"evt_paper_{digest[:32]}"),
                    producer="paper",
                    occurred_at=evaluated,
                    received_at=fill.received_at,
                    published_at=evaluated,
                    exchange=approved.exchange,
                    account_id=approved.account_id,
                    market_id=approved.market_id,
                    strategy_id=approved.strategy_id,
                    order_id=approved.order_id,
                    causation_id=parent,
                    correlation_id=approved.correlation_id,
                    attributes={"execution_mode": "paper", "snapshot_hash": plan.snapshot_hash},
                )
                transition = advance(
                    OrderStatus.FILLED if complete else OrderStatus.PARTIALLY_FILLED,
                    evaluated,
                    envelope.event_id,
                )
                model = OrderFilledEvent if complete else OrderPartiallyFilledEvent
                events.append(
                    model(
                        envelope=envelope,
                        fill=fill,
                        order=projection(filled=filled, notional=notional),
                        transition=transition,
                    )
                )
            if plan.cancelled_quantity:
                cancellation_source = events[-1].envelope.event_id if events else parent
                reason = (
                    "paper_fok_unfilled"
                    if approved.time_in_force is TimeInForce.FOK
                    else "paper_ioc_remainder"
                )
                for status in (
                    OrderStatus.CANCEL_REQUESTED,
                    OrderStatus.CANCELLING,
                    OrderStatus.CANCELLED,
                ):
                    advance(status, evaluated, cancellation_source, reason, plan.snapshot_hash)
            final_order = projection(filled=filled, notional=notional)
        return PaperOrderOutcome(final_order, plan.snapshot_hash, tuple(transitions), tuple(events))


def _transition(
    order_id: OrderId,
    history: list[OrderStateTransition],
    status: OrderStatus,
    occurred_at: datetime,
    source: EventId,
    *,
    reason: str | None,
    reason_text: str | None,
) -> OrderStateTransition:
    version = len(history)
    digest = canonical_sha256(
        {
            "schema": "pmrp.paper.order_transition.v1",
            "order_id": order_id,
            "version": version + 1,
            "status": status.value,
            "occurred_at": occurred_at,
            "source_event_id": source,
            "reason_code": reason,
            "reason_text": reason_text,
        }
    ).removeprefix("sha256:")
    return OrderStateTransition(
        transition_id=f"transition_paper_{digest[:32]}",
        order_id=order_id,
        previous_status=history[-1].current_status if history else None,
        current_status=status,
        occurred_at=occurred_at,
        source_event_id=source,
        reason_code=reason,
        reason_text=reason_text,
        aggregate_version_before=version,
        aggregate_version_after=version + 1,
    )
