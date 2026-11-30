"""Audit #7: stale citations must not survive document deletion or ACL change."""

from collections.abc import AsyncGenerator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import (
    AnswerRecord,
    Base,
    DocumentRecord,
    MessageRecord,
    QueryRecord,
    ThreadRecord,
)
from app.db.postgres import DocumentRepository


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as db:
        yield db
    await engine.dispose()


def _citation(doc_id: str, chunk_id: str) -> dict[str, str]:
    return {
        "evidence_id": f"ev_{chunk_id}",
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "text": f"Snippet from {doc_id}",
    }


async def _seed(session: AsyncSession) -> None:
    stale = _citation("doc_stale", "chk_stale")
    current = _citation("doc_current", "chk_current")
    session.add_all(
        [
            DocumentRecord(
                doc_id="doc_stale",
                title="Stale",
                content="stale",
                source_tier=1,
                source_uri="corpus/stale.md",
                owner_user_id="usr_alice_01",
                shared_scope=None,
            ),
            DocumentRecord(
                doc_id="doc_current",
                title="Current",
                content="current",
                source_tier=1,
                source_uri="corpus/current.md",
                owner_user_id="usr_alice_01",
                shared_scope=None,
            ),
            ThreadRecord(
                thread_id="thread-stale",
                title="Stale citations",
                owner_user_id="usr_alice_01",
                shared_scope=None,
            ),
        ]
    )
    session.add(
        MessageRecord(
            message_id="msg-stale",
            thread_id="thread-stale",
            owner_user_id="usr_alice_01",
            role="assistant",
            content="An answer with two citations.",
            citations=[stale, current],
            generations=[
                {
                    "generation_id": "gen-1",
                    "content": "Older answer.",
                    "citations": [stale, current],
                }
            ],
            subgraph_nodes=["chk_stale", "chk_current"],
        )
    )
    session.add(
        QueryRecord(
            query_id="qry-stale",
            thread_id="thread-stale",
            owner_user_id="usr_alice_01",
            raw_query="Question",
            query_hash="hash",
        )
    )
    session.add(
        AnswerRecord(
            answer_id="ans-stale",
            query_id="qry-stale",
            thread_id="thread-stale",
            owner_user_id="usr_alice_01",
            content="An answer with two citations.",
            citations=[stale, current],
            evidence_ids=["ev_chk_stale", "ev_chk_current"],
        )
    )
    await session.flush()


@pytest.mark.anyio
async def test_delete_document_purges_stale_citations_from_history(
    session: AsyncSession,
) -> None:
    await _seed(session)

    assert await DocumentRepository.delete_document(
        session=session, doc_id="doc_stale"
    )
    await session.flush()

    message = (await session.execute(select(MessageRecord))).scalar_one()
    answer = (await session.execute(select(AnswerRecord))).scalar_one()

    assert [c["doc_id"] for c in message.citations] == ["doc_current"]
    assert [c["doc_id"] for c in message.generations[0]["citations"]] == [
        "doc_current"
    ]
    assert [c["doc_id"] for c in answer.citations] == ["doc_current"]
    assert answer.evidence_ids == ["ev_chk_current"]
    assert message.subgraph_nodes == ["chk_current"]


@pytest.mark.anyio
async def test_acl_change_purges_stale_citations_from_history(
    session: AsyncSession,
) -> None:
    await _seed(session)

    # A no-op ACL update must leave valid history intact.
    await DocumentRepository.update_document_acl(
        session=session,
        doc_id="doc_stale",
        owner_user_id="usr_alice_01",
        shared_scope=None,
    )
    await session.flush()
    message = (await session.execute(select(MessageRecord))).scalar_one()
    assert len(message.citations) == 2

    await DocumentRepository.update_document_acl(
        session=session,
        doc_id="doc_stale",
        owner_user_id=None,
        shared_scope="team_finance",
    )
    await session.flush()

    message = (await session.execute(select(MessageRecord))).scalar_one()
    answer = (await session.execute(select(AnswerRecord))).scalar_one()
    assert [c["doc_id"] for c in message.citations] == ["doc_current"]
    assert [c["doc_id"] for c in message.generations[0]["citations"]] == [
        "doc_current"
    ]
    assert [c["doc_id"] for c in answer.citations] == ["doc_current"]
    assert answer.evidence_ids == ["ev_chk_current"]
    assert message.subgraph_nodes == ["chk_current"]
