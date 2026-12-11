"""Canonical order intent and approval schemas."""

from __future__ import annotations

from decimal import Decimal
from typing import Self

from pydantic import Field, field_validator, model_validator

from pmrp.schemas.base import CanonicalModel
from pmrp.schemas.enums import LiquidityRole, OrderStatus, OrderType, Side, TimeInForce
from pmrp.schemas.identifiers import (
    AccountId,
    ContractId,
    CorrelationId,
    EventId,
    FillId,
    IntentId,
    MarketId,
    OrderId,
    OutcomeId,
    RiskDecisionId,
    SignalId,
    StrategyId,
)
from pmrp.schemas.numeric import Money, parse_decimal
from pmrp.schemas.time import UTCDateTime

_OPAQUE_ORDER_REF_MAX_LENGTH = 256


class OrderIntent(CanonicalModel):
    intent_id: IntentId
    strategy_id: StrategyId

    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId

    side: Side
    quantity: Decimal = Field(gt=Decimal("0"))
    limit_price: Decimal | None = Field(default=None, ge=Decimal("0"))

    order_type: OrderType = OrderType.LIMIT
    time_in_force: TimeInForce = TimeInForce.GTC

    post_only: bool = False
    reduce_only: bool = False

    urgency: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))

    created_at: UTCDateTime
    expires_at: UTCDateTime | None = None

    signal_ids: tuple[SignalId, ...] = ()
    correlation_id: CorrelationId
    idempotency_key: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)

    @field_validator("quantity", "limit_price", "urgency", mode="before")
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value, field_name="order intent decimal field")

    @model_validator(mode="after")
    def validate_order_constraints(self) -> Self:
        _validate_order_pricing(self.order_type, self.limit_price, self.post_only)
        _validate_expiry(self.created_at, self.expires_at, field_name="expires_at")
        return self


class ApprovedOrder(CanonicalModel):
    order_id: OrderId
    intent_id: IntentId
    strategy_id: StrategyId

    risk_decision_id: RiskDecisionId

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId

    side: Side
    quantity: Decimal = Field(gt=Decimal("0"))
    limit_price: Decimal | None = Field(default=None, ge=Decimal("0"))

    order_type: OrderType
    time_in_force: TimeInForce

    post_only: bool
    reduce_only: bool

    approved_at: UTCDateTime
    approval_expires_at: UTCDateTime | None = None

    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    idempotency_key: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    correlation_id: CorrelationId

    @field_validator("quantity", "limit_price", mode="before")
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value, field_name="approved order decimal field")

    @model_validator(mode="after")
    def validate_order_constraints(self) -> Self:
        _validate_order_pricing(self.order_type, self.limit_price, self.post_only)
        _validate_expiry(
            self.approved_at,
            self.approval_expires_at,
            field_name="approval_expires_at",
        )
        return self


class Order(CanonicalModel):
    order_id: OrderId
    intent_id: IntentId | None = None
    strategy_id: StrategyId | None = None
    risk_decision_id: RiskDecisionId | None = None

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId

    side: Side
    quantity: Decimal = Field(gt=Decimal("0"))
    filled_quantity: Decimal = Field(ge=Decimal("0"))
    remaining_quantity: Decimal = Field(ge=Decimal("0"))

    limit_price: Decimal | None = Field(default=None, ge=Decimal("0"))
    average_fill_price: Decimal | None = Field(default=None, ge=Decimal("0"))

    order_type: OrderType
    time_in_force: TimeInForce

    post_only: bool
    reduce_only: bool

    status: OrderStatus

    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    exchange_order_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_OPAQUE_ORDER_REF_MAX_LENGTH,
    )

    created_at: UTCDateTime
    submitted_at: UTCDateTime | None = None
    accepted_at: UTCDateTime | None = None
    last_updated_at: UTCDateTime

    expires_at: UTCDateTime | None = None

    aggregate_version: int = Field(ge=0)

    @field_validator(
        "quantity",
        "filled_quantity",
        "remaining_quantity",
        "limit_price",
        "average_fill_price",
        mode="before",
    )
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value, field_name="order decimal field")

    @model_validator(mode="after")
    def validate_order_constraints(self) -> Self:
        _validate_order_pricing(self.order_type, self.limit_price, self.post_only)
        if self.filled_quantity + self.remaining_quantity != self.quantity:
            msg = "filled_quantity plus remaining_quantity must equal quantity"
            raise ValueError(msg)
        if self.filled_quantity > Decimal("0") and self.average_fill_price is None:
            msg = "average_fill_price is required when filled_quantity is positive"
            raise ValueError(msg)
        _validate_expiry(self.created_at, self.expires_at, field_name="expires_at")
        return self


