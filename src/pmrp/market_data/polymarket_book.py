"""Project a scoped Polymarket book from a fresh snapshot and ordered deltas."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from pmrp.adapters.base.errors import AdapterEndpointCategory, AdapterProtocolError
from pmrp.adapters.polymarket.mapper import (
    map_polymarket_order_book_delta,
    map_polymarket_order_book_snapshot,
)
from pmrp.adapters.polymarket.raw_models import (
    PolymarketRawOrderBookSnapshot,
    PolymarketRawPriceChangeMessage,
)
from pmrp.schemas.identifiers import ContractId, MarketId
from pmrp.schemas.market_data import OrderBookSnapshot
from pmrp.simulation.order_book import apply_order_book_delta, is_crossed

_MAX_LEVELS = 1024
_MAX_ALLOWED_CLOCK_SKEW = timedelta(seconds=60)
_DEFAULT_CLOCK_SKEW = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class PolymarketBookProjection:
    """Translate one exchange market/token pair to one canonical instrument."""

    exchange_market_id: str
    exchange_asset_id: str
    market_id: MarketId
    contract_id: ContractId
    # Polymarket stamps frames with its own clock, so a frame can legitimately arrive
    # stamped slightly ahead of ours. Tolerate that much drift and reject the rest,
    # rather than treating every frame as a protocol breach on a drifting clock.
    max_clock_skew: timedelta = _DEFAULT_CLOCK_SKEW

    def __post_init__(self) -> None:
        if not self.exchange_market_id or not self.exchange_asset_id:
            raise ValueError("Polymarket book projection requires exchange identifiers")
        if not timedelta(0) <= self.max_clock_skew <= _MAX_ALLOWED_CLOCK_SKEW:
            raise ValueError("Polymarket book projection clock skew must be 0 to 60 seconds")

    def project(
        self,
        frame: PolymarketRawOrderBookSnapshot | PolymarketRawPriceChangeMessage,
        *,
        received_at: datetime,
        prior: OrderBookSnapshot | None,
    ) -> OrderBookSnapshot:
        """Apply a frame; a caller must discard the prior book after stream failure."""

        if frame.market != self.exchange_market_id:
            raise _rejected("Polymarket frame does not match the subscribed market")

        if isinstance(frame, PolymarketRawOrderBookSnapshot):
            book = map_polymarket_order_book_snapshot(
                frame,
                market_id=self.market_id,
                contract_id=self.contract_id,
                expected_asset_id=self.exchange_asset_id,
                received_at=received_at,
            )
        else:
            if prior is None:
                raise _rejected("Polymarket price changes require a fresh book snapshot")
            if len(frame.price_changes) > _MAX_LEVELS:
                raise _rejected("Polymarket price change exceeds the supported depth")
            delta = map_polymarket_order_book_delta(
                frame,
                market_id=self.market_id,
                contract_id=self.contract_id,
                expected_asset_id=self.exchange_asset_id,
                received_at=received_at,
            )
            book = apply_order_book_delta(prior, delta)

        occurred = book.exchange_occurred_at
        if occurred is None:
            raise _rejected("Polymarket book lacks a usable exchange timestamp")
        if occurred - book.received_at > self.max_clock_skew:
            raise _rejected("Polymarket book is stamped too far ahead of the local clock")
        if prior is not None and (
            book.received_at < prior.received_at
            or (prior.exchange_occurred_at is not None and occurred < prior.exchange_occurred_at)
        ):
            raise _rejected("Polymarket book update is out of order")
        if len(book.bids) + len(book.asks) > _MAX_LEVELS or is_crossed(book):
            raise _rejected("Polymarket book is crossed or exceeds the supported depth")
        return book


def _rejected(message: str) -> AdapterProtocolError:
    return AdapterProtocolError(
        message,
        exchange="polymarket",
        endpoint_category=AdapterEndpointCategory.STREAM,
    )
