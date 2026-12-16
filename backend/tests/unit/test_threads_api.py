from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import query as query_route
from app.core.acl import ACLScope
from app.core.config import get_settings
from app.db.models import (
    Base,
    EntityMentionRecord,
    EntityRecord,
    MessageRecord,
    OutboxEventRecord,
)
from app.db.outbox import OutboxEventType
from app.db.postgres import get_db_session
from app.main import app
from tests.fakes.hermetic import build_hermetic_orchestrator, load_corpus_chunks

OWNER_B = "usr_bob_02"
SHARED_SCOPE = "shared-operations"
REDACTED_ANSWER = "This answer used sources you don't have access to."


@pytest.fixture
async def test_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        yield session

    await engine.dispose()


@pytest.fixture
async def client(
    test_session: AsyncSession,
    tmp_corpus_dir: Path,
) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield test_session

    app.dependency_overrides[get_db_session] = override_get_db

    previous_orchestrator = query_route.get_orchestrator()
    orchestrator = build_hermetic_orchestrator(load_corpus_chunks(tmp_corpus_dir))[0]
    query_route.set_orchestrator(orchestrator)

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(
            transport=transport, base_url="http://test", headers={"X-Dev-User": "admin"}
        ) as ac:
            yield ac
    finally:
        query_route.set_orchestrator(previous_orchestrator)
        app.dependency_overrides.clear()


