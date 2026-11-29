"""Upload enqueues a job; the worker owns parsing and indexing."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.datastructures import Headers, UploadFile

from app.api.routes import documents as documents_route
from app.core.auth import AuthenticatedUser
from app.core.config import get_settings
from app.db.models import Base, IngestionJobRecord
from app.ingestion.pipeline import IngestionSummary
from app.workers import ingestion_worker as worker_module


class JobDB:
    """In-memory SQLite schema created inside the active event loop."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.factory: async_sessionmaker[AsyncSession] | None = None

    async def setup(self) -> async_sessionmaker[AsyncSession]:
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.factory = async_sessionmaker(
            bind=engine, expire_on_commit=False, class_=AsyncSession
        )

        @asynccontextmanager
        async def fake_get_session(*_args: Any, **_kwargs: Any):
            assert self.factory is not None
            async with self.factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

        self.monkeypatch.setattr(documents_route, "get_session", fake_get_session)
        self.monkeypatch.setattr(worker_module, "get_session", fake_get_session)
        return self.factory


@pytest.fixture
def job_db(monkeypatch: pytest.MonkeyPatch) -> JobDB:
    return JobDB(monkeypatch)


def alice() -> AuthenticatedUser:
    settings = get_settings()
    return AuthenticatedUser("alice", settings.DEV_USERS["alice"])


