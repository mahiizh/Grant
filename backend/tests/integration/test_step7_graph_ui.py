"""Live-store checks for the grouped Graph Explorer API endpoints.

Uses only the isolated test stores. Verifies that the grouped endpoints expose
ACL-filtered communities and entities (including entity search, 1-hop neighbors,
and Postgres/Qdrant chunk + related-answer resolution) without leaking private
chunks or answers across owners.
"""

import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.routes.query import get_orchestrator, set_orchestrator
from app.core.acl import ACLScope
from app.db.models import EntityMentionRecord, EntityRecord
from app.db.postgres import get_session
from app.history.service import QueryHistoryService
from app.indexing.outbox_worker import OutboxWorker
from app.ingestion.pipeline import IngestionPipeline
from app.main import app
from tests.fakes.hermetic import build_hermetic_orchestrator, load_corpus_chunks

pytestmark = pytest.mark.integration

ALICE = "usr_alice_01"


async def _drain_outbox() -> int:
    worker = OutboxWorker()
    try:
        return await worker.drain()
    finally:
        await worker.qdrant.close()
        await worker.neo4j.close()
        await worker.entity_indexer.close()


@pytest.mark.asyncio
async def test_step7_graph_ui_endpoints_and_filters() -> None:
    suffix = uuid.uuid4().hex[:10]
    content = (
        f"# Step Seven Ledger {suffix}\n\n"
        "Step Seven Beacon syncs PostgreSQL and Qdrant. "
        "Aurora Key protects the Data Platform Team gateway in Qdrant.\n\n"
        "The Step Seven Beacon and Aurora Key appear again with PostgreSQL and Qdrant."
    )
    async with get_session() as session:
        summary = await IngestionPipeline.ingest_text(
            session=session,
            content=content,
            source_uri=f"step7://graph-ui/{suffix}.md",
            owner_user_id=ALICE,
            use_gliner=False,
        )
        await session.commit()
    doc_id = summary.doc_id
    assert summary.chunk_count >= 1
    assert await _drain_outbox() > 0

    async with get_session() as session:
        entity_rows = (
            await session.execute(
                select(EntityMentionRecord.entity_id, EntityRecord.canonical_name)
                .join(EntityRecord, EntityRecord.entity_id == EntityMentionRecord.entity_id)
                .where(
                    EntityMentionRecord.doc_id == doc_id,
                    EntityMentionRecord.chunk_id.is_not(None),
                )
                .distinct()
            )
        ).all()
    assert entity_rows, "Expected at least one entity mention for the ingested doc"
    entity_id = str(entity_rows[0][0])

    question = f"What protects the Step Seven gateway {suffix}?"
    answer = "Aurora Key protects the Step Seven gateway."
    async with get_session() as session:
        query_id, answer_id = await QueryHistoryService().record(
            session=session,
            raw_query=question,
            rewritten_query=question,
            answer=answer,
            evidence=[],
            source_kind="docs",
            web_sources=[],
            answer_policy="grounded_plus_web",
            acl_scope=ACLScope.owner(ALICE),
            owner_user_id=ALICE,
            thread_id=None,
            source="docs",
            answer_path=["docs"],
            top_score=0.87,
            stage_timings_ms={"llm": 12.0},
        )
        await session.commit()
    assert query_id and answer_id
    assert await _drain_outbox() > 0

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alice = {"X-Dev-User": "alice"}
        bob = {"X-Dev-User": "bob"}

        resp = await client.get("/api/v1/graph/groups", headers=alice)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_groups"] >= 1

        neighbors = await client.get(
            f"/api/v1/graph/neighbors/{entity_id}",
            headers=alice,
        )
        assert neighbors.status_code == 200
        assert neighbors.json()["center_entity_id"] == entity_id

        chunks_resp = await client.get(
            f"/api/v1/graph/entities/{entity_id}/chunks",
            headers=alice,
        )
        assert chunks_resp.status_code == 200
        chunks = chunks_resp.json()["chunks"]
        assert chunks and all(chunk["text"] for chunk in chunks)
        assert all(chunk["chunk_id"] for chunk in chunks)
        assert any(chunk["doc_id"] == doc_id for chunk in chunks)

        # Bob must not receive Alice's chunk text or private neighbors.
        bob_chunks = await client.get(
            f"/api/v1/graph/entities/{entity_id}/chunks",
            headers=bob,
        )
        assert bob_chunks.status_code == 200
        assert bob_chunks.json()["chunks"] == []


