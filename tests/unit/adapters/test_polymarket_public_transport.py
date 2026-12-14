"""Coverage for the bounded, public-only WebSocket client wiring."""

import asyncio
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import (
    ConcurrencyError,
    ConnectionClosedError,
    InvalidMessage,
    InvalidState,
    InvalidStatus,
    NegotiationError,
    PayloadTooBig,
    ProtocolError,
    WebSocketException,
)
from websockets.frames import Close, CloseCode
from websockets.http11 import Response

from pmrp.adapters.base.errors import (
    AdapterProtocolError,
    AdapterTimeoutError,
    AdapterTransportError,
)
from pmrp.adapters.polymarket import public_transport
from pmrp.adapters.polymarket.public_transport import PolymarketPublicTransport
from pmrp.adapters.polymarket.websocket import POLYMARKET_MARKET_WEBSOCKET_URL

pytestmark = pytest.mark.unit


async def test_public_transport_connects_without_credentials_or_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = AsyncMock()
    socket.recv.return_value = "PONG"
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(public_transport, "_FixedEndpointConnect", connect)
    transport = await PolymarketPublicTransport.open(timeout_seconds=9)
    connect.assert_awaited_once_with(
        POLYMARKET_MARKET_WEBSOCKET_URL,
        open_timeout=9,
        close_timeout=9,
        max_queue=16,
        max_size=1024 * 1024,
        proxy=None,
        compression=None,
        ping_interval=None,
    )
    await transport.send_json({"type": "market", "assets_ids": ["101"]}, timeout_seconds=2)
    socket.send.assert_awaited_once_with('{"assets_ids":["101"],"type":"market"}')
    assert await transport.receive_text(timeout_seconds=3) == "PONG"
    await transport.close()
    socket.close.assert_awaited_once()


async def test_transport_classifies_failures_without_exposing_driver_text() -> None:
    socket = AsyncMock()
    transport = PolymarketPublicTransport(socket)
    socket.recv.side_effect = TimeoutError("private transport context")
    with pytest.raises(AdapterTimeoutError, match="timed out while receiving") as failure:
        await transport.receive_text(timeout_seconds=1)
    assert "private transport context" not in str(failure.value)
    socket.send.side_effect = OSError("private transport context")
    with pytest.raises(AdapterTransportError, match="failed while sending"):
        await transport.send_text("PING", timeout_seconds=1)
    socket.recv.side_effect = None
    socket.recv.return_value = b"unsupported"
    with pytest.raises(AdapterProtocolError, match="not text"):
        await transport.receive_text(timeout_seconds=1)


async def test_invalid_timeouts_fail_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = AsyncMock()
    monkeypatch.setattr(public_transport, "_FixedEndpointConnect", connect)
    with pytest.raises(ValueError, match="must be positive"):
        await PolymarketPublicTransport.open(timeout_seconds=0)
    with pytest.raises(ValueError, match="at most 120"):
        await PolymarketPublicTransport.open(timeout_seconds=121)
    with pytest.raises(TypeError, match="must be an integer"):
        await PolymarketPublicTransport.open(timeout_seconds=True)
    connect.assert_not_awaited()
    socket = AsyncMock()
    with pytest.raises(TypeError, match="must be an integer"):
        PolymarketPublicTransport(socket, close_timeout_seconds=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most 120"):
        await PolymarketPublicTransport(socket).receive_text(timeout_seconds=121)
    socket.recv.assert_not_awaited()


async def test_driver_cannot_follow_redirect_to_a_different_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    socket.handshake.side_effect = InvalidStatus(
        Response(302, "Found", Headers([("Location", "wss://elsewhere.invalid/market")]))
    )
    open_tcp = AsyncMock(return_value=socket)
    monkeypatch.setattr(public_transport._FixedEndpointConnect, "open_tcp_connection", open_tcp)
    with pytest.raises(AdapterProtocolError, match="rejected the handshake"):
        await PolymarketPublicTransport.open()
    open_tcp.assert_awaited_once()
    socket.transport.abort.assert_called_once()


class _ExpiredDeadline:
    """Stand in for asyncio.timeout, recording its deadline and expiring at once."""

    recorded: ClassVar[list[float]] = []

    def __init__(self, delay: float) -> None:
        self.recorded.append(delay)

    async def __aenter__(self) -> None:
        raise TimeoutError

    async def __aexit__(self, *_: object) -> bool:
        return False


async def test_every_bounded_await_runs_inside_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ExpiredDeadline, "recorded", [])
    monkeypatch.setattr(asyncio, "timeout", _ExpiredDeadline)
    socket = AsyncMock()
    socket.transport = MagicMock()
    transport = PolymarketPublicTransport(socket, close_timeout_seconds=7)
    with pytest.raises(AdapterTimeoutError, match="timed out while receiving"):
        await transport.receive_text(timeout_seconds=3)
    with pytest.raises(AdapterTimeoutError, match="timed out while sending"):
        await transport.send_text("PING", timeout_seconds=4)
    with pytest.raises(AdapterTimeoutError, match="timed out while closing"):
        await transport.close()
    # Each driver call is reached only from inside its deadline, so none of them ran.
    assert _ExpiredDeadline.recorded == [3, 4, 7]
    socket.recv.assert_not_awaited()
    socket.send.assert_not_awaited()
    socket.close.assert_not_awaited()
    # A receive timeout leaves the socket usable; a send or close timeout drops it.
    assert socket.transport.abort.call_count == 2


