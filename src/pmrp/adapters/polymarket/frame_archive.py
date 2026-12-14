"""Capture exact public Polymarket market frames before normalization."""

from __future__ import annotations

from base64 import b64encode
from collections.abc import Awaitable, Callable
from hashlib import sha256
from uuid import uuid4

from pmrp.adapters.base.responses import RawExchangeEvent
from pmrp.adapters.polymarket.websocket import POLYMARKET_MARKET_WEBSOCKET_PATH
from pmrp.clock import Clock
from pmrp.schemas.enums import Environment, ExchangeName
from pmrp.schemas.serialization import canonical_sha256


class PolymarketPublicFrameArchive:
    """Record exact incoming text bytes for a single public connection."""

    def __init__(
        self,
        *,
        clock: Clock,
        connection_id: str,
        environment: Environment,
        append: Callable[[RawExchangeEvent], Awaitable[None]],
    ) -> None:
        self._clock = clock
        self._connection_id = connection_id
        self._environment = environment
        self._append = append
        self._instance_id = uuid4().hex
        self._ordinal = 0

    async def record(self, frame: str) -> None:
        received_at = self._clock.now()
        payload = frame.encode("utf-8")
        self._ordinal += 1
        digest = canonical_sha256(
            {
                "connection_id": self._connection_id,
                "instance_id": self._instance_id,
                "received_at": received_at,
                "ordinal": self._ordinal,
            }
        ).removeprefix("sha256:")
        await self._append(
            RawExchangeEvent(
                raw_record_id=f"raw_polymarket_{digest}",
                exchange=ExchangeName.POLYMARKET.value,
                environment=self._environment,
                connection_id=self._connection_id,
                endpoint=POLYMARKET_MARKET_WEBSOCKET_PATH,
                channel="market",
                received_at=received_at,
                content_type="text/plain",
                payload_bytes_b64=b64encode(payload).decode("ascii"),
                payload_hash=f"sha256:{sha256(payload).hexdigest()}",
            )
        )
