"""Bounded, unauthenticated WebSocket transport for Polymarket market data."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import (
    ConcurrencyError,
    ConnectionClosed,
    InvalidHandshake,
    InvalidMessage,
    InvalidState,
    InvalidStatus,
    PayloadTooBig,
    ProtocolError,
    TooManyFragments,
    WebSocketException,
)
from websockets.frames import CloseCode

from pmrp.adapters.base.errors import (
    AdapterEndpointCategory,
    AdapterError,
    AdapterProtocolError,
    AdapterTimeoutError,
    AdapterTransportError,
)
from pmrp.adapters.polymarket.websocket import (
    POLYMARKET_DEFAULT_WEBSOCKET_TIMEOUT_SECONDS,
    POLYMARKET_MARKET_WEBSOCKET_URL,
    PolymarketWebSocketTransport,
    _validate_timeout_seconds,
)
from pmrp.schemas.serialization import canonical_json

_SCOPE = AdapterEndpointCategory.STREAM
_MAX_FRAME_BYTES = 1024 * 1024
_MAX_QUEUED_FRAMES = 16

# The driver raises these when a peer breaks the protocol; retrying cannot fix them.
# In practice the asyncio driver converts most of them into a ConnectionClosed carrying a
# close code, which _closed_failure classifies, so these arms are the defensive edge.
_PROTOCOL_FAILURES = (ProtocolError, PayloadTooBig, TooManyFragments)

# Close codes the peer or the driver sends when a frame broke the protocol.
_PROTOCOL_CLOSE_CODES = frozenset(
    {
        CloseCode.PROTOCOL_ERROR,
        CloseCode.UNSUPPORTED_DATA,
        CloseCode.INVALID_DATA,
        CloseCode.MESSAGE_TOO_BIG,
        CloseCode.MANDATORY_EXTENSION,
    }
)

# These two signal caller misuse, so they escape unwrapped instead of posing as
# exchange failures. Their messages are driver-authored constants, not payloads.
_CALLER_MISUSE = (InvalidState, ConcurrencyError)


class _FixedEndpointConnect(connect):
    """Disable redirect handling before the driver opens a second connection."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


class PolymarketPublicTransport(PolymarketWebSocketTransport):
    """Connect only to the public market endpoint, without proxy or credentials."""

    def __init__(
        self,
        connection: ClientConnection,
        *,
        close_timeout_seconds: int = POLYMARKET_DEFAULT_WEBSOCKET_TIMEOUT_SECONDS,
    ) -> None:
        self._connection = connection
        self._close_timeout_seconds = _validate_timeout_seconds(
            close_timeout_seconds, field_name="close_timeout_seconds"
        )

    @classmethod
    async def open(
        cls, *, timeout_seconds: int = POLYMARKET_DEFAULT_WEBSOCKET_TIMEOUT_SECONDS
    ) -> PolymarketPublicTransport:
        _validate_timeout_seconds(timeout_seconds)
        try:
            connection = await _FixedEndpointConnect(
                POLYMARKET_MARKET_WEBSOCKET_URL,
                open_timeout=timeout_seconds,
                close_timeout=timeout_seconds,
                max_size=_MAX_FRAME_BYTES,
                max_queue=_MAX_QUEUED_FRAMES,
                compression=None,
                proxy=None,
                ping_interval=None,
            )
        except TimeoutError:
            raise _timeout("opening") from None
        except InvalidStatus as exc:
            # A gateway that is rolling, overloaded, or rate limiting answers with a status
            # a later attempt can succeed past, so only a refusal of this request is final.
            if exc.response.status_code == 429 or exc.response.status_code >= 500:
                raise _transport_error("opening") from None
            raise _protocol("rejected the handshake") from None
        except InvalidMessage:
            # The driver reports a reset or EOF mid-handshake as a malformed response.
            raise _transport_error("opening") from None
        except InvalidHandshake:
            raise _protocol("rejected the handshake") from None
        except (OSError, WebSocketException):
            raise _transport_error("opening") from None
        return cls(connection, close_timeout_seconds=timeout_seconds)

    async def receive_text(self, *, timeout_seconds: int) -> str:
        _validate_timeout_seconds(timeout_seconds)
        try:
            async with asyncio.timeout(timeout_seconds):
                payload = await self._connection.recv()
        except TimeoutError:
            raise _timeout("receiving") from None
        except _CALLER_MISUSE:
            raise
        except ConnectionClosed as exc:
            raise _closed_failure(exc, "receiving") from None
        except _PROTOCOL_FAILURES:
            raise _protocol("received an unusable frame") from None
        except (OSError, WebSocketException):
            raise _transport_error("receiving") from None
        if not isinstance(payload, str):
            raise _protocol("received a frame that is not text")
        return payload

    async def send_text(self, text: str, *, timeout_seconds: int) -> None:
        _validate_timeout_seconds(timeout_seconds)
        try:
            async with asyncio.timeout(timeout_seconds):
                await self._connection.send(text)
        except TimeoutError:
            self._abort()
            raise _timeout("sending") from None
        except asyncio.CancelledError:
            self._abort()
            raise
        except _CALLER_MISUSE:
            raise
        except ConnectionClosed as exc:
            raise _closed_failure(exc, "sending") from None
        except _PROTOCOL_FAILURES:
            raise _protocol("refused an outbound frame") from None
        except (OSError, WebSocketException):
            raise _transport_error("sending") from None

    async def send_json(self, payload: Mapping[str, object], *, timeout_seconds: int) -> None:
        await self.send_text(canonical_json(payload), timeout_seconds=timeout_seconds)

    async def close(self) -> None:
        try:
            async with asyncio.timeout(self._close_timeout_seconds):
                await self._connection.close()
        except TimeoutError:
            self._abort()
            raise _timeout("closing") from None
        except asyncio.CancelledError:
            self._abort()
            raise
        except _CALLER_MISUSE:
            raise
        except ConnectionClosed as exc:
            raise _closed_failure(exc, "closing") from None
        except (OSError, WebSocketException):
            raise _transport_error("closing") from None

    def _abort(self) -> None:
        """Drop a socket the driver may still be draining, so no caller waits on it."""

        # This runs while an adapter error is being raised; a driver or event-loop failure
        # here must not replace that error with one from the teardown.
        with contextlib.suppress(Exception):
            self._connection.transport.abort()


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


def _closed_failure(exc: ConnectionClosed, operation: str) -> AdapterError:
    """Separate a close that followed a protocol breach from an ordinary disconnect."""

    for frame in (exc.rcvd, exc.sent):
        if frame is not None and frame.code in _PROTOCOL_CLOSE_CODES:
            return _protocol(f"closed after a protocol breach while {operation}")
    return _transport_error(operation)


def _protocol(outcome: str) -> AdapterProtocolError:
    return AdapterProtocolError(
        f"Polymarket public WebSocket {outcome}",
        exchange="polymarket",
        endpoint_category=_SCOPE,
    )
