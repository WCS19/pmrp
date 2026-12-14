"""Test the one-token public book projection and resubscription fence."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from pmrp.adapters.base.errors import AdapterProtocolError
from pmrp.adapters.polymarket.raw_models import (
    PolymarketRawOrderBookSnapshot,
    PolymarketRawPriceChangeMessage,
)
from pmrp.market_data.polymarket_book import PolymarketBookProjection
from pmrp.schemas.identifiers import ContractId, MarketId

pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 1, tzinfo=UTC)
PROJECT = PolymarketBookProjection(
    "market-1", "101", MarketId("mkt_public"), ContractId("ctr_public")
)


def _snapshot(**changes: object) -> PolymarketRawOrderBookSnapshot:
    return PolymarketRawOrderBookSnapshot.from_exchange_payload(
        {
            "event_type": "book",
            "market": "market-1",
            "asset_id": "101",
            "timestamp": "2026-07-01T00:00:00Z",
            "bids": [{"price": "0.4", "size": "2"}],
            "asks": [{"price": "0.5", "size": "3"}],
            **changes,
        }
    )


def _delta(timestamp: str = "2026-07-01T00:00:01Z") -> PolymarketRawPriceChangeMessage:
    return PolymarketRawPriceChangeMessage.from_exchange_payload(
        {
            "event_type": "price_change",
            "market": "market-1",
            "timestamp": timestamp,
            "price_changes": [
                {"asset_id": "101", "side": "SELL", "price": "0.5", "size": "4"},
                {"asset_id": "102", "side": "SELL", "price": "0.6", "size": "9"},
            ],
        }
    )


def test_snapshot_then_delta_updates_only_the_selected_token() -> None:
    first = PROJECT.project(_snapshot(), received_at=NOW, prior=None)
    result = PROJECT.project(_delta(), received_at=NOW + timedelta(seconds=1), prior=first)
    assert result.bids == first.bids
    assert tuple((level.price, level.quantity) for level in result.asks) == (
        (Decimal("0.5"), Decimal(4)),
    )
    assert result.exchange_occurred_at == NOW + timedelta(seconds=1)


def test_projection_rejects_delta_without_snapshot_or_with_reversed_time() -> None:
    with pytest.raises(AdapterProtocolError, match="require a fresh book snapshot"):
        PROJECT.project(_delta(), received_at=NOW, prior=None)
    first = PROJECT.project(_snapshot(), received_at=NOW, prior=None)
    with pytest.raises(AdapterProtocolError, match="out of order"):
        PROJECT.project(_delta("2026-06-30T23:59:59Z"), received_at=NOW, prior=first)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"market": "other"}, "subscribed market"),
        ({"asset_id": "102"}, "asset id does not match"),
        ({"timestamp": None}, "usable exchange timestamp"),
        ({"bids": [{"price": "0.5", "size": "1"}]}, "book is crossed"),
    ],
)
def test_projection_rejects_unusable_snapshots(changes: dict[str, object], reason: str) -> None:
    with pytest.raises(AdapterProtocolError, match=reason):
        PROJECT.project(_snapshot(**changes), received_at=NOW, prior=None)


def test_ordinary_exchange_clock_drift_does_not_break_the_feed() -> None:
    # The frame is stamped one second ahead of the local clock at receipt.
    book = PROJECT.project(_snapshot(), received_at=NOW - timedelta(seconds=1), prior=None)
    assert book.exchange_occurred_at == NOW


def test_a_timestamp_beyond_the_skew_allowance_is_rejected() -> None:
    with pytest.raises(AdapterProtocolError, match="too far ahead"):
        PROJECT.project(_snapshot(), received_at=NOW - timedelta(seconds=6), prior=None)
    strict = PolymarketBookProjection(
        "market-1",
        "101",
        MarketId("mkt_public"),
        ContractId("ctr_public"),
        max_clock_skew=timedelta(0),
    )
    with pytest.raises(AdapterProtocolError, match="too far ahead"):
        strict.project(_snapshot(), received_at=NOW - timedelta(seconds=1), prior=None)
    assert strict.project(_snapshot(), received_at=NOW, prior=None).exchange_occurred_at == NOW


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"exchange_asset_id": ""}, "requires exchange identifiers"),
        ({"exchange_market_id": ""}, "requires exchange identifiers"),
        ({"max_clock_skew": timedelta(seconds=61)}, "0 to 60 seconds"),
        ({"max_clock_skew": timedelta(seconds=-1)}, "0 to 60 seconds"),
    ],
)
def test_projection_rejects_an_unusable_configuration(
    kwargs: dict[str, object], reason: str
) -> None:
    settings: dict[str, object] = {
        "exchange_market_id": "market-1",
        "exchange_asset_id": "101",
        "market_id": MarketId("mkt_public"),
        "contract_id": ContractId("ctr_public"),
        **kwargs,
    }
    with pytest.raises(ValueError, match=reason):
        PolymarketBookProjection(**settings)  # type: ignore[arg-type]


def test_an_oversized_price_change_batch_is_rejected_before_mapping() -> None:
    first = PROJECT.project(_snapshot(), received_at=NOW, prior=None)
    oversized = PolymarketRawPriceChangeMessage.from_exchange_payload(
        {
            "event_type": "price_change",
            "market": "market-1",
            "timestamp": "2026-07-01T00:00:01Z",
            "price_changes": [
                {"asset_id": "101", "side": "SELL", "price": "0.5", "size": str(index + 1)}
                for index in range(1025)
            ],
        }
    )
    with pytest.raises(AdapterProtocolError, match="exceeds the supported depth"):
        PROJECT.project(oversized, received_at=NOW + timedelta(seconds=1), prior=first)
