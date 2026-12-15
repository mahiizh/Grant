"""Unit tests for the dry-run-by-default purge_web_docs script."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, ChunkRecord, DocumentRecord, OutboxEventRecord
from app.tools import purge_web_docs


@pytest.mark.anyio
async def test_purge_web_docs_defaults_to_dry_run_without_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)

    async with factory() as session:
        session.add_all(
            [
                DocumentRecord(
                    doc_id="doc_web_1",
                    title="Web post",
                    content="Web content",
                    source_tier=2,
                    source_uri="https://example.com/post",
                    source_kind="web",
                    content_hash="chk1",
                ),
                DocumentRecord(
                    doc_id="doc_local_1",
                    title="Local RFC",
                    content="Local RFC content",
                    source_tier=1,
                    source_uri="corpus/rfc.md",
                    source_kind="document",
                    content_hash="chk2",
                ),
            ]
        )
        session.add(
            ChunkRecord(
                chunk_id="chunk_web_1",
                doc_id="doc_web_1",
                chunk_index=0,
                text="Web chunk",
                tokens=2,
                source_tier=2,
                source_uri="https://example.com/post",
                source_kind="web",
            )
        )
        session.add(
            OutboxEventRecord(
                event_id="evt_web_1",
                event_type="WEB_WRITE_BACK",
                aggregate_type="web_page",
                aggregate_id="https://example.com/post",
                payload={},
            )
        )
        await session.commit()

    monkeypatch.setattr(purge_web_docs, "get_session", factory)

    summary = await purge_web_docs.purge_web_documents()
    assert summary.apply is False
    assert summary.web_document_ids == ["doc_web_1"]
    assert summary.web_documents == 1
    assert summary.web_chunks == 1
    assert summary.web_outbox_events == 1
    assert summary.purged_documents == 0

    async with factory() as session:
        remaining = int(
            (await session.execute(select(func.count()).select_from(DocumentRecord))).scalar_one()
        )
        assert remaining == 2

    await engine.dispose()