class ExchangeOrderRequest(CanonicalModel):
    order_id: OrderId
    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    exchange_market_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    exchange_contract_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_OPAQUE_ORDER_REF_MAX_LENGTH,
    )

    side: Side
    quantity: Decimal = Field(gt=Decimal("0"))
    limit_price: Decimal | None = Field(default=None, ge=Decimal("0"))

    order_type: OrderType
    time_in_force: TimeInForce

    post_only: bool
    reduce_only: bool

    idempotency_key: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    submitted_at: UTCDateTime

    @field_validator("quantity", "limit_price", mode="before")
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value, field_name="exchange order request decimal field")

    @model_validator(mode="after")
    def validate_order_constraints(self) -> Self:
        _validate_order_pricing(self.order_type, self.limit_price, self.post_only)
        return self


class ExchangeOrderAcknowledgement(CanonicalModel):
    order_id: OrderId
    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    exchange_order_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_OPAQUE_ORDER_REF_MAX_LENGTH,
    )

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    accepted: bool
    exchange_status: str | None = Field(default=None, min_length=1, max_length=128)
    rejection_code: str | None = Field(default=None, min_length=1, max_length=128)
    rejection_message: str | None = Field(default=None, min_length=1, max_length=1024)

    acknowledged_at: UTCDateTime
    exchange_occurred_at: UTCDateTime | None = None


class CancelOrderRequest(CanonicalModel):
    cancel_request_id: str = Field(min_length=1, max_length=128)
    order_id: OrderId

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    exchange_order_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_OPAQUE_ORDER_REF_MAX_LENGTH,
    )

    requested_at: UTCDateTime
    idempotency_key: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    correlation_id: CorrelationId


class CancelOrderAcknowledgement(CanonicalModel):
    cancel_request_id: str = Field(min_length=1, max_length=128)
    order_id: OrderId

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    accepted: bool
    exchange_status: str | None = Field(default=None, min_length=1, max_length=128)
    rejection_code: str | None = Field(default=None, min_length=1, max_length=128)
    rejection_message: str | None = Field(default=None, min_length=1, max_length=1024)

    acknowledged_at: UTCDateTime


class ReplaceOrderRequest(CanonicalModel):
    replace_request_id: str = Field(min_length=1, max_length=128)
    order_id: OrderId

    new_quantity: Decimal | None = Field(default=None, gt=Decimal("0"))
    new_limit_price: Decimal | None = Field(default=None, ge=Decimal("0"))
    new_expires_at: UTCDateTime | None = None

    requested_at: UTCDateTime
    idempotency_key: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)
    correlation_id: CorrelationId

    @field_validator("new_quantity", "new_limit_price", mode="before")
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        return parse_decimal(value, field_name="replace order request decimal field")

    @model_validator(mode="after")
    def validate_replacement(self) -> Self:
        if (
            self.new_quantity is None
            and self.new_limit_price is None
            and self.new_expires_at is None
        ):
            msg = "replace order request must include at least one replacement field"
            raise ValueError(msg)
        _validate_expiry(self.requested_at, self.new_expires_at, field_name="new_expires_at")
        return self


class Fill(CanonicalModel):
    fill_id: FillId
    exchange_fill_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)

    order_id: OrderId
    exchange_order_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=_OPAQUE_ORDER_REF_MAX_LENGTH,
    )
    client_order_id: str = Field(min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH)

    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId

    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId

    side: Side
    price: Decimal = Field(ge=Decimal("0"))
    quantity: Decimal = Field(gt=Decimal("0"))

    liquidity_role: LiquidityRole
    fee: Money | None = None
    rebate: Money | None = None

    exchange_occurred_at: UTCDateTime
    received_at: UTCDateTime

    trade_id: str | None = Field(
        default=None, min_length=1, max_length=_OPAQUE_ORDER_REF_MAX_LENGTH
    )

    @field_validator("price", "quantity", mode="before")
    @classmethod
    def parse_decimal_fields(cls, value: object) -> Decimal:
        return parse_decimal(value, field_name="fill decimal field")


