"""Project a scoped Polymarket book from a fresh snapshot and ordered deltas."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from pmrp.adapters.base.errors import AdapterEndpointCategory, AdapterProtocolError
from pmrp.adapters.polymarket.mapper import (
    map_polymarket_order_book_delta,
    map_polymarket_order_book_snapshot,
)
from pmrp.adapters.polymarket.raw_models import (
    PolymarketRawOrderBookSnapshot,
    PolymarketRawPriceChangeMessage,
)
from pmrp.schemas.enums import ExchangeName
from pmrp.schemas.identifiers import ContractId, MarketId
from pmrp.schemas.market_data import OrderBookSnapshot
from pmrp.simulation.errors import SimulationInputError
from pmrp.simulation.order_book import apply_order_book_delta, spread

_EXCHANGE = ExchangeName.POLYMARKET.value
_SCOPE = AdapterEndpointCategory.STREAM
_MAX_BOOK_LEVELS = 1024
# One frame can carry a change for every level of every token in the market.
_MAX_PRICE_CHANGES = 4 * _MAX_BOOK_LEVELS
# Matches the cap the raw models and the mapper enforce, so a configured identifier
# cannot pass here and then fail inside the mapper as a bare ValueError.
_MAX_IDENTIFIER_LENGTH = 256
_MAX_ALLOWED_CLOCK_SKEW = timedelta(seconds=60)
_DEFAULT_CLOCK_SKEW = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class PolymarketBookProjection:
    """Translate one exchange market/token pair to one canonical instrument.

    The projection holds no book. A caller passes the book it last accepted as
    ``prior``, so losing the stream means dropping that book and waiting for a
    fresh snapshot rather than applying deltas across a gap.

    A rejection always means the caller's book is unusable: drop it, resubscribe,
    and call again with ``prior=None``. Freshness is the caller's concern — only
    the future direction of ``exchange_occurred_at`` is bounded here, so a frame
    replayed from the archive projects exactly as it did when it was captured.
    """

    exchange_market_id: str
    exchange_asset_id: str
    market_id: MarketId
    contract_id: ContractId
    # Polymarket stamps frames with its own clock, so a frame can legitimately arrive
    # stamped slightly ahead of ours. Tolerate that much drift and reject the rest,
    # rather than treating every frame as a protocol breach on a drifting clock.
    max_clock_skew: timedelta = _DEFAULT_CLOCK_SKEW

    def __post_init__(self) -> None:
        for field_name in ("exchange_market_id", "exchange_asset_id"):
            value = getattr(self, field_name)
            if (
                type(value) is not str
                or not value
                or value.strip() != value
                or len(value) > _MAX_IDENTIFIER_LENGTH
            ):
                raise ValueError("Polymarket book projection requires exchange identifiers")
        if type(self.max_clock_skew) is not timedelta:
            raise TypeError("Polymarket book projection clock skew must be a timedelta")
        if not timedelta(0) <= self.max_clock_skew <= _MAX_ALLOWED_CLOCK_SKEW:
            raise ValueError("Polymarket book projection clock skew must be 0 to 60 seconds")

    def project(
        self,
        frame: PolymarketRawOrderBookSnapshot | PolymarketRawPriceChangeMessage,
        *,
        received_at: datetime,
        prior: OrderBookSnapshot | None,
    ) -> OrderBookSnapshot:
        """Apply one frame to the caller's book and return the book that replaces it.

        A frame carrying no change for the subscribed token returns ``prior``
        unchanged. A crossed book is returned flagged invalid rather than refused,
        because dropping it would strand the caller on a book the exchange has
        moved past with no sequence to reveal the gap.
        """

        if frame.market != self.exchange_market_id:
            raise _rejected(
                "Polymarket frame does not match the subscribed market",
                "polymarket_book_market_mismatch",
            )

        if isinstance(frame, PolymarketRawOrderBookSnapshot):
            is_snapshot = True
            book = self._map_snapshot(frame, received_at=received_at)
        else:
            is_snapshot = False
            book = self._apply_price_change(frame, received_at=received_at, prior=prior)
            if book is prior:
                return book

        self._require_usable_timestamps(book, prior=prior, is_snapshot=is_snapshot)
        if len(book.bids) + len(book.asks) > _MAX_BOOK_LEVELS:
            raise _rejected(
                "Polymarket book exceeds the supported depth",
                "polymarket_book_depth_exceeded",
            )
        current_spread = spread(book)
        if current_spread is not None and current_spread < Decimal(0):
            # docs/03_SCHEMAS.md 23: a crossed book is carried with a quality flag, and
            # docs/01_ARCHITECTURE.md 14.5 keeps strategies away from an invalid book.
            # A locked book (zero spread) is a legal book and stays valid.
            return book.model_copy(update={"is_valid": False})
        return book

    def _map_snapshot(
        self, frame: PolymarketRawOrderBookSnapshot, *, received_at: datetime
    ) -> OrderBookSnapshot:
        if len(frame.bids) + len(frame.asks) > _MAX_BOOK_LEVELS:
            raise _rejected(
                "Polymarket snapshot exceeds the supported depth",
                "polymarket_book_depth_exceeded",
            )
        return map_polymarket_order_book_snapshot(
            frame,
            market_id=self.market_id,
            contract_id=self.contract_id,
            expected_asset_id=self.exchange_asset_id,
            received_at=received_at,
        )

    def _apply_price_change(
        self,
        frame: PolymarketRawPriceChangeMessage,
        *,
        received_at: datetime,
        prior: OrderBookSnapshot | None,
    ) -> OrderBookSnapshot:
        if prior is None:
            raise _rejected(
                "Polymarket price changes require a fresh book snapshot",
                "polymarket_book_snapshot_required",
            )
        self._require_matching_book(prior)
        if len(frame.price_changes) > _MAX_PRICE_CHANGES:
            raise _rejected(
                "Polymarket price change exceeds the supported batch size",
                "polymarket_book_batch_exceeded",
            )
        if all(change.asset_id != self.exchange_asset_id for change in frame.price_changes):
            # A binary market mirrors both tokens on one channel; a frame about the
            # sibling token says nothing about this book and changes nothing in it.
            return prior
        delta = map_polymarket_order_book_delta(
            frame,
            market_id=self.market_id,
            contract_id=self.contract_id,
            expected_asset_id=self.exchange_asset_id,
            received_at=received_at,
        )
        try:
            return apply_order_book_delta(prior, delta)
        except SimulationInputError as exc:
            # The caller owns the book, so an unusable one is an input error to report
            # in this module's taxonomy, not a simulation failure to leak upward.
            raise _rejected(
                "Polymarket price change cannot apply to the supplied book",
                "polymarket_book_delta_rejected",
            ) from exc

    def _require_matching_book(self, prior: OrderBookSnapshot) -> None:
        if (
            prior.market_id != self.market_id
            or prior.contract_id != self.contract_id
            or prior.exchange != _EXCHANGE
        ):
            raise _rejected(
                "Polymarket book does not belong to the projected contract",
                "polymarket_book_contract_mismatch",
            )
        if not prior.is_valid:
            raise _rejected(
                "Polymarket price changes require a fresh book snapshot",
                "polymarket_book_snapshot_required",
            )

    def _require_usable_timestamps(
        self,
        book: OrderBookSnapshot,
        *,
        prior: OrderBookSnapshot | None,
        is_snapshot: bool,
    ) -> None:
        occurred = book.exchange_occurred_at
        if occurred is None:
            raise _rejected(
                "Polymarket book lacks a usable exchange timestamp",
                "polymarket_book_timestamp_missing",
            )
        if occurred - book.received_at > self.max_clock_skew:
            raise _rejected(
                "Polymarket book is stamped too far ahead of the local clock",
                "polymarket_book_timestamp_ahead",
            )
        if prior is None:
            return
        if book.received_at < prior.received_at:
            raise _rejected(
                "Polymarket book update is out of order",
                "polymarket_book_out_of_order",
            )
        # A snapshot is authoritative and replaces the book outright. Polymarket stamps
        # book and price_change frames independently, so a resubscription snapshot can
        # carry an older exchange timestamp than the last delta; only a delta, which
        # builds on the book it is given, must follow that book in exchange time.
        if is_snapshot:
            return
        prior_occurred = prior.exchange_occurred_at
        if prior_occurred is not None and occurred < prior_occurred:
            raise _rejected(
                "Polymarket book update is out of order",
                "polymarket_book_out_of_order",
            )


def _rejected(message: str, exchange_error_code: str) -> AdapterProtocolError:
    return AdapterProtocolError(
        message,
        exchange=_EXCHANGE,
        endpoint_category=_SCOPE,
        exchange_error_code=exchange_error_code,
    )
