"""Test byte-for-byte mapping and hash validation for raw exchange records."""

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import AsyncMock, MagicMock

import pytest

from pmrp.adapters.base.responses import RawExchangeEvent
from pmrp.schemas.enums import Environment
from pmrp.storage.errors import InvariantViolationError
from pmrp.storage.repositories.raw_exchange import RawExchangeRecordRepository, raw_exchange_to_row

pytestmark = pytest.mark.unit


def _event(payload: bytes, *, text: bool = False) -> RawExchangeEvent:
    return RawExchangeEvent(
        raw_record_id="raw_archive_test",
        exchange="polymarket",
        environment=Environment.TEST,
        received_at=datetime(2026, 7, 29, tzinfo=UTC),
        payload_text=payload.decode("utf-8") if text else None,
        payload_bytes_b64=None if text else b64encode(payload).decode("ascii"),
        payload_hash=f"sha256:{sha256(payload).hexdigest()}",
    )


@pytest.mark.parametrize("payload", [b"", b"\x00\xff", b"   { }\n"])
async def test_append_flushes_exact_bytes_without_committing(payload: bytes) -> None:
    session = MagicMock()
    session.flush = AsyncMock()
    event = _event(payload)
    await RawExchangeRecordRepository(session).add(event)
    row = session.add.call_args.args[0]
    assert row.payload_bytes == payload
    assert row.payload_text is None
    assert row.payload_hash == event.payload_hash
    session.flush.assert_awaited_once()
    session.commit.assert_not_called()


def test_text_payload_storage_has_same_utf8_digest() -> None:
    event = _event(b'{"price":"0.37"}', text=True)
    row = raw_exchange_to_row(event)
    assert row.payload_text == event.payload_text
    assert row.payload_bytes is None


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"payload_hash": "sha256:wrong"}, "payload hash does not match"),
        ({"payload_bytes_b64": "?"}, "invalid raw exchange base64"),
    ],
)
def test_archive_rejects_corrupt_evidence(changes: dict[str, object], error: str) -> None:
    with pytest.raises(InvariantViolationError, match=error):
        raw_exchange_to_row(_event(b"{}").model_copy(update=changes))