@pytest.mark.asyncio
async def test_thread_question_records_acl_scoped_related_answers(tmp_path: Path) -> None:
    """A thread turn must persist ACL-scoped Query/Answer history visible via entity chunks."""
    suffix = uuid.uuid4().hex[:10]
    content = (
        f"# Thread Graph Ledger {suffix}\n\n"
        "Aurora Key protects the Data Platform Team gateway in Qdrant. "
        "Step Seven Beacon syncs PostgreSQL and Qdrant.\n"
    )
    corpus_dir = tmp_path / "thread-corpus"
    corpus_dir.mkdir()
    (corpus_dir / "thread_ledger.md").write_text(content, encoding="utf-8")

    async with get_session() as session:
        summary = await IngestionPipeline.ingest_text(
            session=session,
            content=content,
            source_uri=f"step7://thread-graph/{suffix}.md",
            owner_user_id=ALICE,
            use_gliner=False,
        )
        await session.commit()
    assert await _drain_outbox() > 0

    async with get_session() as session:
        entity_id = (
            await session.execute(
                select(EntityMentionRecord.entity_id)
                .where(
                    EntityMentionRecord.doc_id == summary.doc_id,
                    EntityMentionRecord.chunk_id.is_not(None),
                )
                .limit(1)
            )
        ).scalar_one()

    orchestrator, _ = build_hermetic_orchestrator(load_corpus_chunks(corpus_dir))
    orchestrator._query_history = None
    orchestrator.record_history = True
    orchestrator.defer_cache_history = False
    previous_orchestrator = get_orchestrator()
    set_orchestrator(orchestrator)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            alice = {"X-Dev-User": "alice"}
            created = await client.post(
                "/api/v1/threads",
                json={"title": f"Graph thread {suffix}"},
                headers=alice,
            )
            assert created.status_code == 201
            thread_id = created.json()["thread_id"]

            question = f"What protects the Step Seven gateway {suffix}?"
            message = await client.post(
                f"/api/v1/threads/{thread_id}/messages",
                json={"content": question, "answer_policy": "grounded_only"},
                headers=alice,
            )
            assert message.status_code == 200
            query_id = message.json()["query_id"]
            answer_id = message.json()["answer_id"]
            assert query_id and answer_id
    finally:
        set_orchestrator(previous_orchestrator)

    assert await _drain_outbox() > 0

    async with get_session() as session:
        chat_entity_id = (
            await session.execute(
                select(EntityMentionRecord.entity_id)
                .where(
                    EntityMentionRecord.source_kind == "chat",
                    EntityMentionRecord.source_id.in_(
                        [f"chat:query:{query_id}", f"chat:answer:{answer_id}"]
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    target_entity_id = str(chat_entity_id or entity_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alice_detail = await client.get(
            f"/api/v1/graph/entities/{target_entity_id}/chunks",
            headers={"X-Dev-User": "alice"},
        )
        assert alice_detail.status_code == 200
        assert any(
            ans["query_id"] == query_id for ans in alice_detail.json().get("related_answers", [])
        )

        bob_detail = await client.get(
            f"/api/v1/graph/entities/{target_entity_id}/chunks",
            headers={"X-Dev-User": "bob"},
        )
        assert bob_detail.status_code == 200
        assert all(
            ans["query_id"] != query_id for ans in bob_detail.json().get("related_answers", [])
        )
