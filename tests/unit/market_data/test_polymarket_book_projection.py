"""Test the one-token public book projection and the contract it offers a caller."""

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
from pmrp.schemas.market_data import OrderBookSnapshot

pytestmark = pytest.mark.unit
NOW = datetime(2026, 7, 1, tzinfo=UTC)
LATER = NOW + timedelta(seconds=1)
PROJECT = PolymarketBookProjection(
    "market-1", "101", MarketId("mkt_public"), ContractId("ctr_public")
)
SIBLING = PolymarketBookProjection(
    "market-1", "102", MarketId("mkt_public"), ContractId("ctr_sibling")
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


def _delta(
    timestamp: str = "2026-07-01T00:00:01Z", *, changes: list[dict[str, str]] | None = None
) -> PolymarketRawPriceChangeMessage:
    return PolymarketRawPriceChangeMessage.from_exchange_payload(
        {
            "event_type": "price_change",
            "market": "market-1",
            "timestamp": timestamp,
            "price_changes": changes
            if changes is not None
            else [
                {"asset_id": "101", "side": "SELL", "price": "0.5", "size": "4"},
                {"asset_id": "102", "side": "SELL", "price": "0.6", "size": "9"},
            ],
        }
    )


def _first_book(received_at: datetime = NOW) -> OrderBookSnapshot:
    return PROJECT.project(_snapshot(), received_at=received_at, prior=None)


def test_snapshot_then_delta_updates_only_the_selected_token() -> None:
    first = _first_book()
    result = PROJECT.project(_delta(), received_at=LATER, prior=first)
    assert result.bids == first.bids
    assert tuple((level.price, level.quantity) for level in result.asks) == (
        (Decimal("0.5"), Decimal(4)),
    )
    assert result.exchange_occurred_at == LATER
    assert result.is_valid is True


def test_a_frame_about_only_the_sibling_token_leaves_the_book_untouched() -> None:
    # A binary market mirrors both tokens on one channel, so this frame is routine.
    first = _first_book()
    sibling_only = _delta(
        changes=[{"asset_id": "102", "side": "SELL", "price": "0.6", "size": "9"}]
    )
    assert PROJECT.project(sibling_only, received_at=LATER, prior=first) is first


def test_a_resubscription_snapshot_stamped_behind_the_last_delta_is_accepted() -> None:
    # Polymarket stamps book and price_change frames independently, so a fresh snapshot
    # is authoritative even when its timestamp trails the last delta applied.
    first = _first_book()
    moved = PROJECT.project(_delta("2026-07-01T00:00:05Z"), received_at=LATER, prior=first)
    resubscribed = PROJECT.project(
        _snapshot(timestamp="2026-07-01T00:00:03Z"),
        received_at=NOW + timedelta(seconds=10),
        prior=moved,
    )
    assert resubscribed.exchange_occurred_at == NOW + timedelta(seconds=3)
    assert resubscribed.is_valid is True


def test_two_frames_stamped_in_the_same_instant_both_apply() -> None:
    first = _first_book()
    same_instant = PROJECT.project(_delta("2026-07-01T00:00:00Z"), received_at=LATER, prior=first)
    assert same_instant.exchange_occurred_at == NOW


def test_a_delta_that_reverses_either_clock_is_out_of_order() -> None:
    first = _first_book(received_at=LATER)
    with pytest.raises(AdapterProtocolError) as reversed_exchange:
        PROJECT.project(_delta("2026-06-30T23:59:59Z"), received_at=LATER, prior=first)
    assert reversed_exchange.value.exchange_error_code == "polymarket_book_out_of_order"
    with pytest.raises(AdapterProtocolError) as reversed_local:
        PROJECT.project(_delta(), received_at=NOW, prior=first)
    assert reversed_local.value.exchange_error_code == "polymarket_book_out_of_order"


def test_a_crossed_book_is_carried_with_a_quality_flag_instead_of_being_dropped() -> None:
    # docs/03_SCHEMAS.md 23: crossed books require an explicit quality flag. Refusing the
    # frame would strand the caller on a stale book with no sequence to reveal the gap.
    crossed = PROJECT.project(
        _snapshot(bids=[{"price": "0.6", "size": "1"}]), received_at=NOW, prior=None
    )
    assert crossed.is_valid is False
    assert crossed.bids[0].price == Decimal("0.6")


def test_a_locked_book_is_a_valid_book() -> None:
    locked = PROJECT.project(
        _snapshot(bids=[{"price": "0.5", "size": "1"}]), received_at=NOW, prior=None
    )
    assert locked.is_valid is True


def test_a_delta_cannot_build_on_a_book_the_caller_must_rebuild() -> None:
    crossed = PROJECT.project(
        _snapshot(bids=[{"price": "0.6", "size": "1"}]), received_at=NOW, prior=None
    )
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(_delta(), received_at=LATER, prior=crossed)
    assert failure.value.exchange_error_code == "polymarket_book_snapshot_required"


def test_a_book_from_another_contract_is_refused_in_this_taxonomy() -> None:
    # The caller owns the book, so a mis-keyed one must surface as an adapter error
    # rather than leaking a SimulationInputError from the book helpers.
    other = SIBLING.project(_snapshot(asset_id="102"), received_at=NOW, prior=None)
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(_delta(), received_at=LATER, prior=other)
    assert failure.value.exchange_error_code == "polymarket_book_contract_mismatch"


def test_a_delta_that_cannot_apply_to_its_book_is_refused_in_this_taxonomy() -> None:
    first = _first_book()
    sequenced = first.model_copy(update={"sequence": 7})
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(_delta(), received_at=LATER, prior=sequenced)
    assert failure.value.exchange_error_code == "polymarket_book_delta_rejected"


def test_the_default_skew_allowance_is_pinned_at_five_seconds() -> None:
    assert PROJECT.project(_snapshot(), received_at=NOW - timedelta(seconds=5), prior=None)
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(
            _snapshot(), received_at=NOW - timedelta(seconds=5, microseconds=1), prior=None
        )
    assert failure.value.exchange_error_code == "polymarket_book_timestamp_ahead"


def test_a_zero_allowance_admits_only_a_frame_stamped_no_later_than_receipt() -> None:
    strict = PolymarketBookProjection(
        "market-1",
        "101",
        MarketId("mkt_public"),
        ContractId("ctr_public"),
        max_clock_skew=timedelta(0),
    )
    assert strict.project(_snapshot(), received_at=NOW, prior=None).exchange_occurred_at == NOW
    with pytest.raises(AdapterProtocolError, match="too far ahead"):
        strict.project(_snapshot(), received_at=NOW - timedelta(microseconds=1), prior=None)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"market": "other"}, "polymarket_book_market_mismatch"),
        ({"timestamp": None}, "polymarket_book_timestamp_missing"),
    ],
)
def test_projection_rejects_unusable_snapshots(changes: dict[str, object], code: str) -> None:
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(_snapshot(**changes), received_at=NOW, prior=None)
    assert failure.value.exchange_error_code == code


