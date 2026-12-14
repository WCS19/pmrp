"""Coverage for the bounded, public-only WebSocket client wiring."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConcurrencyError, InvalidStatus, ProtocolError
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


async def test_close_deadline_aborts_a_stuck_socket() -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    never = asyncio.Event()
    socket.close.side_effect = never.wait
    with pytest.raises(AdapterTimeoutError, match="timed out while closing"):
        await PolymarketPublicTransport(socket, close_timeout_seconds=1).close()
    socket.transport.abort.assert_called_once()


async def test_a_hung_driver_cannot_outlast_the_send_or_receive_deadline() -> None:
    socket = AsyncMock()
    socket.transport = MagicMock()
    never = asyncio.Event()

    async def hang(*_: object) -> None:
        await never.wait()

    socket.recv.side_effect = hang
    socket.send.side_effect = hang
    transport = PolymarketPublicTransport(socket)
    with pytest.raises(AdapterTimeoutError, match="timed out while receiving"):
        await transport.receive_text(timeout_seconds=1)
    socket.transport.abort.assert_not_called()
    with pytest.raises(AdapterTimeoutError, match="timed out while sending"):
        await transport.send_text("PING", timeout_seconds=1)
    socket.transport.abort.assert_called_once()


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
