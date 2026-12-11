"""Paper fill planning stays deterministic and fail-closed."""

import ast
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from typing import cast

import pytest

import pmrp.paper
from pmrp.clock import FrozenClock
from pmrp.paper import PaperFillPlanner
from pmrp.portfolio import PortfolioProjectionError
from pmrp.schemas.enums import LiquidityRole, OrderType, Side, TimeInForce
from pmrp.schemas.identifiers import AccountId
from pmrp.schemas.market_data import OrderBookLevel, OrderBookSnapshot
from pmrp.schemas.orders import ApprovedOrder
from pmrp.simulation.errors import SimulationInputError
from pmrp.simulation.fee_models import FeeRule, FeeTableModel

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
ACCOUNT = AccountId("acct_paper_test")


def test_ioc_uses_each_visible_price_level_and_cancels_the_remainder() -> None:
    order = _order()
    planner = _planner()
    snapshot = _book()
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        result = planner.plan(order, snapshot, claimed_plan=None)
    assert result == planner.plan(order, snapshot, claimed_plan=None)
    assert result.cancelled_quantity == Decimal("1")
    assert [(fill.price, fill.quantity) for fill in result.fills] == [
        (Decimal("0.40"), Decimal("1")),
        (Decimal("0.50"), Decimal("2")),
    ]
    assert len({fill.fill_id for fill in result.fills}) == 2
    for fill in result.fills:
        assert fill.fill_id.startswith("fill_paper_")
        assert fill.order_id == order.order_id
        assert fill.account_id == ACCOUNT
        assert fill.liquidity_role is LiquidityRole.TAKER
        assert fill.fee is not None
        assert fill.fee.amount == Decimal("0.01")
        assert fill.received_at == NOW


def test_fok_does_not_post_partial_depth() -> None:
    planner = _planner()
    order = _order(time_in_force=TimeInForce.FOK)
    rejected = planner.plan(order, _book(), claimed_plan=None)
    assert rejected.fills == ()
    assert rejected.cancelled_quantity == order.quantity
    full_order = _order(time_in_force=TimeInForce.FOK, quantity=Decimal("3"))
    filled = planner.plan(full_order, _book(), claimed_plan=None)
    assert len(filled.fills) == 2
    assert filled.cancelled_quantity == 0


def test_sell_uses_bids_and_obeys_the_limit() -> None:
    order = _order(side=Side.SELL, limit_price=Decimal("0.30"))
    result = _planner().plan(order, _book(), claimed_plan=None)
    assert [fill.price for fill in result.fills] == [Decimal("0.30")]
    assert result.cancelled_quantity == Decimal("3")


def test_changed_inputs_cannot_reuse_fill_ids_or_replace_a_claimed_plan() -> None:
    order = _order()
    planner = _planner()
    original_book = _book()
    original = planner.plan(order, original_book, claimed_plan=None)
    changed_book = _book(asks=(OrderBookLevel(price="0.35", quantity="4"),))
    changed = planner.plan(order, changed_book, claimed_plan=None)
    later = replace(planner, clock=FrozenClock(NOW + timedelta(seconds=1)))
    delayed = later.plan(order, original_book, claimed_plan=None)
    assert original.fills[0].fill_id != changed.fills[0].fill_id
    assert original.fills[0].fill_id != delayed.fills[0].fill_id
    assert later.plan(order, changed_book, claimed_plan=original) is original
    with pytest.raises(SimulationInputError, match="belongs to a different approval"):
        later.plan(_order(quantity=Decimal("5")), changed_book, claimed_plan=original)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"account_id": "acct_different"}, "paper_account_mismatch"),
        ({"approval_expires_at": NOW}, "paper_approval_inactive"),
        ({"approved_at": NOW + timedelta(seconds=1)}, "paper_approval_inactive"),
        ({"time_in_force": TimeInForce.GTC}, "paper_order_unsupported"),
        ({"reduce_only": True}, "paper_order_unsupported"),
        ({"post_only": True}, "paper_order_unsupported"),
    ],
)
def test_paper_rejects_orders_outside_its_approval_or_execution_scope(
    overrides: dict[str, object], reason: str
) -> None:
    with pytest.raises(SimulationInputError) as failure:
        _planner().plan(_order(**overrides), _book(), claimed_plan=None)
    assert failure.value.reason_code == reason


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"contract_id": "ctr_different"}, "paper_book_mismatch"),
        ({"is_valid": False}, "paper_book_mismatch"),
        ({"received_at": NOW + timedelta(seconds=1)}, "paper_book_stale"),
        ({"exchange_occurred_at": NOW - timedelta(seconds=6)}, "paper_book_stale"),
        ({"bids": (OrderBookLevel(price="0.40", quantity="1"),)}, "paper_book_crossed"),
    ],
)
def test_paper_rejects_unusable_books(overrides: dict[str, object], reason: str) -> None:
    with pytest.raises(SimulationInputError) as failure:
        _planner().plan(_order(), _book(**overrides), claimed_plan=None)
    assert failure.value.reason_code == reason