@pytest.mark.anyio
async def test_threads_crud_and_messages(client: AsyncClient) -> None:
    # 1. Create thread
    res = await client.post(
        "/api/v1/threads",
        json={"title": "Investigation INC-04", "shared_scope": "shared-operations"},
    )
    assert res.status_code == 201
    thread_data = res.json()
    thread_id = thread_data["thread_id"]
    assert thread_data["title"] == "Investigation INC-04"
    assert thread_data["shared_scope"] == "shared-operations"
    assert thread_data["messages"] == []

    # 2. List threads
    res = await client.get("/api/v1/threads")
    assert res.status_code == 200
    threads_list = res.json()
    assert any(t["thread_id"] == thread_id for t in threads_list)

    # 3. Patch thread (rename)
    res = await client.patch(
        f"/api/v1/threads/{thread_id}", json={"title": "Renamed Investigation"}
    )
    assert res.status_code == 200
    assert res.json()["title"] == "Renamed Investigation"

    # 4. Post message Turn 1
    res = await client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={
            "content": "Why did the outbox service fail to sync state to PostgreSQL for Alice Chen's team?"
        },
    )
    assert res.status_code == 200
    turn1 = res.json()
    assert turn1["role"] == "assistant"
    assert turn1["trace_id"] is not None
    assert len(turn1["citations"]) > 0
    assert any(s["id"] == "condense" for s in turn1["pipeline_stages"])
    # Step 5: immediate response carries all four answer-metadata fields.
    assert turn1["source"] in {"docs", "web", "model", "abstain"}
    assert isinstance(turn1["answer_path"], list) and turn1["answer_path"]
    assert isinstance(turn1["top_score"], float)
    assert isinstance(turn1["stage_timings_ms"], dict)
    # Thread turns record query/answer history exactly like /query does.
    history_calls = getattr(query_route.get_orchestrator().query_history, "calls", [])
    assert len(history_calls) == 1
    assert turn1["query_id"] == history_calls[0]["query_id"]
    assert turn1["answer_id"] == history_calls[0]["answer_id"]

    # 5. Post message Turn 2 (with pronouns)
    res = await client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={"content": "How did they fix it?"},
    )
    assert res.status_code == 200
    turn2 = res.json()
    assert "they" not in turn2["rewritten_query"].lower()
    assert "data platform team" in turn2["rewritten_query"].lower()
    assert "postgresql" in turn2["rewritten_query"].lower()
    assert turn2["trace_id"] != turn1["trace_id"]
    asst_msg_id_2 = turn2["message_id"]

    # 6. Feedback 👍/👎
    res = await client.post(
        f"/api/v1/threads/{thread_id}/messages/{asst_msg_id_2}/feedback",
        json={"feedback": "up", "note": "Resolved pronouns cleanly"},
    )
    assert res.status_code == 200
    assert res.json()["feedback"] == "up"
    assert res.json()["feedback_note"] == "Resolved pronouns cleanly"

    # 7. Add to golden dataset
    res = await client.post(
        f"/api/v1/threads/{thread_id}/messages/{asst_msg_id_2}/golden",
        json={"category": "multi_turn"},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "added"
    assert "eval_candidate_" in res.json()["golden_id"]

    # 8. Get thread details
    res = await client.get(f"/api/v1/threads/{thread_id}")
    assert res.status_code == 200
    detail = res.json()
    assert len(detail["messages"]) >= 4  # 2 user msgs + 2 assistant msgs
    # Metadata must round-trip through MessageRecord.answer_metadata.
    asst_messages = [m for m in detail["messages"] if m["role"] == "assistant"]
    assert asst_messages
    for msg in asst_messages:
        assert msg["source"] in {"docs", "model", "abstain"}
        assert isinstance(msg["answer_path"], list) and msg["answer_path"]
        assert isinstance(msg["top_score"], float)
        assert isinstance(msg["stage_timings_ms"], dict)

    # 9. Delete thread
    res = await client.delete(f"/api/v1/threads/{thread_id}")
    assert res.status_code == 200
    assert res.json()["deleted"] is True

    # Confirm 404 after delete
    res = await client.get(f"/api/v1/threads/{thread_id}")
    assert res.status_code == 404


@pytest.mark.anyio
async def test_shared_member_sees_exact_redacted_answer_placeholder(
    client: AsyncClient, test_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owner-only answer in a shared thread is redacted for other members."""
    monkeypatch.setitem(
        get_settings().DEV_USERS,
        "carol",
        {
            "user_id": "usr_carol_06",
            "name": "Carol Shared Member",
            "shared_scopes": [SHARED_SCOPE],
        },
    )
    response = await client.post(
        "/api/v1/threads",
        headers={"X-Dev-User": "bob"},
        json={"title": "Shared investigation", "shared_scope": SHARED_SCOPE},
    )
    assert response.status_code == 201
    thread_id = response.json()["thread_id"]

    private_answer = "CoreBanking ledger balance is 42."
    test_session.add(
        MessageRecord(
            message_id="msg-shared-secret",
            thread_id=thread_id,
            owner_user_id=OWNER_B,
            role="assistant",
            content=private_answer,
            raw_query="What is the balance?",
            rewritten_query="What is the CoreBanking balance?",
            citations=[
                {
                    "chunk_id": "chunk-private",
                    "doc_id": "doc-private-alice",
                    "text": private_answer,
                    "score": 1.0,
                    "retrieval_method": "vector",
                }
            ],
            subgraph_nodes=["CoreBanking", "doc-private-alice"],
            answer_metadata={
                "answer_scope": ACLScope.owner(OWNER_B).model_dump(mode="json"),
                "source": "docs",
                "answer_path": ["docs"],
                "top_score": 1.0,
                "stage_timings_ms": {},
            },
        )
    )
    await test_session.commit()
    test_session.expire_all()

    # Positive control: the owner still sees the complete answer.
    owner_response = await client.get(f"/api/v1/threads/{thread_id}", headers={"X-Dev-User": "bob"})
    assert owner_response.status_code == 200
    owner_message = next(
        m for m in owner_response.json()["messages"] if m["message_id"] == "msg-shared-secret"
    )
    assert owner_message["content"] == private_answer
    assert owner_message["citations"][0]["text"] == private_answer

    shared_response = await client.get(
        f"/api/v1/threads/{thread_id}", headers={"X-Dev-User": "carol"}
    )
    assert shared_response.status_code == 200
    shared_message = next(
        m for m in shared_response.json()["messages"] if m["message_id"] == "msg-shared-secret"
    )
    assert shared_message["content"] == REDACTED_ANSWER
    assert shared_message["citations"] == []
    assert shared_message["subgraph_nodes"] == []
    assert shared_message["answer_path"] == []

    preview_response = await client.get("/api/v1/threads", headers={"X-Dev-User": "carol"})
    assert preview_response.status_code == 200
    preview = next(t for t in preview_response.json() if t["thread_id"] == thread_id)["preview"]
    assert preview == REDACTED_ANSWER


class RecordingEntityIndex:
    """In-memory entity vector index that records every upsert payload."""

    def __init__(self) -> None:
        self.upserts: list[dict[str, Any]] = []

    async def search_similar(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def upsert_entity(self, **kwargs: Any) -> None:
        self.upserts.append(dict(kwargs))

    async def close(self) -> None:
        return None


@pytest.mark.anyio
async def test_unverified_answer_is_not_staged_as_graph_facts(
    client: AsyncClient,
    test_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unverified answers must not create entity nodes, mentions, vectors or seeds."""
    import app.indexing.qdrant_indexer as qdrant_indexer

    fake_index = RecordingEntityIndex()
    monkeypatch.setattr(qdrant_indexer, "EntityVectorIndex", lambda: fake_index)

    orchestrator = query_route.get_orchestrator()
    original_run = orchestrator.run

    async def unverified_run(**kwargs: Any) -> dict[str, Any]:
        state = dict(await original_run(**kwargs))
        state.update(
            {
                "answer": "ZephyrLedger is now active.",
                "source_kind": "unverified",
                "evidence": [],
                "citations": [],
            }
        )
        return state

    monkeypatch.setattr(orchestrator, "run", unverified_run)

    created = await client.post("/api/v1/threads", json={"title": "Unverified answer"})
    assert created.status_code == 201
    thread_id = created.json()["thread_id"]

    response = await client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={"content": "What changed today?"},
    )
    assert response.status_code == 200
    answer_id = response.json()["message_id"]

    entity_rows = (
        (
            await test_session.execute(
                select(EntityRecord).where(EntityRecord.canonical_name == "ZephyrLedger")
            )
        )
        .scalars()
        .all()
    )
    mention_rows = (
        (
            await test_session.execute(
                select(EntityMentionRecord).where(
                    EntityMentionRecord.surface_form == "ZephyrLedger"
                )
            )
        )
        .scalars()
        .all()
    )
    outbox_events = (
        (
            await test_session.execute(
                select(OutboxEventRecord).where(OutboxEventRecord.aggregate_id == answer_id)
            )
        )
        .scalars()
        .all()
    )

    assert entity_rows == []
    assert mention_rows == []
    assert fake_index.upserts == []
    assert not any(
        event.event_type == OutboxEventType.CHAT_GRAPH_UPSERTED.value for event in outbox_events
    )


@pytest.mark.anyio
async def test_send_message_forwards_retrieval_flags_and_measured_stage_timings(
    client: AsyncClient,
    test_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 1 & 3: streaming & non-streaming forward mode/cache/rerank and never emit 312/hardcoded stage durations."""
    from contextlib import asynccontextmanager

    from app.api.routes import threads as threads_route

    @asynccontextmanager
    async def override_get_session():  # type: ignore[no-untyped-def]
        yield test_session

    monkeypatch.setattr(threads_route, "get_session", override_get_session)

    orchestrator = query_route.get_orchestrator()
    captured_calls: list[dict[str, Any]] = []
    original_run = orchestrator.run

    async def spy_run(**kwargs: Any) -> dict[str, Any]:
        captured_calls.append(dict(kwargs))
        state = dict(await original_run(**kwargs))
        # Simulate cached turn with no LLM tokens and partial stage timings.
        state.update(
            {
                "is_cached": True,
                "tokens": None,
                "stage_timings_ms": {"cache": 1.25},
                "latency_ms": 2.5,
                "cost_usd": 0.0,
            }
        )
        return state

    monkeypatch.setattr(orchestrator, "run", spy_run)

    created = await client.post("/api/v1/threads", json={"title": "Forwarding test"})
    assert created.status_code == 201
    thread_id = created.json()["thread_id"]

    # Non-streaming
    res = await client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={
            "content": "What does PostgreSQL store?",
            "retrieval_mode": "graph",
            "use_cache": False,
            "use_rerank": False,
        },
    )
    assert res.status_code == 200
    msg = res.json()
    assert msg["tokens"] is None
    stages = {s["id"]: s["duration_ms"] for s in msg["pipeline_stages"]}
    assert stages["cache"] == 1.25
    assert stages["condense"] is None
    assert stages["synthesize"] is None
    assert captured_calls[0]["retrieval_mode"] == "graph"
    assert captured_calls[0]["use_cache"] is False
    assert captured_calls[0]["use_rerank"] is False

    # Streaming SSE
    stream_res = await client.post(
        f"/api/v1/threads/{thread_id}/messages?stream=true",
        json={
            "content": "What does Qdrant store?",
            "retrieval_mode": "vector",
            "use_cache": True,
            "use_rerank": False,
        },
    )
    assert stream_res.status_code == 200
    assert captured_calls[1]["retrieval_mode"] == "vector"
    assert captured_calls[1]["use_cache"] is True
    assert captured_calls[1]["use_rerank"] is False
    assert '"tokens": null' in stream_res.text


@pytest.mark.anyio
async def test_thread_update_and_delete_restricted_to_owner_and_unshare_allows_empty_string(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 7: shared members cannot PATCH/DELETE owner's thread (403); owner can unshare via empty string."""
    monkeypatch.setitem(
        get_settings().DEV_USERS,
        "carol",
        {
            "user_id": "usr_carol_06",
            "name": "Carol Shared Member",
            "shared_scopes": [SHARED_SCOPE],
        },
    )
    created = await client.post(
        "/api/v1/threads",
        headers={"X-Dev-User": "bob"},
        json={"title": "Bob shared thread", "shared_scope": SHARED_SCOPE},
    )
    assert created.status_code == 201
    thread_id = created.json()["thread_id"]

    # Shared member (carol) can read, but gets 403 Forbidden on PATCH and DELETE
    assert (
        await client.get(f"/api/v1/threads/{thread_id}", headers={"X-Dev-User": "carol"})
    ).status_code == 200

    res_patch = await client.patch(
        f"/api/v1/threads/{thread_id}",
        headers={"X-Dev-User": "carol"},
        json={"title": "Hijacked title"},
    )
    assert res_patch.status_code == 403

    res_del = await client.delete(
        f"/api/v1/threads/{thread_id}",
        headers={"X-Dev-User": "carol"},
    )
    assert res_del.status_code == 403

    # Owner can unshare with shared_scope == "" without check_scope("") raising 403
    unshare = await client.patch(
        f"/api/v1/threads/{thread_id}",
        headers={"X-Dev-User": "bob"},
        json={"shared_scope": ""},
    )
    assert unshare.status_code == 200
    assert unshare.json()["shared_scope"] is None


@pytest.mark.anyio
async def test_delete_thread_closes_outbox_worker_clients(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 8: delete_thread closes worker qdrant, neo4j, and entity_indexer clients."""
    import app.indexing.outbox_worker as worker_mod

    closed: list[str] = []

    class RecordingClient:
        def __init__(self, name: str) -> None:
            self._name = name

        async def close(self) -> None:
            closed.append(self._name)

    class StubWorker:
        def __init__(self) -> None:
            self.qdrant = RecordingClient("qdrant")
            self.neo4j = RecordingClient("neo4j")
            self.entity_indexer = RecordingClient("entity_indexer")

        async def drain(self) -> int:
            return 0

    monkeypatch.setattr(worker_mod, "OutboxWorker", StubWorker)

    created = await client.post("/api/v1/threads", json={"title": "Disposable"})
    assert created.status_code == 201
    thread_id = created.json()["thread_id"]

    deleted = await client.delete(f"/api/v1/threads/{thread_id}")
    assert deleted.status_code == 200
    assert closed == ["qdrant", "neo4j", "entity_indexer"]


@pytest.mark.anyio
async def test_get_thread_tolerates_legacy_web_message_rows(
    client: AsyncClient,
    test_session: AsyncSession,
) -> None:
    """Legacy messages persisted with source_kind='web' or nullable citation fields must not 500."""
    from app.db.models import MessageRecord

    created = await client.post("/api/v1/threads", json={"title": "Legacy web thread"})
    assert created.status_code == 201
    thread_id = created.json()["thread_id"]

    test_session.add(
        MessageRecord(
            message_id="msg_legacy_web_1",
            thread_id=thread_id,
            owner_user_id="usr_alice_01",
            role="assistant",
            content="Legacy answer fetched before web grounding removal.",
            route="web",
            source_kind="web",
            citations=[
                {
                    "chunk_id": None,
                    "doc_id": None,
                    "text": None,
                    "score": None,
                    "retrieval_method": None,
                }
            ],
            pipeline_stages=[{"id": None, "label": None, "status": None}],
        )
    )
    await test_session.commit()

    resp = await client.get(f"/api/v1/threads/{thread_id}")
    assert resp.status_code == 200
    detail = resp.json()
    assert len(detail["messages"]) == 1
    msg = detail["messages"][0]
    assert msg["source_kind"] == "unverified"
    assert msg["source"] == "unverified"
    assert msg["citations"][0]["chunk_id"] == ""
    assert msg["pipeline_stages"][0]["status"] == "completed"
