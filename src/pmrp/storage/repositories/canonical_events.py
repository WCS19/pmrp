"""Typed repository for immutable canonical event persistence."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.schemas.events import (
    PORTFOLIO_POSITION_CHANGED_EVENT_TYPE,
    RISK_APPROVED_EVENT_TYPE,
    EventEnvelope,
    PositionChangedEvent,
    PositionChangedEventV2,
    RiskApprovedEvent,
)
from pmrp.schemas.identifiers import EventId
from pmrp.schemas.serialization import canonical_json, canonical_sha256, to_canonical_data
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import CanonicalEventRow, EventIdRow
from pmrp.storage.repositories.event_contracts import (
    CanonicalEventContract,
    canonical_event_payload,
    validated_event_envelope,
)


class CanonicalEventRepository:
    """Persist canonical events for replay, audit, and durable publication."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_event(self, event: CanonicalEventContract) -> None:
        """Insert one canonical event and flush without committing."""

        await self.add_events((event,))

    async def add_events(self, events: Iterable[CanonicalEventContract]) -> None:
        """Insert canonical events and global event IDs, then flush once."""

        rows = tuple(canonical_event_to_rows(event) for event in events)
        try:
            for event_id_row, canonical_event_row in rows:
                self._session.add(event_id_row)
                self._session.add(canonical_event_row)
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from exc

    async def get_position_change(
        self, event_id: EventId | str
    ) -> PositionChangedEvent | PositionChangedEventV2 | None:
        """Read and verify a historical position-change event by global ID."""

        row = await self._get_by_type(event_id, event_type=PORTFOLIO_POSITION_CHANGED_EVENT_TYPE)
        return None if row is None else _position_change_from_row(row)

    async def matches_risk_approval(self, event: RiskApprovedEvent) -> bool:
        """Verify that the exact proposed approval already exists in canonical storage."""

        envelope = event.envelope
        row = await self._get_by_type(envelope.event_id, event_type=RISK_APPROVED_EVENT_TYPE)
        if row is None:
            return False
        try:
            payload_hash = canonical_sha256(row.payload)
        except (TypeError, ValueError):
            raise InvariantViolationError("invalid stored risk approval payload") from None
        if payload_hash != row.payload_hash:
            raise InvariantViolationError("stored risk approval does not match its payload hash")
        if canonical_sha256(event) != row.payload_hash:
            return False
        if (
            envelope.event_id != row.event_id
            or envelope.occurred_at != row.occurred_at
            or envelope.causation_id != row.causation_id
            or envelope.schema_version != row.schema_version
        ):
            raise InvariantViolationError("stored risk approval does not match its event index")
        return True

    async def _get_by_type(
        self, event_id: EventId | str, *, event_type: str
    ) -> CanonicalEventRow | None:
        identifier = event_id if type(event_id) is EventId else EventId(event_id)
        statement = (
            select(CanonicalEventRow)
            .join_from(
                EventIdRow,
                CanonicalEventRow,
                (CanonicalEventRow.event_id == EventIdRow.event_id)
                & (CanonicalEventRow.occurred_at == EventIdRow.occurred_at),
            )
            .where(
                EventIdRow.event_id == str(identifier),
                CanonicalEventRow.event_type == event_type,
            )
        )
        try:
            result = await self._session.execute(statement)
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None
        return result.scalar_one_or_none()


def _position_change_from_row(
    row: CanonicalEventRow,
) -> PositionChangedEvent | PositionChangedEventV2:
    model: type[PositionChangedEvent] | type[PositionChangedEventV2]
    match row.schema_version:
        case 1:
            model = PositionChangedEvent
        case 2:
            model = PositionChangedEventV2
        case _:
            raise InvariantViolationError("unsupported stored position event schema version")
    try:
        if canonical_sha256(row.payload) != row.payload_hash:
            raise InvariantViolationError("stored position event does not match its payload hash")
        event = model.model_validate_json(canonical_json(row.payload))
    except (TypeError, ValueError):
        raise InvariantViolationError("invalid stored position event payload") from None
    envelope = event.envelope
    if (
        envelope.event_id != row.event_id
        or envelope.occurred_at != row.occurred_at
        or envelope.causation_id != row.causation_id
        or canonical_sha256(event) != row.payload_hash
    ):
        raise InvariantViolationError("stored position event does not match its index or hash")
    return event


def canonical_event_to_rows(
    event: CanonicalEventContract,
) -> tuple[EventIdRow, CanonicalEventRow]:
    """Map one canonical event contract into durable event storage rows."""

    envelope = validated_event_envelope(event)
    return (
        EventIdRow(
            event_id=str(envelope.event_id),
            occurred_at=envelope.occurred_at,
        ),
        _canonical_event_row(event, envelope=envelope),
    )


def _canonical_event_row(
    event: CanonicalEventContract,
    *,
    envelope: EventEnvelope,
) -> CanonicalEventRow:
    payload = canonical_event_payload(event)
    return CanonicalEventRow(
        occurred_at=envelope.occurred_at,
        event_id=str(envelope.event_id),
        event_type=envelope.event_type,
        schema_version=int(envelope.schema_version),
        received_at=envelope.received_at,
        published_at=envelope.published_at,
        producer=envelope.producer,
        exchange=envelope.exchange,
        market_id=_optional_identifier(envelope.market_id),
        account_id=_optional_identifier(envelope.account_id),
        strategy_id=_optional_identifier(envelope.strategy_id),
        order_id=_optional_identifier(envelope.order_id),
        correlation_id=str(envelope.correlation_id),
        causation_id=_optional_identifier(envelope.causation_id),
        trace_id=envelope.trace_id,
        replay_session_id=_optional_identifier(envelope.replay_session_id),
        simulation_session_id=_optional_identifier(envelope.simulation_session_id),
        quality_flags=[flag.value for flag in envelope.quality_flags],
        attributes=_canonical_attributes(envelope),
        payload=payload,
        payload_hash=canonical_sha256(event),
    )


def _canonical_attributes(envelope: EventEnvelope) -> dict[str, object]:
    attributes = to_canonical_data(envelope.attributes)
    if not isinstance(attributes, dict):
        raise InvariantViolationError("canonical event attributes must serialize as a JSON object")
    return attributes


def _optional_identifier(value: object | None) -> str | None:
    if value is None:
        return None
    return str(value)
