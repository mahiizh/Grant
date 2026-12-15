"""Standalone background worker for uploaded documents.

Only this process imports and runs the ingestion pipeline, so GLiNER is loaded
here and never in the API process. Jobs are claimed from PostgreSQL; the raw
upload bytes live on the job row itself.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select

from app.core.config import get_settings
from app.db.models import IngestionJobRecord
from app.db.postgres import get_session
from app.indexing.outbox_worker import OutboxWorker
from app.ingestion.pipeline import IngestionPipeline

logger = logging.getLogger(__name__)

_WORKER_ID = f"ingest-{uuid.uuid4().hex[:8]}"

# Stage labels mirrored by the UI stepper.
_STEP_PARSE = 1
_STEP_CHUNK = 2
_STEP_EXTRACT = 3
_STEP_RESOLVE = 4
_STEP_INDEX_QDRANT = 5
_STEP_INDEX_NEO4J = 6


async def claim_next_job(
    *,
    worker_id: str | None = None,
    now: datetime | None = None,
    lease_seconds: int = 60,
) -> IngestionJobRecord | None:
    """Atomically claim one due job; stale processing leases are reclaimable."""
    current = now or datetime.now(UTC)
    stale_before = current - timedelta(seconds=lease_seconds)
    owner = worker_id or _WORKER_ID
    stmt = (
        select(IngestionJobRecord)
        .where(
            or_(
                (IngestionJobRecord.status == "queued")
                & or_(
                    IngestionJobRecord.available_at.is_(None),
                    IngestionJobRecord.available_at <= current,
                ),
                (IngestionJobRecord.status == "processing")
                & or_(
                    IngestionJobRecord.locked_at.is_(None),
                    IngestionJobRecord.locked_at < stale_before,
                ),
            )
        )
        .order_by(IngestionJobRecord.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    async with get_session() as session:
        while True:
            job = (await session.execute(stmt)).scalar_one_or_none()
            if job is None:
                return None

            if job.status == "processing":
                # A crashed worker consumes one retry when its lease is reclaimed.
                job.retry_count += 1
                if job.retry_count >= job.max_retries:
                    job.status = "failed"
                    job.extraction_status = "failed"
                    job.error = "stale claim lease exhausted"
                    job.available_at = None
                    job.locked_by = None
                    job.locked_at = None
                    job.completed_at = current
                    await session.flush()
                    continue

            job.status = "processing"
            job.active_step = "parse"
            job.step_index = _STEP_PARSE
            job.started_at = current
            job.extraction_status = "running"
            job.locked_by = owner
            job.locked_at = current
            await session.flush()
            snapshot = job
            return snapshot


async def _update_job(job_id: str, **fields: Any) -> None:
    async with get_session() as session:
        job = await session.get(IngestionJobRecord, job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)


async def mark_job_failed(
    job_id: str,
    error_message: str,
    *,
    now: datetime | None = None,
    backoff_seconds: float = 1.0,
    max_backoff_seconds: float = 60.0,
) -> IngestionJobRecord | None:
    """Schedule a retry with exponential backoff or fail the job terminally."""
    current = now or datetime.now(UTC)
    async with get_session() as session:
        job = await session.get(IngestionJobRecord, job_id)
        if job is None:
            return None

        job.retry_count += 1
        job.error = str(error_message)[:1000]
        job.extraction_status = "failed"
        job.locked_by = None
        job.locked_at = None
        if job.retry_count >= job.max_retries:
            job.status = "failed"
            job.available_at = None
            job.completed_at = current
        else:
            job.status = "queued"
            delay = min(
                max_backoff_seconds,
                backoff_seconds * (2 ** max(0, job.retry_count - 1)),
            )
            job.available_at = current + timedelta(seconds=delay)
            job.completed_at = None
        return job


async def requeue_failed_job(
    job_id: str, *, now: datetime | None = None
) -> IngestionJobRecord | None:
    """Operator-driven retry for a terminally failed ingestion job."""
    current = now or datetime.now(UTC)
    async with get_session() as session:
        job = await session.get(IngestionJobRecord, job_id)
        if job is None or job.status != "failed":
            return None

        job.status = "queued"
        job.retry_count = 0
        job.error = None
        job.extraction_status = "pending"
        job.active_step = "queued"
        job.step_index = 0
        job.available_at = current
        job.started_at = None
        job.completed_at = None
        job.locked_by = None
        job.locked_at = None
        return job


async def process_job(job: IngestionJobRecord, *, now: datetime | None = None) -> bool:
    """Parse, extract, resolve, index, and mark one job complete."""
    logger.info("Processing ingestion job %s for %s", job.job_id, job.document_id)
    try:
        await _update_job(
            job.job_id,
            active_step="chunk",
            step_index=_STEP_CHUNK,
        )
        content = bytes(job.content).decode("utf-8", errors="replace")
        await _update_job(
            job.job_id,
            active_step="extract",
            step_index=_STEP_EXTRACT,
        )

        # GLiNER and entity resolution are loaded here, off the API request path.
        async with get_session() as session:
            summary = await IngestionPipeline.ingest_text(
                session=session,
                content=content,
                source_uri=job.file_name,
                owner_user_id=job.owner_user_id,
            )
            doc_id = summary.doc_id
            entity_count = summary.entity_count
            relation_count = summary.relation_count

        await _update_job(
            job.job_id,
            document_id=doc_id,
            active_step="resolve",
            step_index=_STEP_RESOLVE,
            entity_count=entity_count,
            relation_count=relation_count,
            extraction_engine="gliner",
            extraction_status="completed",
        )

        await _update_job(
            job.job_id,
            active_step="index_qdrant",
            step_index=_STEP_INDEX_QDRANT,
        )
        await OutboxWorker().drain()
        await _update_job(
            job.job_id,
            active_step="index_neo4j",
            step_index=_STEP_INDEX_NEO4J,
        )

        await _update_job(
            job.job_id,
            status="completed",
            active_step="complete",
            step_index=_STEP_INDEX_NEO4J,
            extraction_status="completed",
            completed_at=now or datetime.now(UTC),
            error=None,
            available_at=None,
            locked_by=None,
            locked_at=None,
        )
        logger.info("Completed ingestion job %s -> %s", job.job_id, doc_id)
        return True
    except Exception as exc:
        logger.exception("Ingestion job %s failed", job.job_id)
        await mark_job_failed(job.job_id, str(exc), now=now)
        return False


async def run_worker_loop(poll_interval: float = 0.25) -> None:
    """Poll for queued jobs forever, processing one at a time."""
    logger.info("Starting document ingestion worker...")
    settings = get_settings()
    logger.info(
        "Worker stores: db=%s qdrant=%s neo4j=%s",
        settings.POSTGRES_DB,
        settings.QDRANT_COLLECTION,
        settings.NEO4J_URI,
    )
    while True:
        try:
            job = await claim_next_job()
            if job is None:
                await asyncio.sleep(poll_interval)
                continue
            await process_job(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Ingestion worker loop error: %s", exc)
            await asyncio.sleep(1.0)


if __name__ == "__main__":  # pragma: no cover - entry point
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker_loop())
