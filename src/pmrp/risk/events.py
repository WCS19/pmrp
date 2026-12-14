"""Factories for canonical risk event contracts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from pmrp.events import EventFactory
from pmrp.risk.errors import RiskInputError
from pmrp.risk.service import RiskEvaluationResult
from pmrp.schemas.enums import RiskDecisionStatus
from pmrp.schemas.events import (
    RISK_APPROVED_EVENT_TYPE,
    RISK_CHECK_REQUESTED_EVENT_TYPE,
    RISK_KILL_SWITCH_ACTIVATED_EVENT_TYPE,
    RISK_KILL_SWITCH_RELEASED_EVENT_TYPE,
    RISK_LIMIT_BREACHED_EVENT_TYPE,
    RISK_REJECTED_EVENT_TYPE,
    KillSwitchActivatedEvent,
    KillSwitchReleasedEvent,
    OrderBookSnapshotEvent,
    RiskApprovedEvent,
    RiskCheckRequestedEvent,
    RiskLimitBreachedEvent,
    RiskRejectedEvent,
)
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.orders import ApprovedOrder, OrderIntent
from pmrp.schemas.risk import KillSwitchState, RiskBreach, RiskDecision, RiskInputSnapshot
from pmrp.schemas.serialization import canonical_sha256

RiskEvaluationCanonicalEvent = RiskApprovedEvent | RiskRejectedEvent | RiskLimitBreachedEvent
MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE = "market_data_snapshot_hash"
MARKET_DATA_EVENT_ID_ATTRIBUTE = "market_data_event_id"


@dataclass(frozen=True, slots=True)
class RiskEventFactory:
    """Build canonical risk events with validated envelope lineage."""

    event_factory: EventFactory
    producer: str = "risk"

    def build_check_requested_event(
        self,
        intent: OrderIntent,
        input_snapshot: RiskInputSnapshot,
        *,
        source_book: OrderBookSnapshotEvent | None = None,
    ) -> RiskCheckRequestedEvent:
        """Build the event that records a pre-trade risk check request."""

        source_id: EventId | None = None
        attributes: dict[str, object] = {}
        if source_book is not None:
            book = source_book.snapshot
            if (
                book.market_id != intent.market_id
                or book.contract_id != intent.contract_id
                or book.exchange != input_snapshot.exchange
                or book.received_at > input_snapshot.captured_at
                or (
                    book.exchange_occurred_at is not None
                    and book.exchange_occurred_at > input_snapshot.captured_at
                )
                or source_book.envelope.correlation_id != intent.correlation_id
            ):
                raise RiskInputError("risk source book does not match the intent and snapshot")
            source_id = source_book.envelope.event_id
            attributes = {
                MARKET_DATA_EVENT_ID_ATTRIBUTE: str(source_id),
                MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE: canonical_sha256(book),
            }
        return RiskCheckRequestedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_CHECK_REQUESTED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=input_snapshot.captured_at,
                exchange=input_snapshot.exchange,
                market_id=intent.market_id,
                account_id=input_snapshot.account_id,
                strategy_id=intent.strategy_id,
                correlation_id=intent.correlation_id,
                causation_id=source_id,
                attributes=attributes,
            ),
            intent=intent,
            input_snapshot=input_snapshot,
        )

    def build_approved_event(
        self,
        decision: RiskDecision,
        approved_order: ApprovedOrder,
        *,
        request: RiskCheckRequestedEvent | None = None,
    ) -> RiskApprovedEvent:
        """Build the event that records an approved risk decision."""

        causation_id, attributes = _decision_request_lineage(request, decision)
        if request is not None and (
            approved_order.exchange != request.input_snapshot.exchange
            or approved_order.account_id != request.input_snapshot.account_id
            or approved_order.strategy_id != request.intent.strategy_id
            or approved_order.market_id != request.intent.market_id
            or approved_order.contract_id != request.intent.contract_id
            or approved_order.outcome_id != request.intent.outcome_id
        ):
            raise RiskInputError("approved order scope does not match its risk check request")
        return RiskApprovedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_APPROVED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=decision.evaluated_at,
                exchange=approved_order.exchange,
                market_id=approved_order.market_id,
                account_id=approved_order.account_id,
                strategy_id=approved_order.strategy_id,
                order_id=approved_order.order_id,
                correlation_id=decision.correlation_id,
                causation_id=causation_id,
                attributes=attributes,
            ),
            decision=decision,
            approved_order=approved_order,
        )

    def build_rejected_event(
        self,
        decision: RiskDecision,
        *,
        intent: OrderIntent | None = None,
        request: RiskCheckRequestedEvent | None = None,
    ) -> RiskRejectedEvent:
        """Build the event that records a rejected risk decision."""

        if request is not None:
            if intent is not None and intent != request.intent:
                raise RiskInputError("rejection intent does not match the risk check request")
            intent = request.intent
        if intent is not None:
            _validate_decision_intent_lineage(decision, intent)
        causation_id, attributes = _decision_request_lineage(request, decision)
        return RiskRejectedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_REJECTED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=decision.evaluated_at,
                market_id=intent.market_id if intent is not None else None,
                strategy_id=intent.strategy_id if intent is not None else None,
                correlation_id=decision.correlation_id,
                causation_id=causation_id,
                attributes=attributes,
            ),
            decision=decision,
        )

    def build_limit_breached_event(self, breach: RiskBreach) -> RiskLimitBreachedEvent:
        """Build the event that records a risk limit breach."""

        return RiskLimitBreachedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_LIMIT_BREACHED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=breach.detected_at,
                correlation_id=breach.correlation_id,
            ),
            breach=breach,
        )

    def build_kill_switch_activated_event(
        self,
        state: KillSwitchState,
    ) -> KillSwitchActivatedEvent:
        """Build the event that records kill-switch activation."""

        return KillSwitchActivatedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_KILL_SWITCH_ACTIVATED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=_required_datetime(
                    state.activated_at,
                    field_name="activated_at",
                ),
            ),
            state=state,
        )

    def build_kill_switch_released_event(
        self,
        state: KillSwitchState,
    ) -> KillSwitchReleasedEvent:
        """Build the event that records kill-switch release."""

        return KillSwitchReleasedEvent(
            envelope=self.event_factory.create_envelope(
                event_type=RISK_KILL_SWITCH_RELEASED_EVENT_TYPE,
                producer=self.producer,
                occurred_at=_required_datetime(
                    state.released_at,
                    field_name="released_at",
                ),
            ),
            state=state,
        )

    def build_evaluation_events(
        self,
        result: RiskEvaluationResult,
        *,
        breaches: tuple[RiskBreach, ...] | None = None,
        intent: OrderIntent | None = None,
        request: RiskCheckRequestedEvent | None = None,
    ) -> tuple[RiskEvaluationCanonicalEvent, ...]:
        """Build the canonical events implied by one persisted risk evaluation."""

        decision_event: RiskApprovedEvent | RiskRejectedEvent
        if result.decision.status is RiskDecisionStatus.APPROVED:
            if result.approved_order is None:
                msg = "approved risk evaluation result requires approved_order to build event"
                raise ValueError(msg)
            decision_event = self.build_approved_event(
                result.decision, result.approved_order, request=request
            )
        elif result.decision.status is RiskDecisionStatus.REJECTED:
            decision_event = self.build_rejected_event(
                result.decision, intent=intent, request=request
            )
        else:
            msg = "risk evaluation events require an approved or rejected decision"
            raise ValueError(msg)

        effective_breaches = result.breaches if breaches is None else breaches
        breach_events = tuple(
            self.build_limit_breached_event(breach) for breach in effective_breaches
        )
        return (decision_event, *breach_events)


def _decision_request_lineage(
    request: RiskCheckRequestedEvent | None, decision: RiskDecision
) -> tuple[EventId | None, dict[str, object]]:
    if request is None:
        return None, {}
    _validate_decision_intent_lineage(decision, request.intent)
    if decision.input_snapshot_id != request.input_snapshot.risk_input_snapshot_id:
        raise RiskInputError("risk decision does not match the check request snapshot")
    if decision.evaluated_at < request.input_snapshot.captured_at:
        raise RiskInputError("risk decision predates the check request snapshot")
    attributes = {
        key: request.envelope.attributes[key]
        for key in (MARKET_DATA_EVENT_ID_ATTRIBUTE, MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE)
        if key in request.envelope.attributes
    }
    return request.envelope.event_id, attributes


def _validate_decision_intent_lineage(decision: RiskDecision, intent: OrderIntent) -> None:
    if decision.intent_id != intent.intent_id:
        msg = "risk decision intent_id must match intent"
        raise ValueError(msg)
    if decision.correlation_id != intent.correlation_id:
        msg = "risk decision correlation_id must match intent"
        raise ValueError(msg)


def _required_datetime(value: datetime | None, *, field_name: str) -> datetime:
    if value is None:
        msg = f"kill-switch {field_name} is required to build event"
        raise ValueError(msg)
    return value