@pytest.mark.anyio
async def test_upload_writes_file_and_job_without_ingesting(
    monkeypatch: pytest.MonkeyPatch,
    job_db: JobDB,
) -> None:
    db = await job_db.setup()

    def forbidden_pipeline(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("upload must not call IngestionPipeline")

    monkeypatch.setattr(documents_route, "IngestionPipeline", forbidden_pipeline, raising=False)

    upload = UploadFile(
        file=BytesIO(b"# Worker job spec\n\nThe worker handles this document."),
        filename="worker_job_spec.md",
        headers=Headers({"content-type": "text/markdown"}),
    )
    response = await documents_route.upload_document(file=upload, current_user=alice())

    assert response.status == "queued"
    assert response.job_id.startswith("job-")
    assert response.document_id.startswith("doc_")

    async with db() as session:
        job = (await session.execute(select(IngestionJobRecord))).scalar_one()
    assert job.status == "queued"
    assert job.content.startswith(b"# Worker job spec")
    assert job.owner_user_id == "usr_alice_01"


@pytest.mark.anyio
async def test_status_reports_job_progress_and_ingest_time(
    job_db: JobDB,
) -> None:
    db = await job_db.setup()
    async with db() as session:
        session.add(
            IngestionJobRecord(
                job_id="job-status-1",
                document_id="doc_status_1",
                owner_user_id="usr_alice_01",
                file_name="status.md",
                content=b"# Status",
                status="completed",
                active_step="complete",
                step_index=6,
                entity_count=4,
                relation_count=2,
                extraction_status="completed",
                created_at=datetime.now(UTC) - timedelta(seconds=3),
                completed_at=datetime.now(UTC),
            )
        )
        await session.commit()

    status = await documents_route.get_document_status("doc_status_1", current_user=alice())

    assert status.status == "completed"
    assert status.job_id == "job-status-1"
    assert status.entities == 4
    assert status.ingest_ms is not None and status.ingest_ms >= 2900


@pytest.mark.anyio
async def test_worker_claims_and_completes_job(
    monkeypatch: pytest.MonkeyPatch,
    job_db: JobDB,
) -> None:
    db = await job_db.setup()
    calls: dict[str, int] = {"ingest": 0, "drain": 0}

    class FakePipeline:
        @classmethod
        async def ingest_text(cls, **_kwargs: Any) -> IngestionSummary:
            calls["ingest"] += 1
            return IngestionSummary(
                doc_id="doc_worker_done",
                title="Worker job spec",
                chunk_count=2,
                entity_count=7,
                relation_count=3,
            )

    class FakeOutboxWorker:
        async def drain(self) -> int:
            calls["drain"] += 1
            return 1

    monkeypatch.setattr(worker_module, "IngestionPipeline", FakePipeline)
    monkeypatch.setattr(worker_module, "OutboxWorker", FakeOutboxWorker)

    async with db() as session:
        session.add(
            IngestionJobRecord(
                job_id="job-worker-1",
                document_id="doc_worker_1",
                owner_user_id="usr_alice_01",
                file_name="worker.md",
                content=b"# Worker",
                status="queued",
                active_step="queued",
                step_index=0,
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()

    claimed = await worker_module.claim_next_job()
    assert claimed is not None and claimed.job_id == "job-worker-1"
    assert await worker_module.claim_next_job() is None
    assert await worker_module.process_job(claimed)

    async with db() as session:
        job = await session.get(IngestionJobRecord, "job-worker-1")
    assert job is not None
    assert job.status == "completed"
    assert job.document_id == "doc_worker_done"
    assert job.entity_count == 7
    assert job.relation_count == 3
    assert job.locked_by is None
    assert job.locked_at is None
    assert calls == {"ingest": 1, "drain": 1}


NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


async def _add_job(
    db: async_sessionmaker[AsyncSession], job_id: str, **fields: Any
) -> None:
    defaults: dict[str, Any] = {
        "document_id": f"doc_{job_id}",
        "owner_user_id": "usr_alice_01",
        "file_name": "retry.md",
        "content": b"# Retry",
        "status": "queued",
        "active_step": "queued",
        "step_index": 0,
        "extraction_status": "pending",
        "created_at": NOW - timedelta(minutes=1),
    }
    defaults.update(fields)
    async with db() as session:
        session.add(IngestionJobRecord(job_id=job_id, **defaults))
        await session.commit()


@pytest.mark.anyio
async def test_claim_sets_lease_and_blocks_second_worker(job_db: JobDB) -> None:
    db = await job_db.setup()
    await _add_job(db, "job-claim-a", available_at=NOW - timedelta(seconds=1))

    claimed = await worker_module.claim_next_job(worker_id="ing-a", now=NOW)

    assert claimed is not None and claimed.job_id == "job-claim-a"
    assert claimed.status == "processing"
    assert claimed.locked_by == "ing-a"
    assert claimed.locked_at == NOW
    assert claimed.started_at == NOW
    assert await worker_module.claim_next_job(worker_id="ing-b", now=NOW) is None


@pytest.mark.anyio
async def test_stale_lease_is_reclaimable_and_counts_as_retry(job_db: JobDB) -> None:
    db = await job_db.setup()
    await _add_job(
        db,
        "job-stale-a",
        status="processing",
        locked_by="dead-worker",
        locked_at=NOW - timedelta(seconds=120),
    )

    assert (
        await worker_module.claim_next_job(
            worker_id="ing-b", now=NOW - timedelta(seconds=100), lease_seconds=60
        )
        is None
    )

    reclaimed = await worker_module.claim_next_job(
        worker_id="ing-b", now=NOW, lease_seconds=60
    )
    assert reclaimed is not None and reclaimed.job_id == "job-stale-a"
    assert reclaimed.locked_by == "ing-b"
    assert reclaimed.locked_at == NOW
    assert reclaimed.retry_count == 1


@pytest.mark.anyio
async def test_failed_job_waits_for_backoff_before_reclaim(job_db: JobDB) -> None:
    db = await job_db.setup()
    await _add_job(db, "job-backoff-a", available_at=NOW - timedelta(seconds=1))

    failed = await worker_module.mark_job_failed(
        "job-backoff-a", "Qdrant timeout", now=NOW
    )
    assert failed is not None
    assert failed.status == "queued"
    assert failed.retry_count == 1
    assert failed.available_at == NOW + timedelta(seconds=1)

    assert await worker_module.claim_next_job(worker_id="ing-a", now=NOW) is None
    due = await worker_module.claim_next_job(
        worker_id="ing-a", now=NOW + timedelta(seconds=2)
    )
    assert due is not None and due.job_id == "job-backoff-a"


@pytest.mark.anyio
async def test_exhausted_job_is_failed_and_can_be_requeued(job_db: JobDB) -> None:
    db = await job_db.setup()
    await _add_job(
        db,
        "job-dlq-a",
        max_retries=1,
        available_at=NOW - timedelta(seconds=1),
    )

    failed = await worker_module.mark_job_failed(
        "job-dlq-a", "bad upload", now=NOW
    )
    assert failed is not None and failed.status == "failed"
    assert failed.retry_count == 1
    assert failed.completed_at == NOW
    assert await worker_module.claim_next_job(now=NOW + timedelta(hours=1)) is None

    requeued = await worker_module.requeue_failed_job(
        "job-dlq-a", now=NOW + timedelta(minutes=5)
    )
    assert requeued is not None
    assert requeued.status == "queued"
    assert requeued.retry_count == 0
    assert requeued.error is None
    assert requeued.extraction_status == "pending"
    assert requeued.available_at == NOW + timedelta(minutes=5)
    assert requeued.locked_by is None

    claimed = await worker_module.claim_next_job(
        worker_id="ing-a", now=NOW + timedelta(minutes=5)
    )
    assert claimed is not None and claimed.job_id == "job-dlq-a"
    assert (
        await worker_module.requeue_failed_job("job-dlq-a") is None
    )


@pytest.mark.anyio
async def test_process_job_failure_schedules_retry_instead_of_terminal_failure(
    monkeypatch: pytest.MonkeyPatch,
    job_db: JobDB,
) -> None:
    db = await job_db.setup()

    class FailingPipeline:
        @classmethod
        async def ingest_text(cls, **_kwargs: Any) -> IngestionSummary:
            raise RuntimeError("GLiNER unavailable")

    monkeypatch.setattr(worker_module, "IngestionPipeline", FailingPipeline)
    await _add_job(db, "job-retry-fail", available_at=NOW - timedelta(seconds=1))

    claimed = await worker_module.claim_next_job(worker_id="ing-a", now=NOW)
    assert claimed is not None
    assert await worker_module.process_job(claimed, now=NOW) is False

    async with db() as session:
        job = await session.get(IngestionJobRecord, "job-retry-fail")
    assert job is not None
    assert job.status == "queued"
    assert job.retry_count == 1
    assert job.error == "GLiNER unavailable"
    assert job.available_at is not None
    assert job.available_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=1)
    assert job.locked_by is None