def test_paper_rejects_unapproved_objects_and_unpostable_amounts() -> None:
    planner = _planner()
    with pytest.raises(SimulationInputError, match="requires an approved order"):
        planner.plan(cast("ApprovedOrder", object()), _book(), claimed_plan=None)
    with pytest.raises(PortfolioProjectionError, match="paper fill notional exceeds ledger scale"):
        planner.plan(
            _order(quantity=Decimal("1e-18")),
            _book(bids=(), asks=(OrderBookLevel(price="0.5", quantity="1"),)),
            claimed_plan=None,
        )


def test_paper_package_never_imports_adapter_or_network_boundaries() -> None:
    root = Path(pmrp.paper.__file__).resolve().parent
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imports = [name.name for name in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imports = [node.module]
            else:
                continue
            assert all(
                not name.startswith(("pmrp.adapters", "pmrp.execution", "httpx", "websockets"))
                for name in imports
            ), path.name


def _planner() -> PaperFillPlanner:
    return PaperFillPlanner(
        clock=FrozenClock(NOW),
        exchange="kalshi",
        account_id=ACCOUNT,
        currency="USD",
        max_book_age=timedelta(seconds=5),
        fee_model=FeeTableModel.from_rules(
            FeeRule("kalshi", LiquidityRole.TAKER, fixed_fee=Decimal("0.01"))
        ),
    )


def _order(**overrides: object) -> ApprovedOrder:
    return ApprovedOrder.model_validate(
        {
            "order_id": "ord_paper_test",
            "intent_id": "intent_paper_test",
            "strategy_id": "strat_paper_test",
            "risk_decision_id": "risk_paper_test",
            "exchange": "kalshi",
            "account_id": ACCOUNT,
            "market_id": "mkt_paper_test",
            "contract_id": "ctr_paper_test",
            "outcome_id": "out_yes",
            "side": Side.BUY,
            "quantity": Decimal("4"),
            "limit_price": Decimal("0.50"),
            "order_type": OrderType.LIMIT,
            "time_in_force": TimeInForce.IOC,
            "post_only": False,
            "reduce_only": False,
            "approved_at": NOW - timedelta(seconds=1),
            "client_order_id": "paper-client",
            "idempotency_key": "paper-idempotency",
            "correlation_id": "corr_paper_test",
            **overrides,
        }
    )


def _book(**overrides: object) -> OrderBookSnapshot:
    return OrderBookSnapshot.model_validate(
        {
            "market_id": "mkt_paper_test",
            "contract_id": "ctr_paper_test",
            "exchange": "kalshi",
            "received_at": NOW,
            "bids": (OrderBookLevel(price="0.30", quantity="1"),),
            "asks": (
                OrderBookLevel(price="0.40", quantity="1"),
                OrderBookLevel(price="0.50", quantity="2"),
                OrderBookLevel(price="0.60", quantity="100"),
            ),
            **overrides,
        }
    )
