"""Append raw exchange evidence without transforming payload bytes."""

from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pmrp.adapters.base.responses import RawExchangeEvent
from pmrp.storage.errors import InvariantViolationError, classify_storage_error
from pmrp.storage.models import RawExchangeRecordRow
from pmrp.storage.session import AsyncSessionFactory
from pmrp.storage.transactions import SqlAlchemyUnitOfWork


class RawExchangeRecordRepository:
    """Write raw evidence inside an explicit caller-owned transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, event: RawExchangeEvent) -> None:
        try:
            self._session.add(raw_exchange_to_row(event))
            await self._session.flush()
        except SQLAlchemyError as exc:
            raise classify_storage_error(exc) from None


@dataclass(frozen=True, slots=True)
class RawExchangeArchive:
    """Commit incoming evidence before a caller can normalize or publish it."""

    session_factory: AsyncSessionFactory

    async def append(self, event: RawExchangeEvent) -> None:
        async with SqlAlchemyUnitOfWork(session_factory=self.session_factory) as unit:
            await RawExchangeRecordRepository(unit.session).add(event)
            await unit.commit()


def raw_exchange_to_row(event: RawExchangeEvent) -> RawExchangeRecordRow:
    """Check fidelity against the supplied hash and map the raw payload columns."""

    payload_bytes = None
    if event.payload_text is not None:
        evidence = event.payload_text.encode("utf-8")
    else:
        if event.payload_bytes_b64 is None:
            raise InvariantViolationError("raw exchange evidence has no payload")
        try:
            evidence = payload_bytes = b64decode(event.payload_bytes_b64, validate=True)
        except (Base64Error, ValueError):
            raise InvariantViolationError("invalid raw exchange base64 payload") from None
    if f"sha256:{sha256(evidence).hexdigest()}" != event.payload_hash:
        raise InvariantViolationError("raw exchange payload hash does not match its bytes")
    return RawExchangeRecordRow(
        raw_record_id=event.raw_record_id,
        exchange=event.exchange,
        environment=event.environment.value,
        connection_id=event.connection_id,
        endpoint=event.endpoint,
        channel=event.channel,
        message_type=event.message_type,
        received_at=event.received_at,
        exchange_occurred_at=event.exchange_occurred_at,
        sequence=event.sequence,
        content_type=event.content_type,
        compression=event.compression,
        payload_text=event.payload_text,
        payload_bytes=payload_bytes,
        payload_hash=event.payload_hash,
        parser_version=event.parser_version,
        transport_metadata=dict(event.transport_metadata),
    )
