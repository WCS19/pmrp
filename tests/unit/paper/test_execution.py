"""Paper fill planning stays deterministic and fail-closed."""

import ast
import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import pmrp.paper
from pmrp.clock import FrozenClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.paper import PaperFillPlanner
from pmrp.paper.authorization import PaperExecutionScope, PaperRiskGate
from pmrp.paper.lifecycle import PaperOrderLifecycle
from pmrp.paper.workflow import PaperExecutionWorkflow
from pmrp.portfolio import PortfolioProjectionError
from pmrp.risk.events import MARKET_DATA_EVENT_ID_ATTRIBUTE, MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE
from pmrp.schemas.enums import (
    ExchangeName,
    LiquidityRole,
    OrderStatus,
    OrderType,
    RiskDecisionStatus,
    Side,
    TimeInForce,
)
from pmrp.schemas.events import (
    RISK_APPROVED_EVENT_TYPE,
    OrderFilledEvent,
    OrderPartiallyFilledEvent,
    RiskApprovedEvent,
)
from pmrp.schemas.identifiers import (
    AccountId,
    ContractId,
    EventId,
    ExchangeId,
    MarketId,
    OutcomeId,
    StrategyId,
)
from pmrp.schemas.market_data import OrderBookLevel, OrderBookSnapshot
from pmrp.schemas.orders import ApprovedOrder
from pmrp.schemas.portfolio import CashBalance
from pmrp.schemas.risk import RiskDecision, RiskRuleResult
from pmrp.schemas.serialization import canonical_sha256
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
    ("quantity", "final_status"),
    [(Decimal("3"), OrderStatus.FILLED), (Decimal("4"), OrderStatus.CANCELLED)],
)
def test_paper_order_projects_complete_history_and_fill_lineage(
    quantity: Decimal,
    final_status: OrderStatus,
) -> None:
    order = _order(quantity=quantity)
    plan = _planner().plan(order, _book(), claimed_plan=None)
    factory = _event_factory()
    approval = _approved_event(order, factory)
    lifecycle = PaperOrderLifecycle(factory)
    outcome = lifecycle.project(approval, _book(), planner=_planner())
    assert lifecycle.project(approval, _book(), planner=_planner()) == outcome

    assert outcome.order.filled_quantity == 3
    assert outcome.order.remaining_quantity == quantity - 3
    assert outcome.order.status is final_status
    assert outcome.order.average_fill_price == Decimal("0.466666666666666667")
    assert tuple(t.aggregate_version_after for t in outcome.transitions) == tuple(
        range(1, outcome.order.aggregate_version + 1)
    )
    assert isinstance(outcome.fill_events[0], OrderPartiallyFilledEvent)
    if final_status is OrderStatus.FILLED:
        assert isinstance(outcome.fill_events[-1], OrderFilledEvent)
    else:
        assert outcome.transitions[-1].reason_code == "paper_ioc_remainder"
    for event, fill in zip(outcome.fill_events, plan.fills, strict=True):
        assert event.fill == fill
        assert event.envelope.causation_id == approval.envelope.event_id
        assert event.envelope.attributes["execution_mode"] == "paper"
        assert event.transition.source_event_id == event.envelope.event_id


def test_paper_lifecycle_requires_actual_risk_terms() -> None:
    order = _order()
    factory = _event_factory()
    approval = _approved_event(order, factory)
    lifecycle = PaperOrderLifecycle(factory)
    wrong_decision = approval.decision.model_copy(update={"approved_quantity": Decimal("3")})
    with pytest.raises(SimulationInputError, match="does not match the approved order"):
        lifecycle.project(
            approval.model_copy(update={"decision": wrong_decision}), _book(), planner=_planner()
        )
    future_event = approval.envelope.model_copy(update={"occurred_at": NOW + timedelta(seconds=1)})
    with pytest.raises(SimulationInputError, match="does not match the approved order"):
        lifecycle.project(
            approval.model_copy(update={"envelope": future_event}), _book(), planner=_planner()
        )


def test_paper_lifecycle_uses_all_depth_from_the_original_book() -> None:
    order = _order(quantity=Decimal(3))
    factory = _event_factory()
    approval = _approved_event(order, factory)
    lifecycle = PaperOrderLifecycle(factory)
    book = _book()
    full = lifecycle.project(approval, book, planner=_planner())
    thinner_book = _book(asks=book.asks[:1])
    partial = lifecycle.project(approval, thinner_book, planner=_planner())
    assert full.order.status is OrderStatus.FILLED
    assert partial.order.status is OrderStatus.CANCELLED
    assert full.snapshot_hash != partial.snapshot_hash
    assert full.fill_events[0].envelope.event_id != partial.fill_events[0].envelope.event_id