async def test_protocol_breaches_are_not_reported_as_retryable_transport_failures() -> None:
    socket = AsyncMock()
    transport = PolymarketPublicTransport(socket)
    socket.recv.side_effect = ProtocolError("private driver context")
    with pytest.raises(AdapterProtocolError, match="unusable frame") as failure:
        await transport.receive_text(timeout_seconds=1)
    assert failure.value.retryable is False
    assert "private driver context" not in str(failure.value)


async def test_caller_misuse_escapes_instead_of_posing_as_an_exchange_failure() -> None:
    socket = AsyncMock()
    transport = PolymarketPublicTransport(socket)
    socket.recv.side_effect = ConcurrencyError("two coroutines called recv")
    with pytest.raises(ConcurrencyError):
        await transport.receive_text(timeout_seconds=1)


async def _invoke(transport: PolymarketPublicTransport, operation: str) -> None:
    if operation == "receiving":
        await transport.receive_text(timeout_seconds=1)
    elif operation == "sending":
        await transport.send_text("PING", timeout_seconds=1)
    else:
        await transport.close()


def _closed(code: int) -> ConnectionClosedError:
    return ConnectionClosedError(Close(code, "closed"), None)


@pytest.mark.parametrize(
    ("status", "expected", "retryable"),
    [
        (503, AdapterTransportError, True),
        (429, AdapterTransportError, True),
        (404, AdapterProtocolError, False),
        (403, AdapterProtocolError, False),
    ],
)
async def test_handshake_rejection_retryability_follows_the_status(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: type[Exception],
    retryable: bool,
) -> None:
    connect = AsyncMock(side_effect=InvalidStatus(Response(status, "", Headers())))
    monkeypatch.setattr(public_transport, "_FixedEndpointConnect", connect)
    with pytest.raises(expected) as failure:
        await PolymarketPublicTransport.open()
    assert failure.value.retryable is retryable  # type: ignore[attr-defined]


async def test_a_reset_during_the_handshake_stays_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The driver reports a reset or EOF mid-handshake as a malformed HTTP response.
    connect = AsyncMock(side_effect=InvalidMessage("did not receive a valid HTTP response"))
    monkeypatch.setattr(public_transport, "_FixedEndpointConnect", connect)
    with pytest.raises(AdapterTransportError, match="failed while opening") as failure:
        await PolymarketPublicTransport.open()
    assert failure.value.retryable is True


@pytest.mark.parametrize(
    ("code", "expected", "retryable"),
    [
        (CloseCode.MESSAGE_TOO_BIG, AdapterProtocolError, False),
        (CloseCode.PROTOCOL_ERROR, AdapterProtocolError, False),
        (CloseCode.INVALID_DATA, AdapterProtocolError, False),
        (CloseCode.NORMAL_CLOSURE, AdapterTransportError, True),
        (CloseCode.GOING_AWAY, AdapterTransportError, True),
        (CloseCode.INTERNAL_ERROR, AdapterTransportError, True),
    ],
)
async def test_a_closed_connection_is_classified_by_its_close_code(
    code: int, expected: type[Exception], retryable: bool
) -> None:
    # The driver turns a real framing breach into a close carrying the reason code,
    # so the close code, not the raised class, is what distinguishes the two cases.
    socket = AsyncMock()
    socket.recv.side_effect = _closed(code)
    with pytest.raises(expected) as failure:
        await PolymarketPublicTransport(socket).receive_text(timeout_seconds=1)
    assert failure.value.retryable is retryable  # type: ignore[attr-defined]


