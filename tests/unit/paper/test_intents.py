"""Tests for paper signal lineage and deterministic intent sizing."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from pmrp.clock import FrozenClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.paper.intents import PaperBuyIntentPolicy
from pmrp.schemas.enums import OrderType, Side, TimeInForce
from pmrp.schemas.events import (
    MARKET_ORDER_BOOK_SNAPSHOT_EVENT_TYPE,
    STRATEGY_SIGNAL_GENERATED_EVENT_TYPE,
    OrderBookSnapshotEvent,
    SignalGeneratedEvent,
)
from pmrp.schemas.identifiers import ContractId, MarketId, OutcomeId, StrategyId
from pmrp.schemas.market_data import OrderBookLevel, OrderBookSnapshot
from pmrp.schemas.strategy import Signal, SignalDirection

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 4, 12, tzinfo=UTC)
MARKET = MarketId("mkt_paper_intent")
CONTRACT = ContractId("ctr_paper_intent")
OUTCOME = OutcomeId("out_paper_intent")
STRATEGY = StrategyId("strat_paper_intent")


def test_paper_signal_creates_one_stable_ioc_intent_for_centralized_risk() -> None:
    policy = _policy()
    signal, source = _events()
    intent = policy.build(signal, source)
    assert intent is not None
    assert intent.side is Side.BUY
    assert intent.time_in_force is TimeInForce.IOC
    assert intent.order_type is OrderType.LIMIT
    assert intent.limit_price == Decimal("0.40")
    assert intent.quantity == Decimal("2.5")
    assert intent.signal_ids == (signal.signal.signal_id,)
    assert intent.outcome_id == OUTCOME
    assert intent.correlation_id == source.envelope.correlation_id
    assert intent.expires_at == signal.signal.valid_until
    assert (
        replace(policy, clock=FrozenClock(NOW + timedelta(seconds=1))).build(signal, source)
        == intent
    )
    other = replace(policy, session_key="different-session").build(signal, source)
    assert other is not None
    assert other.intent_id != intent.intent_id
    assert other.idempotency_key != intent.idempotency_key


def test_changed_terms_do_not_reuse_the_original_intent_identity() -> None:
    policy = _policy()
    signal, source = _events()
    original = policy.build(signal, source)
    resized = replace(policy, quantity=Decimal("3")).build(signal, source)
    assert original is not None
    assert resized is not None
    assert resized.intent_id != original.intent_id
    assert resized.idempotency_key != original.idempotency_key


@pytest.mark.parametrize(
    "change",
    [
        {"direction": SignalDirection.SELL},
        {"fair_probability": Decimal("0.40")},
        {"outcome_id": OutcomeId("out_different")},
        {"contract_id": ContractId("ctr_different")},
        {"signal_type": "other"},
    ],
)
def test_paper_ignores_other_signals(change: dict[str, object]) -> None:
    generated, source = _events()
    candidate = generated.model_copy(update={"signal": generated.signal.model_copy(update=change)})
    assert _policy().build(candidate, source) is None


def test_paper_rejects_wrong_source_and_expired_signal() -> None:
    generated, source = _events()
    orphan = generated.model_copy(
        update={"envelope": generated.envelope.model_copy(update={"causation_id": None})}
    )
    assert _policy().build(orphan, source) is None
    ended = replace(_policy(), clock=FrozenClock(NOW + timedelta(seconds=2)))
    assert ended.build(generated, source) is None


def test_paper_rejects_crossed_books_and_mismatched_signal_timestamps() -> None:
    generated, source = _events()
    crossed = source.model_copy(
        update={"snapshot": source.snapshot.model_copy(update={"bids": source.snapshot.asks})}
    )
    assert _policy().build(generated, crossed) is None
    older_envelope = generated.envelope.model_copy(
        update={"occurred_at": NOW - timedelta(seconds=1)}
    )
    assert (
        _policy().build(generated.model_copy(update={"envelope": older_envelope}), source) is None
    )


def test_paper_policy_rejects_nonpositive_order_size() -> None:
    with pytest.raises(ValueError, match="quantity must be positive"):
        replace(_policy(), quantity=Decimal(0))


def _policy() -> PaperBuyIntentPolicy:
    return PaperBuyIntentPolicy(
        FrozenClock(NOW),
        "paper-test-session",
        "polymarket",
        STRATEGY,
        MARKET,
        CONTRACT,
        OUTCOME,
        "paper_threshold",
        Decimal("2.5"),
    )


def _events() -> tuple[SignalGeneratedEvent, OrderBookSnapshotEvent]:
    factory = EventFactory(
        clock=FrozenClock(NOW),
        registry=default_event_type_registry(),
        identifier_generator=DeterministicEventIdentifierGenerator(),
    )
    source = OrderBookSnapshotEvent(
        envelope=factory.create_envelope(
            event_type=MARKET_ORDER_BOOK_SNAPSHOT_EVENT_TYPE,
            producer="market_data",
            exchange="polymarket",
            market_id=MARKET,
        ),
        snapshot=OrderBookSnapshot(
            market_id=MARKET,
            contract_id=CONTRACT,
            exchange="polymarket",
            received_at=NOW,
            bids=(OrderBookLevel(price="0.35", quantity="2"),),
            asks=(OrderBookLevel(price="0.40", quantity="3"),),
        ),
    )
    generated = SignalGeneratedEvent(
        envelope=factory.create_envelope(
            event_type=STRATEGY_SIGNAL_GENERATED_EVENT_TYPE,
            producer="strategy",
            strategy_id=STRATEGY,
            market_id=MARKET,
            causation_id=source.envelope.event_id,
            correlation_id=source.envelope.correlation_id,
        ),
        signal=Signal(
            signal_id="sig_paper_test",
            strategy_id=STRATEGY,
            market_id=MARKET,
            contract_id=CONTRACT,
            signal_type="paper_threshold",
            direction=SignalDirection.BUY,
            fair_probability=Decimal("0.5"),
            valid_from=NOW,
            valid_until=NOW + timedelta(seconds=2),
            reason_code="test_threshold",
            correlation_id=source.envelope.correlation_id,
        ),
    )
    return generated, source
