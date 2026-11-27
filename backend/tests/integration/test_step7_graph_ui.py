"""Live-store checks for the Step 7 Graph UI API.

Uses only the isolated test stores. Verifies that the graph exposes Document,
Entity and Query nodes (never Chunk nodes), that an entity click resolves
Postgres mentions to ACL-checked Qdrant chunk text, that a query click resolves
to its stored answer/source/path, and that both source-kind and minimum
co-occurrence filters are honored.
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
        query_id, _ = await QueryHistoryService().record(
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
    assert await _drain_outbox() > 0

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alice = {"X-Dev-User": "alice"}
        bob = {"X-Dev-User": "bob"}

        resp = await client.get("/api/v1/graph", params={"limit": 1000}, headers=alice)
        assert resp.status_code == 200
        body = resp.json()
        node_kinds = {node["node_kind"] for node in body["nodes"]}
        assert {"document", "entity", "query"} <= node_kinds
        assert node_kinds <= {"document", "entity", "query"}
        assert all(node["type"] != "chunk" for node in body["nodes"])
        assert doc_id in {node["id"] for node in body["nodes"] if node["node_kind"] == "document"}
        assert query_id in {node["id"] for node in body["nodes"] if node["node_kind"] == "query"}
        assert any(link["label"] == "MENTIONS" for link in body["links"])

        # A small limit truncates, but totals still describe the full filtered
        # graph, and the highest-degree nodes are the ones retained.
        limited = await client.get("/api/v1/graph", params={"limit": 1}, headers=alice)
        assert limited.status_code == 200
        limited_body = limited.json()
        assert limited_body["total_nodes"] == body["total_nodes"]
        assert limited_body["total_links"] == body["total_links"]
        assert limited_body["shown_nodes"] == len(limited_body["nodes"]) == 1
        assert limited_body["shown_links"] == len(limited_body["links"])
        assert limited_body["total_nodes"] > limited_body["shown_nodes"]
        assert limited_body["truncated"] is True
        assert limited_body["showing"] == (
            f"Showing 1 of {limited_body['total_nodes']} nodes · "
            f"{limited_body['shown_links']} of {limited_body['total_links']} edges"
        )
        assert limited_body["nodes"][0]["degree"] == max(
            node["degree"] for node in body["nodes"]
        )

        # Source kind "document" must hide chat-origin Query nodes.
        docs = await client.get(
            "/api/v1/graph",
            params={"limit": 1000, "source_kind": "document"},
            headers=alice,
        )
        assert docs.status_code == 200
        assert all(node["node_kind"] != "query" for node in docs.json()["nodes"])

        # Minimum co-occurrence applies to aggregated MENTIONS/CO_OCCURS counts.
        strict = await client.get(
            "/api/v1/graph",
            params={"limit": 1000, "min_cooccurrence": 999},
            headers=alice,
        )
        assert strict.status_code == 200
        assert strict.json()["links"] == []

        neighbors = await client.get(
            f"/api/v1/graph/nodes/{entity_id}/neighbors",
            headers=alice,
        )
        assert neighbors.status_code == 200
        assert any(node["id"] == doc_id for node in neighbors.json()["nodes"])

        chunks_resp = await client.get(
            f"/api/v1/graph/entities/{entity_id}/chunks",
            headers=alice,
        )
        assert chunks_resp.status_code == 200
        chunks = chunks_resp.json()["chunks"]
        assert chunks and all(chunk["text"] for chunk in chunks)
        assert all(chunk["chunk_id"] for chunk in chunks)
        assert any(chunk["doc_id"] == doc_id for chunk in chunks)

        detail = await client.get(f"/api/v1/graph/queries/{query_id}", headers=alice)
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["query"] == question
        assert detail_body["answer"] == answer
        assert detail_body["source"] == "docs"
        assert detail_body["path"] == ["docs"]
        assert detail_body["top_score"] == 0.87

        # Bob must not receive Alice's chunk text or answer.
        bob_chunks = await client.get(
            f"/api/v1/graph/entities/{entity_id}/chunks",
            headers=bob,
        )
        assert bob_chunks.status_code == 200
        assert bob_chunks.json()["chunks"] == []
        bob_detail = await client.get(f"/api/v1/graph/queries/{query_id}", headers=bob)
        assert bob_detail.status_code == 404


@pytest.mark.asyncio
async def test_thread_question_creates_query_node_visible_in_graph(tmp_path: Path) -> None:
    """A thread turn must write Query/Answer history just like POST /query."""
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
        await IngestionPipeline.ingest_text(
            session=session,
            content=content,
            source_uri=f"step7://thread-graph/{suffix}.md",
            owner_user_id=ALICE,
            use_gliner=False,
        )
        await session.commit()
    assert await _drain_outbox() > 0

    orchestrator, _ = build_hermetic_orchestrator(load_corpus_chunks(corpus_dir))
    # The route asks for history explicitly; point the fake orchestrator at the
    # real isolated-store history service instead of its in-memory fake.
    orchestrator._query_history = None
    orchestrator.record_history = True
    orchestrator.defer_cache_history = False
    previous_orchestrator = get_orchestrator()
    set_orchestrator(orchestrator)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            alice = {"X-Dev-User": "alice"}
            bob = {"X-Dev-User": "bob"}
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

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alice_graph = await client.get("/api/v1/graph", params={"limit": 1000}, headers={"X-Dev-User": "alice"})
        assert alice_graph.status_code == 200
        query_nodes = {
            node["id"]: node
            for node in alice_graph.json()["nodes"]
            if node["node_kind"] == "query"
        }
        assert query_id in query_nodes
        assert query_nodes[query_id]["name"] == question

        bob_graph = await client.get("/api/v1/graph", params={"limit": 1000}, headers={"X-Dev-User": "bob"})
        assert bob_graph.status_code == 200
        assert query_id not in {
            node["id"] for node in bob_graph.json()["nodes"] if node["node_kind"] == "query"
        }
