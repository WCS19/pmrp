"""Audit successful legacy position basis promotion in the same transaction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from pmrp.portfolio.errors import PortfolioProjectionError
from pmrp.portfolio.events import PortfolioEventFactory
from pmrp.portfolio.journal import derive_fill_journal_entry_id_from_fill_id
from pmrp.portfolio.position_backfill import (
    POSITION_BACKFILL_MAX_POSTINGS,
    LegacyFillPosting,
    VerifiedPositionBackfill,
    verify_legacy_position_basis,
)
from pmrp.portfolio.workflow import PortfolioEventStore, PortfolioEventUnitOfWork
from pmrp.schemas.events import PositionChangedEvent, PositionChangedEventV2
from pmrp.schemas.identifiers import CorrelationId, EventId, FillId, PositionId
from pmrp.schemas.orders import Fill
from pmrp.schemas.portfolio import AccountingJournalEntry, Position, PositionV2


class _BackfillPositionStore(Protocol):
    async def get_for_update(self, position_id: PositionId) -> Position | PositionV2 | None: ...

    async def promote_verified_basis(
        self, position: PositionV2, *, expected_version: int
    ) -> None: ...


class _BackfillEvidenceStore(PortfolioEventStore, Protocol):
    async def get_position_change(
        self, event_id: EventId
    ) -> PositionChangedEvent | PositionChangedEventV2 | None: ...


class _BackfillJournalStore(Protocol):
    async def get(self, journal_entry_id: str) -> AccountingJournalEntry | None: ...


class OriginalFillEvidence(Protocol):
    """Trusted replay evidence retaining exact fills before ledger-scale storage."""

    def get_original_fill(self, fill_id: FillId, *, source_event_id: EventId) -> Fill | None:
        """Return an already-loaded immutable fill linked to the accounting source."""
        ...


class PositionBackfillUnitOfWork(PortfolioEventUnitOfWork, Protocol):
    @property
    def positions(self) -> _BackfillPositionStore: ...

    @property
    def canonical_events(self) -> _BackfillEvidenceStore: ...

    @property
    def journal_entries(self) -> _BackfillJournalStore: ...


@dataclass(frozen=True, slots=True)
class PositionBackfillResult:
    """Committed holding and the audit event identifying its historical evidence."""

    backfill: VerifiedPositionBackfill
    publication_event_id: EventId


@dataclass(frozen=True, slots=True)
class PositionBackfillWorkflow:
    """Promote a locked legacy position only when immutable posting evidence reconciles."""

    unit_of_work_factory: Callable[[], PositionBackfillUnitOfWork]
    event_factory: PortfolioEventFactory
    original_fills: OriginalFillEvidence

    async def apply(
        self,
        *,
        position_id: PositionId,
        legacy_event_ids: tuple[EventId, ...],
        source_event_id: EventId,
        correlation_id: CorrelationId | None = None,
    ) -> PositionBackfillResult:
        """Verify immutable fill evidence and publish its audit digest with the promotion."""

        if not legacy_event_ids or len(legacy_event_ids) > POSITION_BACKFILL_MAX_POSTINGS:
            raise PortfolioProjectionError(
                "legacy position evidence is missing or exceeds the lookup limit"
            )
        if len(set(legacy_event_ids)) != len(legacy_event_ids):
            raise PortfolioProjectionError("legacy position evidence repeats an event ID")
        async with self.unit_of_work_factory() as unit:
            legacy = await unit.positions.get_for_update(position_id)
            if not isinstance(legacy, Position):
                raise PortfolioProjectionError(
                    "basis backfill requires an existing legacy position"
                )
            if len(legacy_event_ids) != legacy.aggregate_version:
                raise PortfolioProjectionError(
                    "legacy position history does not cover every version"
                )
            postings = []
            for event_id in legacy_event_ids:
                event = await unit.canonical_events.get_position_change(event_id)
                if not isinstance(event, PositionChangedEvent) or event.source_fill_id is None:
                    raise PortfolioProjectionError("legacy fill position event is unavailable")
                journal = await unit.journal_entries.get(
                    derive_fill_journal_entry_id_from_fill_id(event.source_fill_id)
                )
                if journal is None:
                    raise PortfolioProjectionError("legacy fill accounting journal is unavailable")
                original_fill = self.original_fills.get_original_fill(
                    event.source_fill_id, source_event_id=journal.source_event_id
                )
                if original_fill is None:
                    raise PortfolioProjectionError(
                        "original unrounded fill evidence is unavailable"
                    )
                postings.append(LegacyFillPosting(event, journal, original_fill))
            backfill = verify_legacy_position_basis(legacy, tuple(postings))
            await unit.positions.promote_verified_basis(
                backfill.position, expected_version=legacy.aggregate_version
            )
            publication = self.event_factory.build_position_changed_event_v2(
                current_position=backfill.position,
                causation_id=source_event_id,
                correlation_id=correlation_id,
                attributes={
                    "basis_verification": "pmrp.legacy_position_basis.v1",
                    "basis_evidence_sha256": backfill.evidence_sha256,
                    "legacy_position_event_id": backfill.last_legacy_event_id,
                    "legacy_position_event_ids": legacy_event_ids,
                    "legacy_posting_count": backfill.posting_count,
                },
            )
            await unit.canonical_events.add_events((publication,))
            await unit.outbox_messages.add_events((publication,))
            await unit.commit()
            return PositionBackfillResult(backfill, publication.envelope.event_id)