def test_unfilled_fok_publishes_no_fill_and_retains_terminal_history() -> None:
    order = _order(time_in_force=TimeInForce.FOK)
    factory = _event_factory()
    plan = _planner().plan(order, _book(), claimed_plan=None)
    outcome = PaperOrderLifecycle(factory).project(
        _approved_event(order, factory), _book(), planner=_planner()
    )
    assert outcome.fill_events == ()
    assert outcome.order.status is OrderStatus.CANCELLED
    assert outcome.order.remaining_quantity == order.quantity
    assert outcome.order.average_fill_price is None
    assert outcome.snapshot_hash == plan.snapshot_hash
    assert outcome.transitions[-1].reason_code == "paper_fok_unfilled"
    assert outcome.transitions[-1].reason_text == plan.snapshot_hash


def test_order_reporting_average_works_when_cumulative_notional_is_wider_than_the_ledger() -> None:
    order = _order(quantity=Decimal("6e19"), limit_price=Decimal("3"))
    book = _book(
        bids=(),
        asks=(
            OrderBookLevel(price="2", quantity="3e19"),
            OrderBookLevel(price="3", quantity="3e19"),
        ),
    )
    factory = _event_factory()
    outcome = PaperOrderLifecycle(factory).project(
        _approved_event(order, factory), book, planner=_planner()
    )
    assert outcome.order.status is OrderStatus.FILLED
    assert outcome.order.average_fill_price == Decimal("2.5")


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


async def test_paper_workflow_posts_each_winning_fill_and_reuses_the_original_order() -> None:
    workflow, unit, accounting, gate, approval = _paper_workflow()
    original = await workflow.execute(approval, _book())
    assert original.applied
    assert original.order.status is OrderStatus.CANCELLED
    unit.orders.get.return_value = original.order
    unit.orders.list_history.return_value = unit.orders.claim.await_args.args[1]
    replay = await workflow.execute(approval, _book(is_valid=False))
    assert not replay.applied
    assert replay.order == original.order
    assert accounting.apply_in_transaction.await_count == 2
    assert (
        unit.canonical_events.add_events.await_count
        == unit.outbox_messages.add_events.await_count
        == 2
    )
    gate.check.assert_awaited_once_with(approval)
    unit.orders.claim.assert_awaited_once()
    unit.commit.assert_awaited_once()
    for call in accounting.apply_in_transaction.await_args_list:
        assert call.args[0] is unit
        assert call.kwargs["require_cash_balance"]

    changed = approval.model_copy(
        update={
            "approved_order": approval.approved_order.model_copy(
                update={"idempotency_key": "changed-key"}
            )
        }
    )
    with pytest.raises(SimulationInputError, match="does not match the paper approval"):
        await workflow.execute(changed, _book())
    unit.commit.assert_awaited_once()


async def test_paper_workflow_refuses_stop_signal_and_overdrawn_cash() -> None:
    workflow, unit, accounting, gate, approval = _paper_workflow(available=Decimal("1"))
    gate.check.side_effect = SimulationInputError("held", reason_code="paper_trading_held")
    with pytest.raises(SimulationInputError, match="held"):
        await workflow.execute(approval, _book())
    unit.orders.claim.assert_not_awaited()
    gate.check.side_effect = None
    with pytest.raises(SimulationInputError, match="overdraw available cash"):
        await workflow.execute(approval, _book())
    accounting.apply_in_transaction.assert_not_awaited()
    unit.canonical_events.add_events.assert_not_awaited()
    unit.commit.assert_not_awaited()


async def test_paper_workflow_refuses_missing_or_replaced_risk_book() -> None:
    workflow, unit, _, gate, approval = _paper_workflow()
    unlinked = approval.model_copy(
        update={"envelope": approval.envelope.model_copy(update={"attributes": {}})}
    )
    with pytest.raises(SimulationInputError, match="requires a risk-linked book event"):
        await workflow.execute(unlinked, _book())
    with pytest.raises(SimulationInputError, match="book does not match the risk approval"):
        await workflow.execute(approval, _book(is_valid=False))
    gate.check.assert_not_awaited()
    unit.orders.claim.assert_not_awaited()


