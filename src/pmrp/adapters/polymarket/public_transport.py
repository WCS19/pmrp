"""Bounded, unauthenticated WebSocket transport for Polymarket market data."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from pmrp.adapters.base.errors import (
    AdapterEndpointCategory,
    AdapterProtocolError,
    AdapterTimeoutError,
    AdapterTransportError,
)
from pmrp.adapters.polymarket.websocket import POLYMARKET_MARKET_WEBSOCKET_URL
from pmrp.schemas.serialization import canonical_json

_SCOPE = AdapterEndpointCategory.STREAM


class PolymarketPublicTransport:
    """Connect only to the public market endpoint, without proxy or credentials."""

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection

    @classmethod
    async def open(cls, *, timeout_seconds: int = 10) -> PolymarketPublicTransport:
        _require_timeout(timeout_seconds)
        try:
            connection = await connect(
                POLYMARKET_MARKET_WEBSOCKET_URL,
                open_timeout=timeout_seconds,
                close_timeout=timeout_seconds,
                max_size=1024 * 1024,
                max_queue=16,
                compression=None,
                proxy=None,
                ping_interval=None,
            )
        except TimeoutError:
            raise _timeout("opening") from None
        except (OSError, WebSocketException):
            raise _transport_error("opening") from None
        return cls(connection)

    async def receive_text(self, *, timeout_seconds: int) -> str:
        _require_timeout(timeout_seconds)
        try:
            async with asyncio.timeout(timeout_seconds):
                payload = await self._connection.recv()
        except TimeoutError:
            raise _timeout("receiving") from None
        except (OSError, WebSocketException):
            raise _transport_error("receiving") from None
        if not isinstance(payload, str):
            raise AdapterProtocolError(
                "Polymarket public market stream requires a text frame",
                exchange="polymarket",
                endpoint_category=_SCOPE,
            )
        return payload

    async def send_text(self, text: str, *, timeout_seconds: int) -> None:
        _require_timeout(timeout_seconds)
        try:
            async with asyncio.timeout(timeout_seconds):
                await self._connection.send(text)
        except TimeoutError:
            raise _timeout("sending") from None
        except (OSError, WebSocketException):
            raise _transport_error("sending") from None

    async def send_json(self, payload: Mapping[str, object], *, timeout_seconds: int) -> None:
        await self.send_text(canonical_json(payload), timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        try:
            # The connect configuration sets a finite closing handshake deadline.
            await self._connection.close()
        except (OSError, WebSocketException):
            raise _transport_error("closing") from None


def _require_timeout(timeout_seconds: int) -> None:
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120:
        raise ValueError("public market transport timeout must be between 1 and 120 seconds")


def _timeout(operation: str) -> AdapterTimeoutError:
    return AdapterTimeoutError(
        f"Polymarket public WebSocket timed out while {operation}",
        exchange="polymarket",
        endpoint_category=_SCOPE,
    )


def _transport_error(operation: str) -> AdapterTransportError:
    return AdapterTransportError(
        f"Polymarket public WebSocket failed while {operation}",
        exchange="polymarket",
        endpoint_category=_SCOPE,
    )