class OrderStateTransition(CanonicalModel):
    transition_id: str = Field(min_length=1, max_length=128)
    order_id: OrderId

    previous_status: OrderStatus | None
    current_status: OrderStatus

    occurred_at: UTCDateTime
    source_event_id: EventId

    reason_code: str | None = Field(default=None, min_length=1, max_length=128)
    reason_text: str | None = Field(default=None, min_length=1, max_length=1024)

    aggregate_version_before: int = Field(ge=0)
    aggregate_version_after: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_aggregate_version_advances(self) -> Self:
        if self.aggregate_version_after <= self.aggregate_version_before:
            msg = "aggregate_version_after must be greater than aggregate_version_before"
            raise ValueError(msg)
        return self


_ORDER_TRANSITIONS = {
    OrderStatus.CREATED: (OrderStatus.RISK_PENDING,),
    OrderStatus.RISK_PENDING: (OrderStatus.APPROVED, OrderStatus.REJECTED),
    OrderStatus.APPROVED: (OrderStatus.SUBMITTING,),
    OrderStatus.SUBMITTING: (OrderStatus.SUBMITTED, OrderStatus.FAILED),
    OrderStatus.SUBMITTED: (OrderStatus.ACCEPTED, OrderStatus.REJECTED, OrderStatus.LOST),
    OrderStatus.ACCEPTED: (
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCEL_REQUESTED,
        OrderStatus.EXPIRED,
    ),
    OrderStatus.PARTIALLY_FILLED: (
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCEL_REQUESTED,
        OrderStatus.EXPIRED,
    ),
    OrderStatus.CANCEL_REQUESTED: (OrderStatus.CANCELLING,),
    OrderStatus.CANCELLING: (
        OrderStatus.CANCELLED,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
    ),
}


def validate_initial_order_history(
    order: Order, transitions: tuple[OrderStateTransition, ...]
) -> None:
    """Check the architecture's permitted statuses and a complete version chain."""

    previous: OrderStatus | None = None
    occurred_at = order.created_at
    for version, transition in enumerate(transitions):
        if (
            transition.order_id != order.order_id
            or transition.previous_status != previous
            or transition.occurred_at < occurred_at
            or transition.aggregate_version_before != version
            or transition.aggregate_version_after != version + 1
        ):
            raise ValueError("order history is not contiguous")
        allowed = (
            (OrderStatus.CREATED,) if previous is None else _ORDER_TRANSITIONS.get(previous, ())
        )
        if transition.current_status not in allowed:
            raise ValueError("order history contains an invalid status transition")
        previous = transition.current_status
        occurred_at = transition.occurred_at
    if (
        not transitions
        or len(transitions) != order.aggregate_version
        or previous is not order.status
        or occurred_at != order.last_updated_at
    ):
        raise ValueError("order history does not match the claimed order")


class OpenOrderSnapshot(CanonicalModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    exchange: str = Field(min_length=1, max_length=64)
    account_id: AccountId
    captured_at: UTCDateTime

    orders: tuple[Order, ...]
    source_count: int = Field(ge=0)
    normalized_count: int = Field(ge=0)
    rejected_count: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        if self.normalized_count != len(self.orders):
            msg = "normalized_count must equal the number of normalized orders"
            raise ValueError(msg)
        if self.normalized_count + self.rejected_count > self.source_count:
            msg = "normalized_count plus rejected_count must not exceed source_count"
            raise ValueError(msg)
        return self


def _validate_order_pricing(
    order_type: OrderType,
    limit_price: Decimal | None,
    post_only: bool,
) -> None:
    if order_type is OrderType.LIMIT and limit_price is None:
        msg = "limit orders require limit_price"
        raise ValueError(msg)
    if order_type is OrderType.MARKET and post_only:
        msg = "post_only is invalid for market orders"
        raise ValueError(msg)


def _validate_expiry(
    starts_at: UTCDateTime,
    expires_at: UTCDateTime | None,
    *,
    field_name: str,
) -> None:
    if expires_at is not None and expires_at <= starts_at:
        msg = f"{field_name} must be after the creation timestamp"
        raise ValueError(msg)