async def test_paper_workflow_does_not_post_when_the_concurrent_claim_loses() -> None:
    workflow, unit, accounting, _, approval = _paper_workflow()
    outcome = workflow.lifecycle.project(approval, _book(), planner=workflow.planner)
    unit.orders.get.side_effect = [None, None, outcome.order]
    unit.orders.claim.return_value = False
    unit.orders.list_history.return_value = outcome.transitions
    replay = await workflow.execute(approval, _book())
    assert not replay.applied
    assert replay.order == outcome.order
    accounting.apply_in_transaction.assert_not_awaited()
    unit.commit.assert_not_awaited()


async def test_paper_workflow_holds_permit_through_transaction_rollback() -> None:
    workflow, unit, accounting, gate, approval = _paper_workflow()
    accounting.apply_in_transaction.side_effect = RuntimeError("posting failed")

    async def rollback(*_: object) -> bool:
        assert gate.active is True
        return False

    unit.__aexit__.side_effect = rollback
    with pytest.raises(RuntimeError, match="posting failed"):
        await workflow.execute(approval, _book())
    assert gate.active is False
    unit.commit.assert_not_awaited()


async def test_paper_risk_permit_checks_persisted_approval_and_matching_kill_switch_scopes() -> (
    None
):
    gate, unit, approval = _authorization()
    async with _authorized(gate, approval, unit):
        unit.paper_accounts.lock_paper_account.assert_awaited_once_with(
            account_id=approval.approved_order.account_id, exchange=ExchangeName.KALSHI
        )
        unit.canonical_events.matches_risk_approval.assert_awaited_once_with(approval)
        unit.kill_switches.lock_paper_execution_clear.assert_awaited_once_with(
            account_id=approval.approved_order.account_id,
            exchange_id=ExchangeId("xchg_kalshi"),
            market_id=approval.approved_order.market_id,
            strategy_id=approval.approved_order.strategy_id,
        )


async def test_paper_risk_permit_rejects_wrong_scope_missing_approval_and_kill_switch() -> None:
    gate, unit, approval = _authorization()
    foreign = _approved_event(_order(account_id=AccountId("acct_foreign")), _event_factory())
    with pytest.raises(SimulationInputError, match="outside the paper session scope"):
        async with _authorized(gate, foreign, unit):
            pytest.fail("wrong account was authorized")
    unit.canonical_events.matches_risk_approval.assert_not_awaited()

    unit.paper_accounts.lock_paper_account.return_value = False
    with pytest.raises(SimulationInputError, match="enabled simulated account"):
        async with _authorized(gate, approval, unit):
            pytest.fail("unregistered account was authorized")
    unit.canonical_events.matches_risk_approval.assert_not_awaited()
    unit.paper_accounts.lock_paper_account.return_value = True

    unit.canonical_events.matches_risk_approval.return_value = False
    with pytest.raises(SimulationInputError, match="persisted risk approval"):
        async with _authorized(gate, approval, unit):
            pytest.fail("unrecorded approval was authorized")
    unit.kill_switches.lock_paper_execution_clear.assert_not_awaited()

    unit.canonical_events.matches_risk_approval.return_value = True
    unit.kill_switches.lock_paper_execution_clear.return_value = False
    with pytest.raises(SimulationInputError, match="durable kill switch"):
        async with _authorized(gate, approval, unit):
            pytest.fail("kill-switched order was authorized")


async def test_paper_stop_waits_for_the_active_permit_and_refuses_new_ones() -> None:
    gate, unit, approval = _authorization()
    stopping = asyncio.Event()

    async def stop() -> None:
        stopping.set()
        await gate.stop()

    async with asyncio.TaskGroup() as group:
        async with _authorized(gate, approval, unit):
            stopped = group.create_task(stop())
            await asyncio.wait_for(stopping.wait(), timeout=1)
            assert not stopped.done()
            with pytest.raises(SimulationInputError, match="session is stopping"):
                async with _authorized(gate, approval, unit):
                    pytest.fail("stopping gate accepted new risk")
        await asyncio.wait_for(stopped, timeout=1)


async def test_paper_stop_denies_permit_when_requested_during_control_query() -> None:
    gate, unit, approval = _authorization()
    querying, release = asyncio.Event(), asyncio.Event()

    async def query(**_: object) -> bool:
        querying.set()
        await release.wait()
        return True

    async def authorize() -> None:
        async with AsyncExitStack() as lifetime:
            with pytest.raises(SimulationInputError, match="session is stopping"):
                await gate.authorize(approval, unit, lifetime=lifetime)
            assert not stopped.done()

    async def stop() -> None:
        release.set()
        await gate.stop()

    unit.kill_switches.lock_paper_execution_clear.side_effect = query
    async with asyncio.TaskGroup() as group:
        group.create_task(authorize())
        await asyncio.wait_for(querying.wait(), timeout=1)
        stopped = group.create_task(stop())


