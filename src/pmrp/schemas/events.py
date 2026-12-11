"""Canonical event envelope schema."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar, Self

from pydantic import Field, field_serializer, field_validator, model_validator

from pmrp.schemas.base import CanonicalModel
from pmrp.schemas.enums import DataQualityFlag, HealthStatus, OrderStatus, RiskDecisionStatus, Side
from pmrp.schemas.identifiers import (
    AccountId,
    CausationRef,
    CorrelationId,
    EventId,
    FillId,
    MarketId,
    OrderId,
    ReplaySessionId,
    SimulationSessionId,
    StrategyId,
)
from pmrp.schemas.immutability import freeze_canonical_mapping, thaw_canonical_mapping
from pmrp.schemas.market_data import OrderBookDelta, OrderBookSnapshot, Trade
from pmrp.schemas.orders import ApprovedOrder, Fill, Order, OrderIntent, OrderStateTransition
from pmrp.schemas.portfolio import (
    CashBalance,
    PnlAttribution,
    Position,
    PositionV2,
    ReconciliationResult,
    ReconciliationStatus,
)
from pmrp.schemas.risk import KillSwitchState, RiskBreach, RiskDecision, RiskInputSnapshot
from pmrp.schemas.strategy import Signal, StrategyInstance
from pmrp.schemas.time import UTCDateTime
from pmrp.schemas.versions import SchemaVersion

_DOTTED_EVENT_TYPE_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$"
MARKET_ORDER_BOOK_DELTA_EVENT_TYPE = "market.order_book_delta"
MARKET_ORDER_BOOK_SNAPSHOT_EVENT_TYPE = "market.order_book_snapshot"
MARKET_TRADE_OBSERVED_EVENT_TYPE = "market.trade_observed"
RISK_CHECK_REQUESTED_EVENT_TYPE = "risk.check_requested"
RISK_APPROVED_EVENT_TYPE = "risk.approved"
RISK_REJECTED_EVENT_TYPE = "risk.rejected"
RISK_LIMIT_BREACHED_EVENT_TYPE = "risk.limit_breached"
RISK_KILL_SWITCH_ACTIVATED_EVENT_TYPE = "risk.kill_switch_activated"
RISK_KILL_SWITCH_RELEASED_EVENT_TYPE = "risk.kill_switch_released"
ORDER_PARTIALLY_FILLED_EVENT_TYPE = "order.partially_filled"
ORDER_FILLED_EVENT_TYPE = "order.filled"
PORTFOLIO_POSITION_CHANGED_EVENT_TYPE = "portfolio.position_changed"
PORTFOLIO_CASH_BALANCE_CHANGED_EVENT_TYPE = "portfolio.cash_balance_changed"
PORTFOLIO_PNL_UPDATED_EVENT_TYPE = "portfolio.pnl_updated"
PORTFOLIO_RECONCILED_EVENT_TYPE = "portfolio.reconciled"
PORTFOLIO_MISMATCH_DETECTED_EVENT_TYPE = "portfolio.mismatch_detected"
STRATEGY_STARTED_EVENT_TYPE = "strategy.started"
STRATEGY_STOPPED_EVENT_TYPE = "strategy.stopped"
STRATEGY_HEALTH_CHANGED_EVENT_TYPE = "strategy.health_changed"
STRATEGY_SIGNAL_GENERATED_EVENT_TYPE = "strategy.signal_generated"


class EventEnvelope(CanonicalModel):
    event_id: EventId
    event_type: str = Field(
        min_length=1,
        max_length=128,
        pattern=_DOTTED_EVENT_TYPE_PATTERN,
    )
    schema_version: SchemaVersion

    occurred_at: UTCDateTime
    received_at: UTCDateTime
    published_at: UTCDateTime

    producer: str = Field(min_length=1, max_length=128)
    exchange: str | None = Field(default=None, min_length=1, max_length=64)
    market_id: MarketId | None = None
    account_id: AccountId | None = None
    strategy_id: StrategyId | None = None
    order_id: OrderId | None = None

    correlation_id: CorrelationId
    causation_id: CausationRef | None = None
    trace_id: str | None = Field(default=None, min_length=1, max_length=128)

    replay_session_id: ReplaySessionId | None = None
    simulation_session_id: SimulationSessionId | None = None

    quality_flags: tuple[DataQualityFlag, ...] = ()
    attributes: Mapping[str, object] = Field(default_factory=dict)

    @field_validator("attributes")
    @classmethod
    def validate_attributes(cls, value: Mapping[str, object]) -> Mapping[str, object]:
        return freeze_canonical_mapping(value, field_name="event attributes")

    @field_serializer("attributes")
    def serialize_attributes(self, value: Mapping[str, object]) -> dict[str, object]:
        return thaw_canonical_mapping(value)


class StrategyStartedEvent(CanonicalModel):
    envelope: EventEnvelope
    strategy: StrategyInstance

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, STRATEGY_STARTED_EVENT_TYPE)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.strategy.strategy_id,
            field_name="strategy.strategy_id",
        )
        return self


class StrategyStoppedEvent(CanonicalModel):
    envelope: EventEnvelope
    strategy_id: StrategyId
    reason: str = Field(min_length=1, max_length=1024)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return _validate_required_text(value, field_name="strategy stop reason")

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, STRATEGY_STOPPED_EVENT_TYPE)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.strategy_id,
            field_name="strategy_id",
        )
        return self


class StrategyHealthChangedEvent(CanonicalModel):
    envelope: EventEnvelope
    strategy_id: StrategyId
    previous_status: HealthStatus
    current_status: HealthStatus
    message: str | None = Field(default=None, min_length=1, max_length=1024)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str | None) -> str | None:
        return _validate_optional_text(value, field_name="strategy health message")

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, STRATEGY_HEALTH_CHANGED_EVENT_TYPE)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.strategy_id,
            field_name="strategy_id",
        )
        if self.previous_status is self.current_status:
            msg = "strategy health change requires distinct statuses"
            raise ValueError(msg)
        return self


class OrderBookSnapshotEvent(CanonicalModel):
    envelope: EventEnvelope
    snapshot: OrderBookSnapshot

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, MARKET_ORDER_BOOK_SNAPSHOT_EVENT_TYPE)
        _validate_market_lineage(
            self.envelope.market_id,
            self.snapshot.market_id,
            field_name="snapshot.market_id",
        )
        _validate_exchange_lineage(
            self.envelope.exchange,
            self.snapshot.exchange,
            field_name="snapshot.exchange",
        )
        return self


class OrderBookDeltaEvent(CanonicalModel):
    envelope: EventEnvelope
    delta: OrderBookDelta

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, MARKET_ORDER_BOOK_DELTA_EVENT_TYPE)
        _validate_market_lineage(
            self.envelope.market_id,
            self.delta.market_id,
            field_name="delta.market_id",
        )
        _validate_exchange_lineage(
            self.envelope.exchange,
            self.delta.exchange,
            field_name="delta.exchange",
        )
        return self


class TradeObservedEvent(CanonicalModel):
    envelope: EventEnvelope
    trade: Trade

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, MARKET_TRADE_OBSERVED_EVENT_TYPE)
        _validate_market_lineage(
            self.envelope.market_id,
            self.trade.market_id,
            field_name="trade.market_id",
        )
        _validate_exchange_lineage(
            self.envelope.exchange,
            self.trade.exchange,
            field_name="trade.exchange",
        )
        return self


class SignalGeneratedEvent(CanonicalModel):
    envelope: EventEnvelope
    signal: Signal

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, STRATEGY_SIGNAL_GENERATED_EVENT_TYPE)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.signal.strategy_id,
            field_name="signal.strategy_id",
        )
        _validate_optional_market_lineage(
            self.envelope.market_id,
            self.signal.market_id,
            field_name="signal.market_id",
        )
        return self


class RiskCheckRequestedEvent(CanonicalModel):
    envelope: EventEnvelope
    intent: OrderIntent
    input_snapshot: RiskInputSnapshot

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_CHECK_REQUESTED_EVENT_TYPE)
        _validate_correlation_lineage(self.envelope.correlation_id, self.intent.correlation_id)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.intent.strategy_id,
            field_name="intent.strategy_id",
        )
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.input_snapshot.strategy_id,
            field_name="input_snapshot.strategy_id",
        )
        _validate_market_lineage(
            self.envelope.market_id,
            self.intent.market_id,
            field_name="intent.market_id",
        )
        _validate_market_lineage(
            self.envelope.market_id,
            self.input_snapshot.market_id,
            field_name="input_snapshot.market_id",
        )
        _validate_exchange_lineage(
            self.envelope.exchange,
            self.input_snapshot.exchange,
            field_name="input_snapshot.exchange",
        )
        _validate_account_lineage(
            self.envelope.account_id,
            self.input_snapshot.account_id,
            field_name="input_snapshot.account_id",
        )
        return self


class RiskApprovedEvent(CanonicalModel):
    envelope: EventEnvelope
    decision: RiskDecision
    approved_order: ApprovedOrder

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_APPROVED_EVENT_TYPE)
        _validate_risk_decision_status(self.decision, RiskDecisionStatus.APPROVED)
        _validate_correlation_lineage(self.envelope.correlation_id, self.decision.correlation_id)
        _validate_approved_order_lineage(self.approved_order, self.decision)
        _validate_strategy_lineage(
            self.envelope.strategy_id,
            self.approved_order.strategy_id,
            field_name="approved_order.strategy_id",
        )
        _validate_market_lineage(
            self.envelope.market_id,
            self.approved_order.market_id,
            field_name="approved_order.market_id",
        )
        _validate_exchange_lineage(
            self.envelope.exchange,
            self.approved_order.exchange,
            field_name="approved_order.exchange",
        )
        _validate_account_lineage(
            self.envelope.account_id,
            self.approved_order.account_id,
            field_name="approved_order.account_id",
        )
        _validate_order_lineage(
            self.envelope.order_id,
            self.approved_order.order_id,
            field_name="approved_order.order_id",
        )
        return self


class RiskRejectedEvent(CanonicalModel):
    envelope: EventEnvelope
    decision: RiskDecision

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_REJECTED_EVENT_TYPE)
        _validate_risk_decision_status(self.decision, RiskDecisionStatus.REJECTED)
        _validate_correlation_lineage(self.envelope.correlation_id, self.decision.correlation_id)
        return self


class RiskLimitBreachedEvent(CanonicalModel):
    envelope: EventEnvelope
    breach: RiskBreach

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_LIMIT_BREACHED_EVENT_TYPE)
        _validate_correlation_lineage(self.envelope.correlation_id, self.breach.correlation_id)
        return self


class KillSwitchActivatedEvent(CanonicalModel):
    envelope: EventEnvelope
    state: KillSwitchState

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_KILL_SWITCH_ACTIVATED_EVENT_TYPE)
        if not self.state.active:
            msg = "kill-switch activated event requires an active kill-switch state"
            raise ValueError(msg)
        return self


class KillSwitchReleasedEvent(CanonicalModel):
    envelope: EventEnvelope
    state: KillSwitchState

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, RISK_KILL_SWITCH_RELEASED_EVENT_TYPE)
        if self.state.active:
            msg = "kill-switch released event requires an inactive kill-switch state"
            raise ValueError(msg)
        return self


class _OrderFillEvent(CanonicalModel):
    event_type: ClassVar[str]
    order_status: ClassVar[OrderStatus]

    envelope: EventEnvelope
    fill: Fill
    order: Order
    transition: OrderStateTransition

    @model_validator(mode="after")
    def validate_fill_lineage(self) -> Self:
        envelope, fill, order, transition = self.envelope, self.fill, self.order, self.transition
        _validate_event_type(envelope, self.event_type)
        if envelope.schema_version != 1:
            raise ValueError("order fill event requires schema version 1")
        _validate_exchange_lineage(envelope.exchange, order.exchange, field_name="order.exchange")
        _validate_account_lineage(
            envelope.account_id, order.account_id, field_name="order.account_id"
        )
        _validate_market_lineage(envelope.market_id, order.market_id, field_name="order.market_id")
        _validate_order_lineage(envelope.order_id, order.order_id, field_name="order.order_id")
        if envelope.strategy_id != order.strategy_id:
            raise ValueError("event envelope strategy_id must match order.strategy_id")
        if (
            fill.order_id != order.order_id
            or fill.client_order_id != order.client_order_id
            or fill.exchange != order.exchange
            or fill.account_id != order.account_id
            or fill.market_id != order.market_id
            or fill.contract_id != order.contract_id
            or fill.outcome_id != order.outcome_id
            or fill.side is not order.side
            or (
                fill.exchange_order_id is not None
                and fill.exchange_order_id != order.exchange_order_id
            )
        ):
            raise ValueError("fill identity must match the order")
        if order.limit_price is not None and (
            (order.side is Side.BUY and fill.price > order.limit_price)
            or (order.side is Side.SELL and fill.price < order.limit_price)
        ):
            raise ValueError("fill price must respect the order limit")
        if (
            order.status is not self.order_status
            or transition.current_status is not order.status
            or transition.previous_status
            not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCELLING)
            or transition.order_id != order.order_id
            or transition.source_event_id != envelope.event_id
            or transition.aggregate_version_after != order.aggregate_version
            or transition.aggregate_version_after != transition.aggregate_version_before + 1
        ):
            raise ValueError("order fill transition must advance the matching aggregate")
        if (
            transition.occurred_at != envelope.occurred_at
            or fill.exchange_occurred_at != envelope.occurred_at
            or order.last_updated_at != envelope.occurred_at
            or envelope.occurred_at < order.created_at
        ):
            raise ValueError("order fill timestamps do not match")
        if (
            not 0 < fill.quantity <= order.filled_quantity <= order.quantity
            or (
                transition.previous_status is OrderStatus.ACCEPTED
                and fill.quantity != order.filled_quantity
            )
            or (
                transition.previous_status is OrderStatus.PARTIALLY_FILLED
                and fill.quantity >= order.filled_quantity
            )
            or (
                order.status is OrderStatus.FILLED
                and (order.filled_quantity != order.quantity or order.remaining_quantity != 0)
            )
            or (
                order.status is OrderStatus.PARTIALLY_FILLED
                and (
                    not 0 < order.filled_quantity < order.quantity or order.remaining_quantity <= 0
                )
            )
        ):
            raise ValueError("order fill quantities do not match the order status")
        return self


class OrderPartiallyFilledEvent(_OrderFillEvent):
    """A canonical fill that leaves outstanding order quantity."""

    event_type = ORDER_PARTIALLY_FILLED_EVENT_TYPE
    order_status = OrderStatus.PARTIALLY_FILLED


class OrderFilledEvent(_OrderFillEvent):
    """A canonical fill that completes an order."""

    event_type = ORDER_FILLED_EVENT_TYPE
    order_status = OrderStatus.FILLED


class PositionChangedEvent(CanonicalModel):
    envelope: EventEnvelope
    previous_position: Position | None = None
    current_position: Position
    source_fill_id: FillId | None = None

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_POSITION_CHANGED_EVENT_TYPE)
        if self.envelope.schema_version != 1:
            raise ValueError("v1 position event requires schema version 1")
        _validate_position_lineage(self.envelope, self.current_position)
        if self.previous_position is not None:
            _validate_position_identity(self.previous_position, self.current_position)
        return self


class PositionChangedEventV2(CanonicalModel):
    envelope: EventEnvelope
    previous_position: PositionV2 | None = None
    current_position: PositionV2
    source_fill_id: FillId | None = None

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_POSITION_CHANGED_EVENT_TYPE)
        if self.envelope.schema_version != 2:
            raise ValueError("v2 position event requires schema version 2")
        _validate_position_lineage(self.envelope, self.current_position)
        if self.previous_position is not None:
            _validate_position_identity(self.previous_position, self.current_position)
        return self


class CashBalanceChangedEvent(CanonicalModel):
    envelope: EventEnvelope
    previous_balance: CashBalance | None = None
    current_balance: CashBalance
    reason: str = Field(min_length=1, max_length=1024)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return _validate_required_text(value, field_name="cash balance change reason")

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_CASH_BALANCE_CHANGED_EVENT_TYPE)
        _validate_cash_balance_lineage(self.envelope, self.current_balance)
        if self.previous_balance is not None:
            _validate_cash_balance_identity(self.previous_balance, self.current_balance)
        return self


class PnlUpdatedEvent(CanonicalModel):
    envelope: EventEnvelope
    attribution: PnlAttribution

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_PNL_UPDATED_EVENT_TYPE)
        _validate_pnl_lineage(self.envelope, self.attribution)
        return self


class PortfolioReconciledEvent(CanonicalModel):
    envelope: EventEnvelope
    result: ReconciliationResult

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_RECONCILED_EVENT_TYPE)
        _validate_reconciliation_lineage(self.envelope, self.result)
        if self.result.status is not ReconciliationStatus.HEALTHY:
            msg = "portfolio reconciled event requires healthy reconciliation status"
            raise ValueError(msg)
        if not self.result.trading_gate_released:
            msg = "portfolio reconciled event requires released trading gate"
            raise ValueError(msg)
        return self


class PortfolioMismatchDetectedEvent(CanonicalModel):
    envelope: EventEnvelope
    result: ReconciliationResult

    @model_validator(mode="after")
    def validate_envelope(self) -> Self:
        _validate_event_type(self.envelope, PORTFOLIO_MISMATCH_DETECTED_EVENT_TYPE)
        _validate_reconciliation_lineage(self.envelope, self.result)
        if self.result.status is ReconciliationStatus.HEALTHY:
            msg = "portfolio mismatch event requires non-healthy reconciliation status"
            raise ValueError(msg)
        if not self.result.mismatches:
            msg = "portfolio mismatch event requires at least one mismatch"
            raise ValueError(msg)
        return self


def _validate_event_type(envelope: EventEnvelope, expected_event_type: str) -> None:
    if envelope.event_type != expected_event_type:
        msg = f"event envelope event_type must be {expected_event_type!r}"
        raise ValueError(msg)


def _validate_market_lineage(
    envelope_market_id: MarketId | None,
    payload_market_id: MarketId,
    *,
    field_name: str,
) -> None:
    if envelope_market_id is None:
        msg = "event envelope market_id is required for market events"
        raise ValueError(msg)
    _validate_optional_market_lineage(
        envelope_market_id,
        payload_market_id,
        field_name=field_name,
    )


def _validate_optional_market_lineage(
    envelope_market_id: MarketId | None,
    payload_market_id: MarketId,
    *,
    field_name: str,
) -> None:
    if envelope_market_id is not None and envelope_market_id != payload_market_id:
        msg = f"event envelope market_id must match {field_name} when provided"
        raise ValueError(msg)


def _validate_exchange_lineage(
    envelope_exchange: str | None,
    payload_exchange: str,
    *,
    field_name: str,
) -> None:
    if envelope_exchange is None:
        msg = "event envelope exchange is required for exchange-scoped events"
        raise ValueError(msg)
    if envelope_exchange != payload_exchange:
        msg = f"event envelope exchange must match {field_name}"
        raise ValueError(msg)


def _validate_account_lineage(
    envelope_account_id: AccountId | None,
    payload_account_id: AccountId,
    *,
    field_name: str,
) -> None:
    if envelope_account_id is None:
        msg = "event envelope account_id is required for account-scoped events"
        raise ValueError(msg)
    if envelope_account_id != payload_account_id:
        msg = f"event envelope account_id must match {field_name}"
        raise ValueError(msg)


def _validate_order_lineage(
    envelope_order_id: OrderId | None,
    payload_order_id: OrderId,
    *,
    field_name: str,
) -> None:
    if envelope_order_id is None:
        msg = "event envelope order_id is required for order-scoped events"
        raise ValueError(msg)
    if envelope_order_id != payload_order_id:
        msg = f"event envelope order_id must match {field_name}"
        raise ValueError(msg)


def _validate_strategy_lineage(
    envelope_strategy_id: StrategyId | None,
    payload_strategy_id: StrategyId,
    *,
    field_name: str,
) -> None:
    if envelope_strategy_id is None:
        msg = "event envelope strategy_id is required for strategy events"
        raise ValueError(msg)
    if envelope_strategy_id != payload_strategy_id:
        msg = f"event envelope strategy_id must match {field_name}"
        raise ValueError(msg)


def _validate_correlation_lineage(
    envelope_correlation_id: CorrelationId,
    payload_correlation_id: CorrelationId,
) -> None:
    if envelope_correlation_id != payload_correlation_id:
        msg = "event envelope correlation_id must match payload correlation_id"
        raise ValueError(msg)


def _validate_reconciliation_lineage(
    envelope: EventEnvelope,
    result: ReconciliationResult,
) -> None:
    _validate_exchange_lineage(
        envelope.exchange,
        result.exchange,
        field_name="result.exchange",
    )
    _validate_account_lineage(
        envelope.account_id,
        result.account_id,
        field_name="result.account_id",
    )


def _validate_position_lineage(
    envelope: EventEnvelope,
    position: Position | PositionV2,
) -> None:
    _validate_exchange_lineage(
        envelope.exchange,
        position.exchange,
        field_name="current_position.exchange",
    )
    _validate_account_lineage(
        envelope.account_id,
        position.account_id,
        field_name="current_position.account_id",
    )
    _validate_market_lineage(
        envelope.market_id,
        position.market_id,
        field_name="current_position.market_id",
    )


def _validate_position_identity(
    previous: Position | PositionV2, current: Position | PositionV2
) -> None:
    identity_fields = (
        "position_id",
        "exchange",
        "account_id",
        "market_id",
        "contract_id",
        "outcome_id",
    )
    for field_name in identity_fields:
        if getattr(previous, field_name) != getattr(current, field_name):
            msg = f"previous_position {field_name} must match current_position"
            raise ValueError(msg)


def _validate_cash_balance_lineage(
    envelope: EventEnvelope,
    balance: CashBalance,
) -> None:
    _validate_exchange_lineage(
        envelope.exchange,
        balance.exchange,
        field_name="current_balance.exchange",
    )
    _validate_account_lineage(
        envelope.account_id,
        balance.account_id,
        field_name="current_balance.account_id",
    )


def _validate_cash_balance_identity(previous: CashBalance, current: CashBalance) -> None:
    identity_fields = (
        "balance_id",
        "exchange",
        "account_id",
        "currency",
    )
    for field_name in identity_fields:
        if getattr(previous, field_name) != getattr(current, field_name):
            msg = f"previous_balance {field_name} must match current_balance"
            raise ValueError(msg)


def _validate_pnl_lineage(
    envelope: EventEnvelope,
    attribution: PnlAttribution,
) -> None:
    if attribution.exchange is not None:
        _validate_exchange_lineage(
            envelope.exchange,
            attribution.exchange,
            field_name="attribution.exchange",
        )
    elif envelope.exchange is not None:
        msg = "event envelope exchange requires attribution.exchange"
        raise ValueError(msg)

    if attribution.strategy_id is not None:
        _validate_strategy_lineage(
            envelope.strategy_id,
            attribution.strategy_id,
            field_name="attribution.strategy_id",
        )
    elif envelope.strategy_id is not None:
        msg = "event envelope strategy_id requires attribution.strategy_id"
        raise ValueError(msg)

    if attribution.market_id is not None:
        _validate_market_lineage(
            envelope.market_id,
            attribution.market_id,
            field_name="attribution.market_id",
        )
    elif envelope.market_id is not None:
        msg = "event envelope market_id requires attribution.market_id"
        raise ValueError(msg)


def _validate_risk_decision_status(
    decision: RiskDecision,
    expected_status: RiskDecisionStatus,
) -> None:
    if decision.status is not expected_status:
        msg = f"risk event decision status must be {expected_status.value!r}"
        raise ValueError(msg)


def _validate_approved_order_lineage(
    approved_order: ApprovedOrder,
    decision: RiskDecision,
) -> None:
    if approved_order.risk_decision_id != decision.risk_decision_id:
        msg = "approved_order risk_decision_id must match decision"
        raise ValueError(msg)
    if approved_order.intent_id != decision.intent_id:
        msg = "approved_order intent_id must match decision"
        raise ValueError(msg)
    if approved_order.correlation_id != decision.correlation_id:
        msg = "approved_order correlation_id must match decision"
        raise ValueError(msg)


def _validate_required_text(value: str, *, field_name: str) -> str:
    if value == "" or value.strip() != value:
        msg = f"{field_name} must be nonempty without surrounding whitespace"
        raise ValueError(msg)
    return value


def _validate_optional_text(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    return _validate_required_text(value, field_name=field_name)
