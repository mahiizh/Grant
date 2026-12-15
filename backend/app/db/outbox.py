import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import OutboxEventRecord


class OutboxEventType(StrEnum):
    DOCUMENT_INGESTED = "DOCUMENT_INGESTED"
    DOCUMENT_DELETED = "DOCUMENT_DELETED"
    CHUNK_UPSERTED = "CHUNK_UPSERTED"
    CHAT_GRAPH_UPSERTED = "CHAT_GRAPH_UPSERTED"
    CHAT_GRAPH_DELETED = "CHAT_GRAPH_DELETED"
    QUERY_ANSWER_UPSERTED = "QUERY_ANSWER_UPSERTED"
    CACHE_INVALIDATED = "CACHE_INVALIDATED"


class OutboxStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class OutboxService:
    """Manages transactional staging, retrieval, and state transitions for outbox events."""

    @staticmethod
    def stage_event(
        session: AsyncSession,
        event_type: OutboxEventType | str,
        aggregate_type: str,
        aggregate_id: str,
        payload: dict[str, Any],
        max_retries: int = 3,
        now: datetime | None = None,
    ) -> OutboxEventRecord:
        """Stage an outbox event within the caller's active database transaction."""
        type_str = event_type.value if isinstance(event_type, OutboxEventType) else str(event_type)

        created_at = now or datetime.now(UTC)
        event = OutboxEventRecord(
            event_id=f"evt_{uuid.uuid4().hex[:16]}",
            event_type=type_str,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            payload=payload,
            status=OutboxStatus.PENDING.value,
            retry_count=0,
            max_retries=max_retries,
            available_at=created_at,
            created_at=created_at,
        )
        session.add(event)
        return event

    @staticmethod
    async def fetch_pending_events(
        session: AsyncSession,
        limit: int = 50,
    ) -> list[OutboxEventRecord]:
        """Fetch pending or retryable failed events ordered by creation time."""
        stmt = (
            select(OutboxEventRecord)
            .where(
                (OutboxEventRecord.status == OutboxStatus.PENDING.value)
                | (
                    (OutboxEventRecord.status == OutboxStatus.FAILED.value)
                    & (OutboxEventRecord.retry_count < OutboxEventRecord.max_retries)
                )
            )
            .order_by(OutboxEventRecord.created_at.asc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def claim_pending_events(
        session: AsyncSession,
        limit: int = 50,
        *,
        worker_id: str,
        now: datetime | None = None,
        lease_seconds: int = 60,
    ) -> list[OutboxEventRecord]:
        """Atomically claim due events for one worker using a leased lock.

        ``FOR UPDATE SKIP LOCKED`` lets several workers drain the same outbox
        without processing an event twice. A PROCESSING lease older than
        ``lease_seconds`` is reclaimable after a worker crash.
        """
        current = now or datetime.now(UTC)
        stale_before = current - timedelta(seconds=lease_seconds)
        due = or_(
            OutboxEventRecord.available_at.is_(None),
            OutboxEventRecord.available_at <= current,
        )
        stmt = (
            select(OutboxEventRecord)
            .where(
                or_(
                    (OutboxEventRecord.status == OutboxStatus.PENDING.value) & due,
                    (OutboxEventRecord.status == OutboxStatus.FAILED.value)
                    & (OutboxEventRecord.retry_count < OutboxEventRecord.max_retries)
                    & due,
                    (OutboxEventRecord.status == OutboxStatus.PROCESSING.value)
                    & or_(
                        OutboxEventRecord.locked_at.is_(None),
                        OutboxEventRecord.locked_at < stale_before,
                    ),
                )
            )
            .order_by(OutboxEventRecord.created_at.asc())
            .with_for_update(skip_locked=True)
        )
        eligible = list((await session.execute(stmt)).scalars().all())

        # Keep only the newest event per natural key. Older duplicates are
        # closed here so another worker cannot claim them later.
        newest_by_key: dict[tuple[str, str, str], OutboxEventRecord] = {}
        for event in eligible:
            key = (event.event_type, event.aggregate_type, event.aggregate_id)
            superseded = newest_by_key.get(key)
            if superseded is not None:
                superseded.status = OutboxStatus.PROCESSED.value
                superseded.processed_at = current
                superseded.last_error = "deduplicated before claim"
                superseded.locked_by = None
                superseded.locked_at = None
            newest_by_key[key] = event

        selected = list(newest_by_key.values())[:limit]
        for event in selected:
            event.status = OutboxStatus.PROCESSING.value
            event.locked_by = worker_id
            event.locked_at = current
        if selected or len(newest_by_key) < len(eligible):
            await session.flush()
        return selected

    @staticmethod
    async def mark_processed(
        session: AsyncSession,
        event_id: str,
    ) -> OutboxEventRecord | None:
        """Mark an outbox event as successfully processed by downstream indexers."""
        stmt = select(OutboxEventRecord).where(OutboxEventRecord.event_id == event_id)
        result = await session.execute(stmt)
        event = result.scalar_one_or_none()
        if event is None:
            return None

        event.status = OutboxStatus.PROCESSED.value
        event.processed_at = datetime.now(UTC)
        event.locked_by = None
        event.locked_at = None
        return event

    @staticmethod
    async def mark_dead_letter(
        session: AsyncSession,
        event_id: str,
        error_message: str,
    ) -> OutboxEventRecord | None:
        """Immediately move an unprocessable or retired event to DEAD_LETTER."""
        stmt = select(OutboxEventRecord).where(OutboxEventRecord.event_id == event_id)
        result = await session.execute(stmt)
        event = result.scalar_one_or_none()
        if event is None:
            return None

        event.status = OutboxStatus.DEAD_LETTER.value
        event.last_error = error_message
        event.available_at = None
        event.locked_by = None
        event.locked_at = None
        return event

    @staticmethod
    async def mark_failed(
        session: AsyncSession,
        event_id: str,
        error_message: str,
        *,
        now: datetime | None = None,
        backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
    ) -> OutboxEventRecord | None:
        """Record a failure and schedule exponential retry before the DLQ."""
        stmt = select(OutboxEventRecord).where(OutboxEventRecord.event_id == event_id)
        result = await session.execute(stmt)
        event = result.scalar_one_or_none()
        if event is None:
            return None

        current = now or datetime.now(UTC)
        event.retry_count += 1
        event.last_error = error_message
        event.locked_by = None
        event.locked_at = None

        if event.retry_count >= event.max_retries:
            event.status = OutboxStatus.DEAD_LETTER.value
            event.available_at = None
        else:
            event.status = OutboxStatus.FAILED.value
            delay = min(
                max_backoff_seconds,
                backoff_seconds * (2 ** max(0, event.retry_count - 1)),
            )
            event.available_at = current + timedelta(seconds=delay)

        return event

    @staticmethod
    async def retry_dead_letter_event(
        session: AsyncSession,
        event_id: str,
        *,
        now: datetime | None = None,
    ) -> OutboxEventRecord | None:
        """Operator-driven DLQ requeue; other statuses are left untouched."""
        stmt = select(OutboxEventRecord).where(OutboxEventRecord.event_id == event_id)
        result = await session.execute(stmt)
        event = result.scalar_one_or_none()
        if event is None or event.status != OutboxStatus.DEAD_LETTER.value:
            return None

        current = now or datetime.now(UTC)
        event.status = OutboxStatus.PENDING.value
        event.retry_count = 0
        event.last_error = None
        event.available_at = current
        event.locked_by = None
        event.locked_at = None
        return event

    @staticmethod
    async def get_dead_letter_events(
        session: AsyncSession,
        limit: int = 50,
    ) -> list[OutboxEventRecord]:
        """Query dead-letter events for monitoring and alerting (Action item: INC-2026-04)."""
        stmt = (
            select(OutboxEventRecord)
            .where(OutboxEventRecord.status == OutboxStatus.DEAD_LETTER.value)
            .order_by(OutboxEventRecord.created_at.desc())
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def reconcile(
        session: AsyncSession,
        processed_retention_days: int = 7,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Keep the outbox bounded and idempotent.

        * Delete ``PROCESSED`` events older than the retention window so the
          table does not grow without bound.
        * Compact duplicate ``PENDING`` events for the same
          ``(event_type, aggregate_type, aggregate_id)`` to the newest one, so a
          retried or repeated ingest does not queue the same index mutation
          twice.
        """
        current = now or datetime.now(UTC)
        cutoff = current - timedelta(days=processed_retention_days)

        processed_stmt = select(OutboxEventRecord).where(
            OutboxEventRecord.status == OutboxStatus.PROCESSED.value,
            OutboxEventRecord.processed_at.is_not(None),
            OutboxEventRecord.processed_at < cutoff,
        )
        processed_events = list((await session.execute(processed_stmt)).scalars().all())
        for event in processed_events:
            await session.delete(event)

        pending_stmt = (
            select(OutboxEventRecord)
            .where(
                OutboxEventRecord.status.in_(
                    [OutboxStatus.PENDING.value, OutboxStatus.FAILED.value]
                )
            )
            .order_by(OutboxEventRecord.created_at.asc())
        )
        pending_events = list((await session.execute(pending_stmt)).scalars().all())

        seen: dict[tuple[str, str, str], OutboxEventRecord] = {}
        duplicates = 0
        for event in pending_events:
            key = (event.event_type, event.aggregate_type, event.aggregate_id)
            if key in seen:
                # Newer event supersedes the older retryable duplicate.
                await session.delete(seen[key])
                duplicates += 1
            seen[key] = event

        return {
            "processed_pruned": len(processed_events),
            "pending_compacted": duplicates,
            "pending_remaining": len(seen),
        }
