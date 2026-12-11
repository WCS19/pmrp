"""Plan immediate paper fills without a gateway or account side effects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, Inexact, localcontext
from typing import Final

from pmrp.clock import Clock
from pmrp.portfolio.carrying_cost import ledger_arithmetic_context, require_ledger_amount
from pmrp.schemas.enums import OrderType, TimeInForce
from pmrp.schemas.identifiers import AccountId, FillId, OrderId
from pmrp.schemas.market_data import OrderBookSnapshot
from pmrp.schemas.numeric import Money, validate_currency
from pmrp.schemas.orders import ApprovedOrder, Fill
from pmrp.schemas.serialization import canonical_sha256
from pmrp.schemas.time import parse_utc_datetime
from pmrp.simulation.errors import SimulationInputError
from pmrp.simulation.fee_models import FeeModel
from pmrp.simulation.fill_models import TouchFillModel
from pmrp.simulation.order_book import is_crossed

_MAX_DEPTH: Final = 1024
_ZERO: Final = Decimal(0)


@dataclass(frozen=True, slots=True)
class PaperFillPlan:
    """Deterministic IOC/FOK outcome. Any unfilled quantity is cancelled."""

    order_id: OrderId
    approval_hash: str
    evaluated_at: datetime
    snapshot_hash: str
    fills: tuple[Fill, ...]
    cancelled_quantity: Decimal


@dataclass(frozen=True, slots=True)
class PaperFillPlanner:
    """Simulate immediate execution for one explicitly selected paper account."""

    clock: Clock
    exchange: str
    account_id: AccountId
    currency: str
    max_book_age: timedelta
    fee_model: FeeModel

    def __post_init__(self) -> None:
        if self.max_book_age <= timedelta(0):
            raise ValueError("paper max_book_age must be positive")
        validate_currency(self.currency)

    def plan(
        self, order: ApprovedOrder, book: OrderBookSnapshot, *, claimed_plan: PaperFillPlan | None
    ) -> PaperFillPlan:
        """Reuse a claimed plan or build a candidate for the caller's atomic order claim.

        Before posting fills, the caller must claim the order and its plan once.
        Unclaimed candidates must never go straight to fill accounting.
        """

        self._validate_account(order)
        approval_hash = canonical_sha256(order)
        if claimed_plan is not None:
            if (
                claimed_plan.order_id != order.order_id
                or claimed_plan.approval_hash != approval_hash
            ):
                raise _invalid(
                    "paper_plan_conflict", "the claimed plan belongs to a different approval"
                )
            return claimed_plan
        now = parse_utc_datetime(self.clock.now())
        self._validate_inputs(order, book, now)
        assert order.limit_price is not None
        require_ledger_amount(order.quantity, "paper order quantity")
        require_ledger_amount(order.limit_price, "paper order limit")
        for level in (*book.bids, *book.asks):
            require_ledger_amount(level.price, "paper book price")
            require_ledger_amount(level.quantity, "paper book quantity")

        # The simulator also computes a reporting average, which can repeat.
        # Only the exact price/quantity components are posted to the paper ledger.
        with localcontext(ledger_arithmetic_context()) as context:
            context.traps[Inexact] = False
            if is_crossed(book):
                raise _invalid("paper_book_crossed", "paper book is locked or crossed")
            estimate = TouchFillModel().evaluate(
                snapshot=book,
                side=order.side,
                limit_price=order.limit_price,
                quantity=order.quantity,
            )

        snapshot_hash = canonical_sha256(book)
        if order.time_in_force is TimeInForce.FOK and not estimate.is_full:
            return PaperFillPlan(
                order.order_id, approval_hash, now, snapshot_hash, (), order.quantity
            )
        fills = []
        with localcontext(ledger_arithmetic_context()):
            for index, component in enumerate(estimate.components):
                price = component.price
                quantity = component.quantity
                require_ledger_amount(price * quantity, "paper fill notional")
                fee = self.fee_model.estimate(
                    exchange=self.exchange,
                    price=price,
                    quantity=quantity,
                    liquidity_role=component.liquidity_role,
                )
                if (
                    fee.exchange != self.exchange
                    or fee.currency != self.currency
                    or fee.liquidity_role is not component.liquidity_role
                    or fee.notional != price * quantity
                    or fee.fee_amount < _ZERO
                    or fee.rebate_amount < _ZERO
                ):
                    raise _invalid("paper_fee_mismatch", "paper fee result does not match the fill")
                require_ledger_amount(fee.fee_amount, "paper fill fee")
                require_ledger_amount(fee.rebate_amount, "paper fill rebate")
                draft = Fill(
                    fill_id=FillId("fill_paper_unassigned"),
                    exchange_fill_id="paper-unassigned",
                    order_id=order.order_id,
                    client_order_id=order.client_order_id,
                    exchange=order.exchange,
                    account_id=order.account_id,
                    market_id=order.market_id,
                    contract_id=order.contract_id,
                    outcome_id=order.outcome_id,
                    side=order.side,
                    price=price,
                    quantity=quantity,
                    liquidity_role=component.liquidity_role,
                    fee=Money(amount=fee.fee_amount, currency=fee.currency),
                    rebate=Money(amount=fee.rebate_amount, currency=fee.currency),
                    exchange_occurred_at=now,
                    received_at=now,
                )
                fill_id = _paper_fill_id(
                    draft, index=index, approval_hash=approval_hash, snapshot_hash=snapshot_hash
                )
                fills.append(
                    draft.model_copy(update={"fill_id": fill_id, "exchange_fill_id": str(fill_id)})
                )
        return PaperFillPlan(
            order.order_id,
            approval_hash,
            now,
            snapshot_hash,
            tuple(fills),
            estimate.remaining_quantity,
        )

    def _validate_account(self, order: ApprovedOrder) -> None:
        if not isinstance(order, ApprovedOrder):
            raise _invalid("paper_approval_required", "paper execution requires an approved order")
        if order.exchange != self.exchange or order.account_id != self.account_id:
            raise _invalid("paper_account_mismatch", "approval does not match the paper account")

    def _validate_inputs(
        self, order: ApprovedOrder, book: OrderBookSnapshot, now: datetime
    ) -> None:
        if now < order.approved_at or (
            order.approval_expires_at is not None and now >= order.approval_expires_at
        ):
            raise _invalid("paper_approval_inactive", "paper approval is not active")
        if (
            order.order_type is not OrderType.LIMIT
            or order.time_in_force not in (TimeInForce.IOC, TimeInForce.FOK)
            or order.post_only
            or order.reduce_only
        ):
            raise _invalid(
                "paper_order_unsupported",
                "paper immediate execution requires a plain IOC/FOK limit",
            )
        if (
            not book.is_valid
            or book.exchange != order.exchange
            or book.market_id != order.market_id
            or book.contract_id != order.contract_id
        ):
            raise _invalid(
                "paper_book_mismatch", "paper book is invalid or does not match the order"
            )
        if len(book.bids) + len(book.asks) > _MAX_DEPTH:
            raise _invalid("paper_book_depth_limit", "paper book exceeds the supported depth")
        for timestamp in (book.received_at, book.exchange_occurred_at):
            if timestamp is not None and (timestamp > now or now - timestamp > self.max_book_age):
                raise _invalid("paper_book_stale", "paper book is stale or future-dated")


def validate_paper_fill_plan(plan: PaperFillPlan) -> None:
    """Verify that each fill commits to the plan's immutable market evidence."""

    for index, fill in enumerate(plan.fills):
        expected = _paper_fill_id(
            fill, index=index, approval_hash=plan.approval_hash, snapshot_hash=plan.snapshot_hash
        )
        if (
            fill.fill_id != expected
            or fill.exchange_fill_id != str(expected)
            or fill.exchange_occurred_at != plan.evaluated_at
            or fill.received_at != plan.evaluated_at
        ):
            raise _invalid(
                "paper_fill_plan_mismatch", "paper fill does not match the plan evidence"
            )


def _paper_fill_id(
    fill: Fill,
    *,
    index: int,
    approval_hash: str,
    snapshot_hash: str,
) -> FillId:
    digest = canonical_sha256(
        {
            "schema": "pmrp.paper.fill.v1",
            "approval_hash": approval_hash,
            "snapshot_hash": snapshot_hash,
            "component": index,
            "fill": fill.model_dump(exclude={"fill_id", "exchange_fill_id"}),
        }
    ).removeprefix("sha256:")
    return FillId(f"fill_paper_{digest[:32]}")


def _invalid(code: str, message: str) -> SimulationInputError:
    return SimulationInputError(message, reason_code=code)
