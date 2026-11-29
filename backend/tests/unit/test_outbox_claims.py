"""Audit item: outbox claims, dedupe, backoff, and dead-letter recovery."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base
from app.db.outbox import OutboxEventType, OutboxService, OutboxStatus

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as db:
        yield db
    await engine.dispose()


async def _stage(
    session: AsyncSession,
    aggregate_id: str,
    *,
    event_type: OutboxEventType = OutboxEventType.CHUNK_UPSERTED,
    max_retries: int = 3,
) -> Any:
    event = OutboxService.stage_event(
        session=session,
        event_type=event_type,
        aggregate_type="chunk",
        aggregate_id=aggregate_id,
        payload={"chunk_id": aggregate_id},
        max_retries=max_retries,
        now=NOW,
    )
    await session.flush()
    return event


@pytest.mark.anyio
async def test_claim_transitions_event_to_processing_and_blocks_second_worker(
    session: AsyncSession,
) -> None:
    event = await _stage(session, "chk_claim_01")

    claimed = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="worker-a", now=NOW
    )

    assert [item.event_id for item in claimed] == [event.event_id]
    assert event.status == OutboxStatus.PROCESSING.value
    assert event.locked_by == "worker-a"
    assert event.locked_at == NOW

    second = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="worker-b", now=NOW
    )
    assert second == []


@pytest.mark.anyio
async def test_stale_claim_is_reclaimable(session: AsyncSession) -> None:
    event = await _stage(session, "chk_stale_01")
    await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="dead-worker", now=NOW
    )
    event.locked_at = NOW - timedelta(seconds=120)

    reclaimed = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="live-worker", now=NOW, lease_seconds=60
    )

    assert [item.event_id for item in reclaimed] == [event.event_id]
    assert event.locked_by == "live-worker"
    assert event.locked_at == NOW


@pytest.mark.anyio
async def test_failed_event_waits_for_backoff_before_reclaim(session: AsyncSession) -> None:
    event = await _stage(session, "chk_backoff_01")

    failed = await OutboxService.mark_failed(
        session=session, event_id=event.event_id, error_message="Qdrant timeout", now=NOW
    )
    assert failed is not None
    assert failed.status == OutboxStatus.FAILED.value

    too_soon = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="worker-a", now=NOW
    )
    assert too_soon == []

    due = await OutboxService.claim_pending_events(
        session=session,
        limit=10,
        worker_id="worker-a",
        now=NOW + timedelta(seconds=2),
    )
    assert [item.event_id for item in due] == [event.event_id]


@pytest.mark.anyio
async def test_staging_same_active_event_twice_is_deduplicated(session: AsyncSession) -> None:
    first = OutboxService.stage_event(
        session=session,
        event_type=OutboxEventType.CACHE_INVALIDATED,
        aggregate_type="cache",
        aggregate_id="doc_dedupe",
        payload={"doc_id": "doc_dedupe"},
        now=NOW,
    )
    second = OutboxService.stage_event(
        session=session,
        event_type=OutboxEventType.CACHE_INVALIDATED,
        aggregate_type="cache",
        aggregate_id="doc_dedupe",
        payload={"doc_id": "doc_dedupe"},
        now=NOW,
    )
    await session.flush()

    assert first.event_id != second.event_id
    claimed = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="worker-a", now=NOW
    )
    assert [event.event_id for event in claimed] == [second.event_id]
    assert first.status == OutboxStatus.PROCESSED.value
    assert first.last_error == "deduplicated before claim"


@pytest.mark.anyio
async def test_dead_letter_event_can_be_requeued_by_operator(session: AsyncSession) -> None:
    event = await _stage(session, "chk_dlq_01", max_retries=1)
    await OutboxService.mark_failed(
        session=session, event_id=event.event_id, error_message="bad payload", now=NOW
    )
    assert event.status == OutboxStatus.DEAD_LETTER.value

    requeued = await OutboxService.retry_dead_letter_event(
        session=session, event_id=event.event_id, now=NOW
    )
    assert requeued is not None
    assert requeued.status == OutboxStatus.PENDING.value
    assert requeued.retry_count == 0
    assert requeued.last_error is None
    assert requeued.locked_by is None
    assert requeued.locked_at is None

    claimed = await OutboxService.claim_pending_events(
        session=session, limit=10, worker_id="worker-a", now=NOW
    )
    assert [item.event_id for item in claimed] == [event.event_id]

    active = await _stage(session, "chk_active_01")
    assert (
        await OutboxService.retry_dead_letter_event(
            session=session, event_id=active.event_id, now=NOW
        )
        is None
    )
