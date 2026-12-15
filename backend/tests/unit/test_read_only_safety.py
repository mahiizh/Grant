"""Tests enforcing hard read_only=True write refusal across Postgres, Qdrant, Neo4j, and Reconciler."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update

from app.core.acl import ACLScope
from app.core.config import Settings
from app.core.store_guard import StoreGuardError
from app.db.models import DocumentRecord
from app.db.outbox import OutboxEventType, OutboxService
from app.db.postgres import (
    DocumentRepository,
    get_engine,
    get_session,
    init_db,
)
from app.domain import Chunk, Document, Provenance
from app.indexing import reconciler
from app.indexing.neo4j_indexer import Neo4jIndexer
from app.indexing.qdrant_indexer import EntityVectorIndex, QdrantIndexer
from app.main import app


class _RecordingQdrantClient:
    def __init__(self) -> None:
        self.write_calls: list[str] = []

    async def upsert(self, **_kwargs: Any) -> None:
        self.write_calls.append("upsert")

    async def delete(self, **_kwargs: Any) -> None:
        self.write_calls.append("delete")

    async def get_collection(self, _name: str) -> Any:
        return SimpleNamespace(points_count=1)

    async def scroll(self, **_kwargs: Any) -> tuple[list[Any], None]:
        return [], None

    async def close(self) -> None:
        return None


class _RecordingNeo4jSession:
    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    async def __aenter__(self) -> _RecordingNeo4jSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def run(self, cypher: str, **_kwargs: Any) -> Any:
        self._calls.append(cypher.strip())
        return SimpleNamespace(single=lambda: _async_val({"cnt": 0}), values=lambda: _async_val([]))


async def _async_val(val: Any) -> Any:
    return val


class _RecordingNeo4jDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def session(self, **_kwargs: Any) -> _RecordingNeo4jSession:
        return _RecordingNeo4jSession(self.calls)

    async def close(self) -> None:
        return None


@pytest.mark.anyio
async def test_postgres_read_only_blocks_every_write_path(tmp_path: Path) -> None:
    db_file = tmp_path / "ro_test.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    rw_engine = get_engine(db_url, read_only=False)
    ro_engine = get_engine(db_url, read_only=True)

    doc = Document(
        doc_id="doc_ro_1",
        title="Read Only Test Doc",
        content="Immutable baseline text",
        owner_user_id="alice",
        acl_scope=ACLScope.owner("alice"),
        provenance=Provenance.from_document("corpus/ro.md"),
        chunks=[
            Chunk(
                chunk_id="chk_ro_1",
                doc_id="doc_ro_1",
                index=0,
                text="Immutable baseline text",
                tokens=3,
                owner_user_id="alice",
                acl_scope=ACLScope.owner("alice"),
                provenance=Provenance.from_document("corpus/ro.md"),
            )
        ],
    )

    try:
        await init_db(rw_engine)
        async with get_session(rw_engine) as session:
            await DocumentRepository.save_document(session, doc)

        # Reads must succeed on the read_only engine
        async with get_session(ro_engine, read_only=True) as session:
            fetched = await DocumentRepository.get_document(session, "doc_ro_1")
            assert fetched is not None
            assert fetched.title == "Read Only Test Doc"

        # 1. init_db refuses read_only engine
        with pytest.raises(StoreGuardError):
            await init_db(ro_engine)

        # 2. DocumentRepository write methods all refuse read_only session
        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await DocumentRepository.save_document(session, doc)

        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await DocumentRepository.purge_history_citations(session, "doc_ro_1")

        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await DocumentRepository.update_document_acl(
                    session, "doc_ro_1", owner_user_id="bob", shared_scope="team"
                )

        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await DocumentRepository.delete_document(session, "doc_ro_1")

        # 3. OutboxService.stage_event / ORM commit refuses read_only session
        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                OutboxService.stage_event(
                    session=session,
                    event_type=OutboxEventType.CACHE_INVALIDATED,
                    aggregate_type="cache",
                    aggregate_id="doc_ro_1",
                    payload={"doc_id": "doc_ro_1"},
                )

        # 4. ORM dirty mutation & delete refuse read_only session
        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                rec = (
                    await session.execute(
                        select(DocumentRecord).where(DocumentRecord.doc_id == "doc_ro_1")
                    )
                ).scalar_one()
                rec.title = "Tampered"

        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                rec = (
                    await session.execute(
                        select(DocumentRecord).where(DocumentRecord.doc_id == "doc_ro_1")
                    )
                ).scalar_one()
                await session.delete(rec)

        # 5. Core SQL delete / update / raw text INSERT/DELETE refuse read_only engine
        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await session.execute(delete(DocumentRecord))

        with pytest.raises(StoreGuardError):
            async with get_session(ro_engine, read_only=True) as session:
                await session.execute(update(DocumentRecord).values(title="Tampered"))

        with pytest.raises(StoreGuardError):
            async with ro_engine.begin() as conn:
                await conn.execute(text("DELETE FROM documents WHERE doc_id = 'doc_ro_1'"))

        # Confirm zero mutations persisted
        async with get_session(rw_engine) as session:
            intact = await DocumentRepository.get_document(session, "doc_ro_1")
            assert intact is not None
            assert intact.title == "Read Only Test Doc"
    finally:
        await ro_engine.dispose()
        await rw_engine.dispose()


@pytest.mark.anyio
async def test_qdrant_indexers_read_only_block_all_write_methods() -> None:
    fake_client = _RecordingQdrantClient()
    qdrant = QdrantIndexer(client=fake_client, read_only=True)  # type: ignore[arg-type]
    entity_index = EntityVectorIndex(client=fake_client, read_only=True)  # type: ignore[arg-type]

    assert qdrant.read_only is True
    assert entity_index.read_only is True
    assert await qdrant.count() == 1
    assert await entity_index.get_all_entity_ids() == set()

    with pytest.raises(StoreGuardError):
        await qdrant.upsert_chunk("chk_1", "doc_1", "hello", vector=[0.1] * 384)
    with pytest.raises(StoreGuardError):
        await qdrant.delete_chunk("chk_1")
    with pytest.raises(StoreGuardError):
        await qdrant.delete_by_doc_id("doc_1")

    with pytest.raises(StoreGuardError):
        await entity_index.upsert_entity(
            entity_id="ent_1",
            name="Alice",
            entity_type="PERSON",
            type_group="person",
            owner_user_id="alice",
        )
    with pytest.raises(StoreGuardError):
        await entity_index.delete_by_owner("alice")
    with pytest.raises(StoreGuardError):
        await entity_index.delete_entities(["ent_1"])
    with pytest.raises(StoreGuardError):
        await entity_index.delete_entities([])

    assert fake_client.write_calls == []


@pytest.mark.anyio
async def test_neo4j_indexer_read_only_blocks_all_write_methods() -> None:
    fake_driver = _RecordingNeo4jDriver()
    neo4j = Neo4jIndexer(driver=fake_driver, read_only=True)  # type: ignore[arg-type]

    assert neo4j.read_only is True

    with pytest.raises(StoreGuardError):
        await neo4j.merge_node("ent_1", "Alice", "PERSON")
    with pytest.raises(StoreGuardError):
        await neo4j.merge_edge("ent_1", "ent_2", "KNOWS")
    with pytest.raises(StoreGuardError):
        await neo4j.merge_document(
            doc_id="doc_1",
            title="Doc",
            acl_scope={"owner_user_id": "alice"},
            source_kind="document",
            url=None,
            fetched_at=None,
        )
    with pytest.raises(StoreGuardError):
        await neo4j.sync_document_graph(
            doc_id="doc_1",
            acl_scope={"owner_user_id": "alice"},
            entity_counts={"ent_1": 1},
            cooccurrence_counts={},
        )
    with pytest.raises(StoreGuardError):
        await neo4j.refresh_entity_props(["ent_1"])
    with pytest.raises(StoreGuardError):
        await neo4j.refresh_entity_props([])
    with pytest.raises(StoreGuardError):
        await neo4j.merge_chat_mention(
            message_id="msg_1",
            source_id="chat:1",
            thread_id="thr_1",
            entity_id="ent_1",
            acl_scope={"owner_user_id": "alice"},
            ingested_at=None,
            owner_user_id="alice",
        )
    with pytest.raises(StoreGuardError):
        await neo4j.upsert_query_answer(
            query_id="q_1",
            answer_id="a_1",
            previous_query_id=None,
            thread_id=None,
            owner_user_id="alice",
            raw_query="Who?",
            rewritten_query=None,
            answer="Alice.",
            answer_policy="grounded_only",
            source_kind="document",
            is_abstention=False,
            acl_scope={"owner_user_id": "alice"},
            ingested_at=None,
            query_entities=[],
            answer_entities=[],
            cites=[],
            web_sources=[],
        )
    with pytest.raises(StoreGuardError):
        await neo4j.delete_by_doc_id("doc_1")
    with pytest.raises(StoreGuardError):
        await neo4j.delete_orphan_entities()
    with pytest.raises(StoreGuardError):
        await neo4j.delete_chat_graph(thread_id="thr_1")
    with pytest.raises(StoreGuardError):
        await neo4j.delete_chat_graph()

    assert fake_driver.calls == []


@pytest.mark.anyio
async def test_reconciler_repair_refuses_dry_run_and_read_only_clients(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Combining dry_run and repair fails closed immediately
    with pytest.raises(StoreGuardError):
        await reconciler.run_reconciliation(repair=True, dry_run=True)

    # Even if repair=True reaches execution with read_only=True clients, writes raise StoreGuardError
    qdrant_client = _RecordingQdrantClient()
    neo4j_driver = _RecordingNeo4jDriver()
    ro_qdrant = QdrantIndexer(client=qdrant_client, read_only=True)  # type: ignore[arg-type]
    ro_entity = EntityVectorIndex(client=qdrant_client, read_only=True)  # type: ignore[arg-type]
    ro_neo4j = Neo4jIndexer(driver=neo4j_driver, read_only=True)  # type: ignore[arg-type]

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'rec_ro.db'}"
    rw_engine = get_engine(db_url, read_only=False)
    ro_engine = get_engine(db_url, read_only=True)
    await init_db(rw_engine)

    doc = Document(
        doc_id="doc_1",
        title="Doc 1",
        content="Body",
        owner_user_id="alice",
        acl_scope=ACLScope.owner("alice"),
        provenance=Provenance.from_document("corpus/1.md"),
        chunks=[],
    )

    async def fake_announce(*, read_only: bool = False) -> dict[str, Any]:
        return {}

    async def fake_verify(*, read_only: bool = False) -> None:
        return None

    async def fake_fetch_qdrant(
        _qdrant: Any,
    ) -> tuple[set[str], dict[str, dict[str, dict[str, Any]]]]:
        return {"chk_ghost"}, {"doc_1": {"chk_ghost": {"doc_checksum": "x"}}}

    async def fake_fetch_neo4j(
        _neo4j: Any,
    ) -> tuple[set[str], dict[str, set[str]], set[str], dict[str, int]]:
        return {"doc_1"}, {}, set(), {"nodes": 1, "edges": 0}

    class FakeWorker:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def drain(self) -> int:
            return 0

    monkeypatch.setattr(reconciler, "announce_database_identity", fake_announce)
    monkeypatch.setattr(reconciler, "verify_schema", fake_verify)
    monkeypatch.setattr(reconciler, "_fetch_qdrant", fake_fetch_qdrant)
    monkeypatch.setattr(reconciler, "_fetch_neo4j", fake_fetch_neo4j)
    monkeypatch.setattr(reconciler, "QdrantIndexer", lambda: ro_qdrant)
    monkeypatch.setattr(reconciler, "EntityVectorIndex", lambda: ro_entity)
    monkeypatch.setattr(reconciler, "Neo4jIndexer", lambda: ro_neo4j)
    monkeypatch.setattr(reconciler, "OutboxWorker", FakeWorker)
    monkeypatch.setattr(
        reconciler, "get_session", lambda **kw: get_session(ro_engine, read_only=True)
    )
    monkeypatch.setattr(
        reconciler.OutboxService,
        "reconcile",
        staticmethod(
            lambda **kw: _async_val(
                {"processed_pruned": 0, "pending_compacted": 0, "pending_remaining": 0}
            )
        ),
    )

    try:
        # 1. Ghost chunk on an existing doc triggers qdrant.delete_chunk -> StoreGuardError
        async def fetch_with_doc(
            *, read_only: bool = False
        ) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]], set[str]]:
            return {"doc_1": {"document": doc, "checksum": "x", "chunk_ids": set()}}, {}, set()

        monkeypatch.setattr(reconciler, "_fetch_postgres", fetch_with_doc)
        with pytest.raises(StoreGuardError):
            await reconciler.run_reconciliation(repair=True)

        # 2. Drifted doc with no ghost chunks triggers OutboxService.stage_event on ro_engine -> StoreGuardError
        async def fetch_with_missing_chunk(
            *, read_only: bool = False
        ) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]], set[str]]:
            return (
                {"doc_1": {"document": doc, "checksum": "x", "chunk_ids": {"chk_missing"}}},
                {},
                set(),
            )

        async def fetch_qdrant_empty(
            _qdrant: Any,
        ) -> tuple[set[str], dict[str, dict[str, dict[str, Any]]]]:
            return set(), {}

        monkeypatch.setattr(reconciler, "_fetch_postgres", fetch_with_missing_chunk)
        monkeypatch.setattr(reconciler, "_fetch_qdrant", fetch_qdrant_empty)
        with pytest.raises(StoreGuardError):
            await reconciler.run_reconciliation(repair=True)

        assert qdrant_client.write_calls == []
        assert neo4j_driver.calls == []
    finally:
        await ro_engine.dispose()
        await rw_engine.dispose()


def test_read_only_is_only_exposed_to_reconciler_not_api_or_settings() -> None:
    assert "read_only" not in Settings.model_fields
    assert "READ_ONLY" not in Settings.model_fields

    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        param_names = {
            param.name
            for param in (
                list(dependant.query_params)
                + list(dependant.path_params)
                + list(dependant.header_params)
            )
        }
        assert "read_only" not in param_names, f"Route {route} must not expose read_only"

    app_root = Path(__file__).resolve().parents[2] / "app"
    allowed_files = {
        app_root / "db" / "postgres.py",
        app_root / "indexing" / "neo4j_indexer.py",
        app_root / "indexing" / "qdrant_indexer.py",
        app_root / "indexing" / "reconciler.py",
    }
    for py_file in app_root.rglob("*.py"):
        if py_file in allowed_files:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "read_only":
                raise AssertionError(
                    f"Unexpected read_only=... call outside reconciler in {py_file}:{node.lineno}"
                )
