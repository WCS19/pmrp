"""Tests for canonical event repository mapping."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from traceback import format_exception

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.sql import ClauseElement

from pmrp.clock import FrozenClock
from pmrp.events import EventFactory, default_event_type_registry
from pmrp.risk import RiskEventFactory
from pmrp.schemas.enums import (
    DataQualityFlag,
    ExchangeName,
    OrderType,
    RiskDecisionStatus,
    Side,
    TimeInForce,
)
from pmrp.schemas.events import (
    PORTFOLIO_POSITION_CHANGED_EVENT_TYPE,
    RISK_CHECK_REQUESTED_EVENT_TYPE,
    EventEnvelope,
    PositionChangedEvent,
    PositionChangedEventV2,
    RiskApprovedEvent,
    RiskCheckRequestedEvent,
)
from pmrp.schemas.identifiers import AccountId, ContractId, MarketId, StrategyId
from pmrp.schemas.numeric import Money
from pmrp.schemas.orders import ApprovedOrder, OrderIntent
from pmrp.schemas.portfolio import Position, PositionV2
from pmrp.schemas.risk import RiskDecision, RiskInputSnapshot, RiskRuleResult
from pmrp.schemas.serialization import canonical_sha256
from pmrp.storage import InvariantViolationError, PersistenceTimeoutError
from pmrp.storage.models import CanonicalEventRow, EventIdRow
from pmrp.storage.repositories import CanonicalEventRepository, canonical_event_to_rows

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
MARKET_ID = MarketId("mkt_canonical_event_repo")
CONTRACT_ID = ContractId("ctr_canonical_event_repo")
STRATEGY_ID = StrategyId("strat_canonical_event_repo")
ACCOUNT_ID = AccountId("acct_01k00000000000000000000000")


def test_canonical_event_to_rows_serializes_event_payload_and_lineage() -> None:
    event = _risk_check_requested_event()

    event_id_row, event_row = canonical_event_to_rows(event)

    assert event_id_row.event_id == "evt_canonical_event_repo_0001"
    assert event_id_row.occurred_at == NOW
    assert event_row.occurred_at == NOW
    assert event_row.event_id == "evt_canonical_event_repo_0001"
    assert event_row.event_type == RISK_CHECK_REQUESTED_EVENT_TYPE
    assert event_row.schema_version == 1
    assert event_row.received_at == NOW + timedelta(milliseconds=100)
    assert event_row.published_at == NOW + timedelta(milliseconds=200)
    assert event_row.producer == "risk"
    assert event_row.exchange == "kalshi"
    assert event_row.market_id == "mkt_canonical_event_repo"
    assert event_row.account_id == "acct_01k00000000000000000000000"
    assert event_row.strategy_id == "strat_canonical_event_repo"
    assert event_row.order_id is None
    assert event_row.correlation_id == "corr_canonical_event_repo"
    assert event_row.causation_id == "evt_canonical_event_repo_cause"
    assert event_row.trace_id == "trace-canonical-event-repo"
    assert event_row.replay_session_id is None
    assert event_row.simulation_session_id is None
    assert event_row.quality_flags == ["replayed"]
    assert event_row.attributes == {"attempt": 1, "source": "unit"}
    assert event_row.payload["envelope"]["attributes"] == {"attempt": 1, "source": "unit"}
    assert event_row.payload["intent"]["quantity"] == "10"
    assert event_row.payload["input_snapshot"]["available_balance"] == "100.00"
    assert event_row.payload_hash == canonical_sha256(event)


def test_canonical_event_to_rows_requires_canonical_event_model() -> None:
    with pytest.raises(TypeError, match="canonical event"):
        canonical_event_to_rows(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_repository_add_events_inserts_event_id_and_event_rows() -> None:
    session = _FakeSession()
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]

    await repository.add_events((_risk_check_requested_event(), _risk_check_requested_event()))

    assert len(session.added) == 4
    assert isinstance(session.added[0], EventIdRow)
    assert isinstance(session.added[1], CanonicalEventRow)
    assert isinstance(session.added[2], EventIdRow)
    assert isinstance(session.added[3], CanonicalEventRow)
    assert session.flushed == 1
    assert session.committed == 0


@pytest.mark.asyncio
async def test_repository_add_event_classifies_sqlalchemy_flush_errors() -> None:
    session = _FakeSession(flush_error=SQLAlchemyTimeoutError("pool exhausted"))
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]

    with pytest.raises(PersistenceTimeoutError, match="timed out"):
        await repository.add_event(_risk_check_requested_event())


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_repository_loads_versioned_position_event(version: int) -> None:
    event = _position_changed_event(version)
    _, row = canonical_event_to_rows(event)
    session = _FakeSession(row=row)
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]

    assert await repository.get_position_change(event.envelope.event_id) == event
    (statement,) = session.statements
    sql = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "canonical_events.occurred_at = pmrp_event.event_ids.occurred_at" in sql
    assert "canonical_events.event_id = pmrp_event.event_ids.event_id" in sql
    assert "event_ids.event_id = 'evt_position_repo'" in sql
    assert "canonical_events.event_type = 'portfolio.position_changed'" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "replacement", "message"),
    [
        ("payload_hash", "wrong", "does not match"),
        ("causation_id", "evt_other", "does not match"),
        ("schema_version", 1, "invalid stored"),
        ("schema_version", 9, "unsupported stored"),
        ("payload", {"invalid": True}, "does not match"),
    ],
)
async def test_repository_rejects_inconsistent_position_event(
    column: str, replacement: object, message: str
) -> None:
    event = _position_changed_event(2)
    _, row = canonical_event_to_rows(event)
    setattr(row, column, replacement)
    session = _FakeSession(row=row)
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]
    with pytest.raises(InvariantViolationError, match=message):
        await repository.get_position_change(event.envelope.event_id)


@pytest.mark.asyncio
async def test_repository_does_not_invent_missing_position_event() -> None:
    repository = CanonicalEventRepository(_FakeSession())  # type: ignore[arg-type]
    assert await repository.get_position_change("evt_position_missing") is None


@pytest.mark.asyncio
async def test_repository_verifies_stored_json_before_normalization() -> None:
    event = _position_changed_event(2)
    _, row = canonical_event_to_rows(event)
    row.payload["envelope"]["occurred_at"] = "2026-09-22T12:00:00+00:00"
    repository = CanonicalEventRepository(_FakeSession(row=row))  # type: ignore[arg-type]
    with pytest.raises(InvariantViolationError, match="does not match its payload hash"):
        await repository.get_position_change(event.envelope.event_id)


@pytest.mark.asyncio
async def test_position_lookup_omits_driver_details_from_traceback() -> None:
    detail = "private-driver-detail"
    session = _FakeSession(execute_error=SQLAlchemyTimeoutError(detail))
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]
    with pytest.raises(PersistenceTimeoutError, match="timed out") as failure:
        await repository.get_position_change("evt_position_missing")
    assert detail not in "".join(format_exception(failure.value))


async def test_repository_verifies_exact_risk_approval_via_global_id() -> None:
    event = _risk_approval()
    _, row = canonical_event_to_rows(event)
    session = _FakeSession(row=row)
    repository = CanonicalEventRepository(session)  # type: ignore[arg-type]

    assert await repository.matches_risk_approval(event)
    (statement,) = session.statements
    sql = str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert "canonical_events.occurred_at = pmrp_event.event_ids.occurred_at" in sql
    assert f"event_ids.event_id = '{event.envelope.event_id}'" in sql
    assert f"canonical_events.event_type = '{event.envelope.event_type}'" in sql


async def test_repository_rejects_absent_or_altered_approval() -> None:
    event = _risk_approval()
    absent = CanonicalEventRepository(_FakeSession())  # type: ignore[arg-type]
    assert not await absent.matches_risk_approval(event)

    _, row = canonical_event_to_rows(event)
    repository = CanonicalEventRepository(_FakeSession(row=row))  # type: ignore[arg-type]
    forged = event.approved_order.model_copy(update={"idempotency_key": "another-approval"})
    assert not await repository.matches_risk_approval(
        event.model_copy(update={"approved_order": forged})
    )


@pytest.mark.parametrize(("field", "value"), [("payload_hash", "changed"), ("schema_version", 2)])
async def test_repository_raises_on_corrupt_stored_approval(field: str, value: object) -> None:
    event = _risk_approval()
    _, row = canonical_event_to_rows(event)
    setattr(row, field, value)
    repository = CanonicalEventRepository(_FakeSession(row=row))  # type: ignore[arg-type]
    with pytest.raises(InvariantViolationError, match="stored risk approval does not match"):
        await repository.matches_risk_approval(event)


async def test_repository_classifies_unserializable_stored_approval() -> None:
    event = _risk_approval()
    _, row = canonical_event_to_rows(event)
    row.payload["invalid_json_number"] = 0.5
    repository = CanonicalEventRepository(_FakeSession(row=row))  # type: ignore[arg-type]
    with pytest.raises(InvariantViolationError, match="invalid stored risk approval payload"):
        await repository.matches_risk_approval(event)


def _risk_approval() -> RiskApprovedEvent:
    intent = _intent()
    decision = RiskDecision(
        risk_decision_id="risk_canonical_event_repo",
        intent_id=intent.intent_id,
        status=RiskDecisionStatus.APPROVED,
        evaluated_at=NOW,
        input_snapshot_id=_input_snapshot().risk_input_snapshot_id,
        rule_results=(
            RiskRuleResult(
                rule_id="test", rule_version="1", passed=True, reason_code="test", evaluated_at=NOW
            ),
        ),
        approved_quantity=intent.quantity,
        approved_limit_price=intent.limit_price,
        configuration_hash="test",
        correlation_id=intent.correlation_id,
    )
    order = ApprovedOrder.model_validate(
        {
            **intent.model_dump(
                include={
                    "intent_id",
                    "strategy_id",
                    "market_id",
                    "contract_id",
                    "outcome_id",
                    "side",
                    "quantity",
                    "limit_price",
                    "order_type",
                    "time_in_force",
                    "post_only",
                    "reduce_only",
                    "idempotency_key",
                    "correlation_id",
                }
            ),
            "order_id": "ord_canonical_event_repo",
            "risk_decision_id": decision.risk_decision_id,
            "exchange": ExchangeName.KALSHI.value,
            "account_id": ACCOUNT_ID,
            "approved_at": NOW,
            "client_order_id": "client-canonical-risk-approval",
        }
    )
    factory = RiskEventFactory(
        EventFactory(clock=FrozenClock(NOW), registry=default_event_type_registry())
    )
    return factory.build_approved_event(decision, order)


def _position_changed_event(version: int) -> PositionChangedEvent | PositionChangedEventV2:
    amount = Money(amount=Decimal("0"), currency="USD")
    position = Position(
        position_id="pos_repository_audit",
        exchange="kalshi",
        account_id=ACCOUNT_ID,
        market_id=MARKET_ID,
        contract_id=CONTRACT_ID,
        outcome_id="out_yes",
        quantity=Decimal("0"),
        realized_pnl=amount,
        unrealized_pnl=amount,
        fees_paid=amount,
        rebates_received=amount,
        last_updated_at=NOW,
        aggregate_version=2,
    )
    envelope = EventEnvelope(
        event_id="evt_position_repo",
        event_type=PORTFOLIO_POSITION_CHANGED_EVENT_TYPE,
        schema_version=version,
        occurred_at=NOW,
        received_at=NOW,
        published_at=NOW,
        producer="portfolio",
        exchange=position.exchange,
        market_id=position.market_id,
        account_id=position.account_id,
        causation_id="evt_settlement",
        correlation_id="corr_position_repository",
    )
    if version == 1:
        return PositionChangedEvent(envelope=envelope, current_position=position)
    position_v2 = PositionV2.model_validate({**position.model_dump(), "carrying_cost": amount})
    return PositionChangedEventV2(envelope=envelope, current_position=position_v2)


def _risk_check_requested_event() -> RiskCheckRequestedEvent:
    return RiskCheckRequestedEvent(
        envelope=EventEnvelope(
            event_id="evt_canonical_event_repo_0001",
            event_type=RISK_CHECK_REQUESTED_EVENT_TYPE,
            schema_version=1,
            occurred_at=NOW,
            received_at=NOW + timedelta(milliseconds=100),
            published_at=NOW + timedelta(milliseconds=200),
            producer="risk",
            exchange=ExchangeName.KALSHI.value,
            market_id=MARKET_ID,
            account_id=ACCOUNT_ID,
            strategy_id=STRATEGY_ID,
            correlation_id="corr_canonical_event_repo",
            causation_id="evt_canonical_event_repo_cause",
            trace_id="trace-canonical-event-repo",
            quality_flags=(DataQualityFlag.REPLAYED,),
            attributes={"attempt": 1, "source": "unit"},
        ),
        intent=_intent(),
        input_snapshot=_input_snapshot(),
    )


def _intent() -> OrderIntent:
    return OrderIntent(
        intent_id="intent_canonical_event_repo",
        strategy_id=STRATEGY_ID,
        market_id=MARKET_ID,
        contract_id=CONTRACT_ID,
        outcome_id="out_yes",
        side=Side.BUY,
        quantity=Decimal("10"),
        limit_price=Decimal("0.50"),
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        post_only=False,
        reduce_only=False,
        urgency=Decimal("0.50"),
        created_at=NOW - timedelta(seconds=2),
        expires_at=NOW + timedelta(seconds=5),
        signal_ids=(),
        correlation_id="corr_canonical_event_repo",
        idempotency_key="idem-canonical-event-repo",
    )


def _input_snapshot() -> RiskInputSnapshot:
    return RiskInputSnapshot(
        risk_input_snapshot_id="risk_input_canonical_event_repo",
        captured_at=NOW - timedelta(seconds=1),
        strategy_id=STRATEGY_ID,
        exchange=ExchangeName.KALSHI.value,
        account_id=ACCOUNT_ID,
        market_id=MARKET_ID,
        current_position=Decimal("2"),
        open_order_quantity=Decimal("3"),
        available_balance=Decimal("100.00"),
        gross_exposure=Decimal("40.00"),
        net_exposure=Decimal("25.00"),
        daily_realized_pnl=Decimal("1.00"),
        daily_unrealized_pnl=Decimal("-0.25"),
        market_data_age_ms=250,
        reconciliation_healthy=True,
        kill_switch_clear=True,
    )


class _FakeSession:
    def __init__(
        self,
        *,
        flush_error: Exception | None = None,
        execute_error: Exception | None = None,
        row: CanonicalEventRow | None = None,
    ) -> None:
        self.added: list[EventIdRow | CanonicalEventRow] = []
        self.statements: list[ClauseElement] = []
        self.flushed = 0
        self.committed = 0
        self._flush_error = flush_error
        self._execute_error = execute_error
        self._row = row

    def add(self, row: EventIdRow | CanonicalEventRow) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        if self._flush_error is not None:
            raise self._flush_error
        self.flushed += 1

    async def execute(self, statement: ClauseElement) -> _FakeSession:
        if self._execute_error is not None:
            raise self._execute_error
        self.statements.append(statement)
        return self

    def scalar_one_or_none(self) -> CanonicalEventRow | None:
        return self._row
