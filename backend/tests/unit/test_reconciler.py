"""Unit tests for the reconciler report-only entity drift behavior."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from app.domain import Chunk, Document, Provenance
from app.indexing import reconciler


@pytest.mark.anyio
async def test_reconciler_entity_drift_is_report_only_without_repair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = Document(
        doc_id="doc_rec_1",
        title="Reconcile Note",
        content="Alpha beta",
        provenance=Provenance.from_document("corpus/rec.md"),
        chunks=[
            Chunk(
                chunk_id="chk_rec_1",
                doc_id="doc_rec_1",
                index=0,
                text="Alpha beta",
                tokens=2,
                provenance=Provenance.from_document("corpus/rec.md"),
            )
        ],
    )
    checksum = "chkhash_1"

    async def fake_announce() -> None:
        return None

    async def fake_verify() -> None:
        return None

    async def fake_fetch_postgres() -> tuple[
        dict[str, dict[str, Any]], dict[str, set[str]], set[str]
    ]:
        return (
            {
                "doc_rec_1": {
                    "document": doc,
                    "checksum": checksum,
                    "chunk_ids": {"chk_rec_1"},
                }
            },
            {"doc_rec_1": {"ent_missing_in_neo4j"}},
            {"ent_missing_in_neo4j"},
        )

    async def fake_fetch_qdrant(
        _qdrant: Any,
    ) -> tuple[set[str], dict[str, dict[str, dict[str, Any]]]]:
        return {"chk_rec_1"}, {"doc_rec_1": {"chk_rec_1": {"doc_checksum": checksum}}}

    async def fake_fetch_neo4j(
        _neo4j: Any,
    ) -> tuple[set[str], dict[str, set[str]], set[str], dict[str, int]]:
        return (
            {"doc_rec_1"},
            {"doc_rec_1": {"ent_ghost_in_neo4j"}},
            {"ent_ghost_in_neo4j"},
            {"nodes": 2, "edges": 1},
        )

    deleted_chunks: list[str] = []
    staged_events: list[str] = []

    class FakeQdrant:
        async def close(self) -> None:
            return None

        async def delete_chunk(self, chunk_id: str) -> None:
            deleted_chunks.append(chunk_id)

    class FakeEntityIndex:
        async def get_all_entity_ids(self) -> set[str]:
            return {"ent_ghost_in_qdrant"}

        async def close(self) -> None:
            return None

    class FakeNeo4j:
        async def close(self) -> None:
            return None

    class FakeWorker:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def drain(self) -> int:
            return 0

    @asynccontextmanager
    async def fake_session() -> Any:
        yield object()

    monkeypatch.setattr(reconciler, "announce_database_identity", fake_announce)
    monkeypatch.setattr(reconciler, "verify_schema", fake_verify)
    monkeypatch.setattr(reconciler, "_fetch_postgres", fake_fetch_postgres)
    monkeypatch.setattr(reconciler, "_fetch_qdrant", fake_fetch_qdrant)
    monkeypatch.setattr(reconciler, "_fetch_neo4j", fake_fetch_neo4j)
    monkeypatch.setattr(reconciler, "QdrantIndexer", FakeQdrant)
    monkeypatch.setattr(reconciler, "EntityVectorIndex", FakeEntityIndex)
    monkeypatch.setattr(reconciler, "Neo4jIndexer", FakeNeo4j)
    monkeypatch.setattr(reconciler, "OutboxWorker", FakeWorker)
    monkeypatch.setattr(reconciler, "get_session", fake_session)
    monkeypatch.setattr(
        reconciler.OutboxService,
        "reconcile",
        staticmethod(
            lambda **kw: _async_return(
                {"processed_pruned": 0, "pending_compacted": 0, "pending_remaining": 0}
            )
        ),
    )
    monkeypatch.setattr(
        reconciler.OutboxService,
        "stage_event",
        staticmethod(lambda **kw: staged_events.append(str(kw.get("event_type")))),
    )

    exit_code = await reconciler.run_reconciliation(repair=True)
    out = capsys.readouterr().out

    assert exit_code == 0
    assert deleted_chunks == []
    assert staged_events == []
    assert "(report-only)" in out
    assert "report-only; no repair performed" in out


async def _async_return(value: Any) -> Any:
    return value


@pytest.mark.anyio
async def test_reconciler_dry_run_skips_store_guard_error_on_dev_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 9: reconciler --dry-run does not raise StoreGuardError even against dev store names."""
    from app.core.config import Settings

    dev_settings = Settings(
        APP_ENV="development",
        POSTGRES_DB="graphrag_lab",
        QDRANT_COLLECTION="grant_chunks",
        QDRANT_ENTITY_COLLECTION="grant_entities",
        NEO4J_URI="bolt://localhost:7687",
        REDIS_DB=0,
    )
    monkeypatch.setattr("app.indexing.qdrant_indexer.get_settings", lambda: dev_settings)
    monkeypatch.setattr("app.indexing.neo4j_indexer.get_settings", lambda: dev_settings)
    monkeypatch.setattr("app.db.postgres.get_settings", lambda: dev_settings)

    # read_only=True must construct indexers/engine without StoreGuardError
    qdrant = reconciler.QdrantIndexer(read_only=True)
    neo4j = reconciler.Neo4jIndexer(read_only=True)
    await qdrant.close()
    await neo4j.close()

    # And read_only=False still fails closed on dev names
    from app.core.store_guard import StoreGuardError

    with pytest.raises(StoreGuardError):
        reconciler.Neo4jIndexer()
