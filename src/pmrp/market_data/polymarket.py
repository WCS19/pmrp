"""Wire an injected public transport to a durable market feed archive."""

from __future__ import annotations

from pmrp.adapters.polymarket.frame_archive import PolymarketPublicFrameArchive
from pmrp.adapters.polymarket.websocket import (
    PolymarketWebSocketConnection,
    PolymarketWebSocketSubscriptionPlan,
    PolymarketWebSocketTransport,
)
from pmrp.clock import Clock
from pmrp.schemas.enums import Environment
from pmrp.storage.repositories.raw_exchange import RawExchangeArchive


async def subscribe_recorded_polymarket(
    *,
    transport: PolymarketWebSocketTransport,
    plan: PolymarketWebSocketSubscriptionPlan,
    clock: Clock,
    connection_id: str,
    environment: Environment,
    archive: RawExchangeArchive,
) -> PolymarketWebSocketConnection:
    """Subscribe to public data with a mandatory commit-before-parse archive."""

    recorder = PolymarketPublicFrameArchive(
        clock=clock, connection_id=connection_id, environment=environment, append=archive.append
    )
    connection = PolymarketWebSocketConnection(transport=transport, record_frame=recorder.record)
    await connection.subscribe(plan)
    return connection
