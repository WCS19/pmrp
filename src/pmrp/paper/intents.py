"""Convert an allowlisted paper signal into an intent for centralized risk."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from pmrp.clock import Clock
from pmrp.portfolio.carrying_cost import require_ledger_amount
from pmrp.schemas.enums import OrderType, Side, TimeInForce
from pmrp.schemas.events import OrderBookSnapshotEvent, SignalGeneratedEvent
from pmrp.schemas.identifiers import ContractId, IntentId, MarketId, OutcomeId, StrategyId
from pmrp.schemas.numeric import parse_decimal
from pmrp.schemas.orders import OrderIntent
from pmrp.schemas.serialization import canonical_sha256
from pmrp.schemas.strategy import SignalDirection
from pmrp.schemas.time import parse_utc_datetime
from pmrp.simulation.order_book import is_crossed


@dataclass(frozen=True, slots=True)
class PaperBuyIntentPolicy:
    """Select one buy-only paper instrument and a fixed per-intent size."""

    clock: Clock
    session_key: str
    exchange: str
    strategy_id: StrategyId
    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId
    signal_type: str
    quantity: Decimal

    def __post_init__(self) -> None:
        for value, max_length in (
            (self.session_key, 128),
            (self.exchange, 64),
            (self.signal_type, 128),
        ):
            if (
                type(value) is not str
                or not value
                or value.strip() != value
                or len(value) > max_length
            ):
                raise ValueError("invalid paper intent configuration text")
        for identifier, identifier_type in (
            (self.strategy_id, StrategyId),
            (self.market_id, MarketId),
            (self.contract_id, ContractId),
            (self.outcome_id, OutcomeId),
        ):
            if not isinstance(identifier, identifier_type):
                raise TypeError("paper intent configuration requires canonical identifiers")
        quantity = parse_decimal(self.quantity, field_name="paper intent quantity")
        if quantity <= 0:
            raise ValueError("paper intent quantity must be positive")
        require_ledger_amount(quantity, "paper intent quantity")
        object.__setattr__(self, "quantity", quantity)

    def build(
        self, generated: SignalGeneratedEvent, source: OrderBookSnapshotEvent
    ) -> OrderIntent | None:
        """Return an intent only for the signal's own eligible source book."""

        signal, book = generated.signal, source.snapshot
        now = parse_utc_datetime(self.clock.now())
        if (
            signal.strategy_id != self.strategy_id
            or signal.signal_type != self.signal_type
            or signal.direction is not SignalDirection.BUY
            or signal.market_id != self.market_id
            or signal.contract_id != self.contract_id
            or signal.outcome_id not in (None, self.outcome_id)
            or book.exchange != self.exchange
            or book.market_id != self.market_id
            or book.contract_id != self.contract_id
            or generated.envelope.causation_id != source.envelope.event_id
            or generated.envelope.correlation_id != signal.correlation_id
            or source.envelope.correlation_id != signal.correlation_id
            or generated.envelope.occurred_at != signal.valid_from
            or not book.is_valid
            or not book.asks
            or is_crossed(book)
            or not book.received_at <= signal.valid_from <= now
            or (signal.valid_until is not None and now >= signal.valid_until)
            or signal.fair_probability is None
            or book.asks[0].price >= signal.fair_probability
        ):
            return None

        price = book.asks[0].price
        require_ledger_amount(price, "paper intent limit price")
        terms = {
            "strategy_id": signal.strategy_id,
            "market_id": signal.market_id,
            "contract_id": self.contract_id,
            "outcome_id": self.outcome_id,
            "side": Side.BUY,
            "quantity": self.quantity,
            "limit_price": price,
            "order_type": OrderType.LIMIT,
            "time_in_force": TimeInForce.IOC,
            "created_at": signal.valid_from,
            "expires_at": signal.valid_until,
            "signal_ids": (signal.signal_id,),
            "correlation_id": signal.correlation_id,
        }
        digest = canonical_sha256(
            {
                "schema": "pmrp.paper.intent.v1",
                "session": self.session_key,
                "book_event_id": source.envelope.event_id,
                "terms": terms,
            }
        ).removeprefix("sha256:")
        return OrderIntent.model_validate(
            {
                **terms,
                "intent_id": IntentId(f"intent_paper_{digest[:32]}"),
                "idempotency_key": f"paper:{digest}",
            }
        )
