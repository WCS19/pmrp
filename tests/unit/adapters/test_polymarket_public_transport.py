"""Coverage for the bounded, public-only WebSocket client wiring."""

from unittest.mock import AsyncMock

import pytest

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
    monkeypatch.setattr(public_transport, "connect", connect)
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
    with pytest.raises(AdapterProtocolError, match="requires a text frame"):
        await transport.receive_text(timeout_seconds=1)


async def test_invalid_timeouts_fail_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = AsyncMock()
    monkeypatch.setattr(public_transport, "connect", connect)
    with pytest.raises(ValueError, match="between 1 and 120"):
        await PolymarketPublicTransport.open(timeout_seconds=0)
    connect.assert_not_awaited()