@asynccontextmanager
async def _authorized(
    gate: PaperRiskGate, approval: RiskApprovedEvent, unit: MagicMock
) -> AsyncIterator[None]:
    async with AsyncExitStack() as lifetime:
        await gate.authorize(approval, unit, lifetime=lifetime)
        yield


def _authorization() -> tuple[PaperRiskGate, MagicMock, RiskApprovedEvent]:
    scope = PaperExecutionScope(
        ExchangeName.KALSHI,
        ACCOUNT,
        StrategyId("strat_paper_test"),
        MarketId("mkt_paper_test"),
        ContractId("ctr_paper_test"),
        OutcomeId("out_yes"),
    )
    unit = MagicMock()
    unit.paper_accounts.lock_paper_account = AsyncMock(return_value=True)
    unit.canonical_events.matches_risk_approval = AsyncMock(return_value=True)
    unit.kill_switches.lock_paper_execution_clear = AsyncMock(return_value=True)
    return PaperRiskGate(scope), unit, _approved_event(_order(), _event_factory())


def _paper_workflow(
    *, available: Decimal = Decimal("100")
) -> tuple[PaperExecutionWorkflow, MagicMock, MagicMock, MagicMock, RiskApprovedEvent]:
    factory = _event_factory()
    approval = _approved_event(_order(), factory)
    unit = MagicMock()
    unit.__aenter__.return_value = unit
    unit.orders.get = AsyncMock(return_value=None)
    unit.orders.claim = AsyncMock(return_value=True)
    unit.orders.list_history = AsyncMock(return_value=())
    unit.cash_balances.get_by_account_currency_for_update = AsyncMock(
        return_value=CashBalance(
            balance_id="cash_paper_test",
            exchange="kalshi",
            account_id=ACCOUNT,
            currency="USD",
            available=available,
            reserved=Decimal(0),
            total=available,
            captured_at=NOW,
        )
    )
    unit.canonical_events.add_events = AsyncMock()
    unit.outbox_messages.add_events = AsyncMock()
    unit.commit = AsyncMock()
    gate = MagicMock()
    gate.check = AsyncMock()

    async def authorize(
        event: RiskApprovedEvent, transaction: object, *, lifetime: AsyncExitStack
    ) -> None:
        assert transaction is unit
        await gate.check(event)
        gate.active = True
        lifetime.callback(setattr, gate, "active", False)

    async def commit() -> None:
        assert gate.active is True

    gate.authorize = authorize
    unit.commit.side_effect = commit
    accounting = MagicMock()
    accounting.apply_in_transaction = AsyncMock()
    return (
        PaperExecutionWorkflow(
            lambda: unit, _planner(), PaperOrderLifecycle(factory), accounting, gate
        ),
        unit,
        accounting,
        gate,
        approval,
    )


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


def _event_factory() -> EventFactory:
    return EventFactory(
        clock=FrozenClock(NOW),
        registry=default_event_type_registry(),
        identifier_generator=DeterministicEventIdentifierGenerator(),
    )


def _approved_event(order: ApprovedOrder, factory: EventFactory) -> RiskApprovedEvent:
    decision = RiskDecision(
        risk_decision_id=order.risk_decision_id,
        intent_id=order.intent_id,
        status=RiskDecisionStatus.APPROVED,
        evaluated_at=order.approved_at,
        input_snapshot_id="snapshot_paper_order",
        rule_results=(
            RiskRuleResult(
                rule_id="rule_paper_test",
                rule_version="1",
                passed=True,
                reason_code="paper_test_passed",
                evaluated_at=order.approved_at,
            ),
        ),
        approved_quantity=order.quantity,
        approved_limit_price=order.limit_price,
        approval_expires_at=order.approval_expires_at,
        configuration_hash="test-paper-configuration",
        correlation_id=order.correlation_id,
    )
    envelope = factory.create_envelope(
        event_type=RISK_APPROVED_EVENT_TYPE,
        producer="risk",
        occurred_at=order.approved_at,
        exchange=order.exchange,
        account_id=order.account_id,
        market_id=order.market_id,
        strategy_id=order.strategy_id,
        order_id=order.order_id,
        correlation_id=order.correlation_id,
        causation_id=EventId("evt_paper_risk_request"),
        attributes={
            MARKET_DATA_EVENT_ID_ATTRIBUTE: "evt_paper_book",
            MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE: canonical_sha256(_book()),
        },
    )
    return RiskApprovedEvent(envelope=envelope, decision=decision, approved_order=order)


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