async def test_a_breach_detected_by_this_side_is_classified_from_the_sent_close() -> None:
    socket = AsyncMock()
    socket.recv.side_effect = ConnectionClosedError(None, Close(CloseCode.MESSAGE_TOO_BIG, "big"))
    with pytest.raises(AdapterProtocolError, match="protocol breach while receiving"):
        await PolymarketPublicTransport(socket).receive_text(timeout_seconds=1)


async def test_abort_failure_cannot_replace_the_adapter_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_ExpiredDeadline, "recorded", [])
    monkeypatch.setattr(asyncio, "timeout", _ExpiredDeadline)
    socket = AsyncMock()
    socket.transport = MagicMock()
    socket.transport.abort.side_effect = RuntimeError("uvloop teardown failed")
    with pytest.raises(AdapterTimeoutError, match="timed out while closing"):
        await PolymarketPublicTransport(socket, close_timeout_seconds=2).close()


@pytest.mark.parametrize(
    ("failure", "expected", "message"),
    [
        (TimeoutError(), AdapterTimeoutError, "timed out while opening"),
        (NegotiationError("private driver context"), AdapterProtocolError, "handshake"),
        (OSError("private driver context"), AdapterTransportError, "failed while opening"),
        (WebSocketException("private driver context"), AdapterTransportError, "failed while"),
    ],
)
async def test_open_classifies_every_driver_failure(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected: type[Exception],
    message: str,
) -> None:
    connect = AsyncMock(side_effect=failure)
    monkeypatch.setattr(public_transport, "_FixedEndpointConnect", connect)
    with pytest.raises(expected, match=message) as raised:
        await PolymarketPublicTransport.open()
    assert "private driver context" not in str(raised.value)


@pytest.mark.parametrize("operation", ["receiving", "sending", "closing"])
async def test_every_operation_classifies_a_plain_transport_failure(operation: str) -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    failure = OSError("private driver context")
    socket.recv.side_effect = failure
    socket.send.side_effect = failure
    socket.close.side_effect = failure
    transport = PolymarketPublicTransport(socket)
    with pytest.raises(AdapterTransportError, match=f"failed while {operation}") as raised:
        await _invoke(transport, operation)
    assert "private driver context" not in str(raised.value)


@pytest.mark.parametrize("operation", ["receiving", "sending", "closing"])
async def test_every_operation_classifies_a_close_by_its_code(operation: str) -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    closed = _closed(CloseCode.PROTOCOL_ERROR)
    socket.recv.side_effect = closed
    socket.send.side_effect = closed
    socket.close.side_effect = closed
    transport = PolymarketPublicTransport(socket)
    with pytest.raises(AdapterProtocolError, match=f"protocol breach while {operation}"):
        await _invoke(transport, operation)


@pytest.mark.parametrize(("operation", "aborts"), [("sending", 1), ("closing", 1)])
async def test_cancelling_a_write_drops_the_socket_before_propagating(
    operation: str, aborts: int
) -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    socket.send.side_effect = asyncio.CancelledError()
    socket.close.side_effect = asyncio.CancelledError()
    transport = PolymarketPublicTransport(socket)
    with pytest.raises(asyncio.CancelledError):
        await _invoke(transport, operation)
    assert socket.transport.abort.call_count == aborts


@pytest.mark.parametrize("operation", ["sending", "closing"])
async def test_caller_misuse_escapes_from_every_write_path(operation: str) -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    socket.send.side_effect = InvalidState("sent a frame after closing")
    socket.close.side_effect = InvalidState("closed twice")
    transport = PolymarketPublicTransport(socket)
    with pytest.raises(InvalidState):
        await _invoke(transport, operation)
    socket.transport.abort.assert_not_called()


async def test_a_refused_outbound_frame_is_a_protocol_error() -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    socket.send.side_effect = PayloadTooBig(2, 1)
    with pytest.raises(AdapterProtocolError, match="refused an outbound frame"):
        await PolymarketPublicTransport(socket).send_text("PING", timeout_seconds=1)