def test_a_snapshot_for_another_token_is_refused_by_the_mapper() -> None:
    with pytest.raises(AdapterProtocolError, match="asset id does not match"):
        PROJECT.project(_snapshot(asset_id="102"), received_at=NOW, prior=None)


def test_a_price_change_without_a_book_is_refused() -> None:
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(_delta(), received_at=NOW, prior=None)
    assert failure.value.exchange_error_code == "polymarket_book_snapshot_required"


def test_an_oversized_snapshot_is_refused_before_mapping() -> None:
    oversized = _snapshot(
        bids=[{"price": f"0.{index:04d}", "size": "1"} for index in range(1025)],
        asks=[],
    )
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(oversized, received_at=NOW, prior=None)
    assert failure.value.exchange_error_code == "polymarket_book_depth_exceeded"


def test_an_oversized_price_change_batch_is_refused_before_mapping() -> None:
    first = _first_book()
    oversized = _delta(
        changes=[
            {"asset_id": "101", "side": "SELL", "price": "0.5", "size": str(index + 1)}
            for index in range(4097)
        ]
    )
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(oversized, received_at=LATER, prior=first)
    assert failure.value.exchange_error_code == "polymarket_book_batch_exceeded"


@pytest.mark.parametrize(
    ("kwargs", "error", "reason"),
    [
        ({"exchange_asset_id": ""}, ValueError, "requires exchange identifiers"),
        ({"exchange_market_id": " market-1"}, ValueError, "requires exchange identifiers"),
        ({"exchange_asset_id": "1" * 257}, ValueError, "requires exchange identifiers"),
        ({"max_clock_skew": timedelta(seconds=61)}, ValueError, "0 to 60 seconds"),
        ({"max_clock_skew": timedelta(seconds=-1)}, ValueError, "0 to 60 seconds"),
        ({"max_clock_skew": 5}, TypeError, "must be a timedelta"),
    ],
)
def test_projection_rejects_an_unusable_configuration(
    kwargs: dict[str, object], error: type[Exception], reason: str
) -> None:
    settings: dict[str, object] = {
        "exchange_market_id": "market-1",
        "exchange_asset_id": "101",
        "market_id": MarketId("mkt_public"),
        "contract_id": ContractId("ctr_public"),
        **kwargs,
    }
    with pytest.raises(error, match=reason):
        PolymarketBookProjection(**settings)  # type: ignore[arg-type]


def test_a_delta_that_grows_the_book_past_the_supported_depth_is_refused() -> None:
    first = _first_book()
    deepening = _delta(
        changes=[
            {"asset_id": "101", "side": "SELL", "price": f"0.{index + 1000:04d}", "size": "1"}
            for index in range(1100)
        ]
    )
    with pytest.raises(AdapterProtocolError) as failure:
        PROJECT.project(deepening, received_at=LATER, prior=first)
    assert failure.value.exchange_error_code == "polymarket_book_depth_exceeded"


def test_a_snapshot_cannot_rewind_the_receipt_clock() -> None:
    # A snapshot is authoritative in exchange time but still cannot arrive before the
    # book it replaces; without this the archive could replay a stale book over a newer one.
    first = _first_book(received_at=LATER)
    with pytest.raises(AdapterProtocolError) as failure:
        # The exchange stamp moves forward; only the receipt clock rewinds.
        PROJECT.project(_snapshot(timestamp="2026-07-01T00:00:02Z"), received_at=NOW, prior=first)
    assert failure.value.exchange_error_code == "polymarket_book_out_of_order"
