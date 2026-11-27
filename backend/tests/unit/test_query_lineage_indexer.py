from typing import Any

import pytest

from app.indexing.neo4j_indexer import Neo4jIndexer


class _FakeSession:
    def __init__(self, queries: list[str]) -> None:
        self.queries = queries

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def run(self, cypher: str, **params: Any) -> None:
        self.queries.append(cypher)


class _FakeDriver:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def session(self, database: str | None = None) -> _FakeSession:
        return _FakeSession(self.queries)


@pytest.mark.asyncio
async def test_answer_citations_do_not_create_ghost_documents() -> None:
    driver = _FakeDriver()
    indexer = Neo4jIndexer(driver=driver)  # type: ignore[arg-type]

    await indexer.upsert_query_answer(
        query_id="q_missing_doc",
        answer_id="a_missing_doc",
        previous_query_id=None,
        thread_id="thread_1",
        owner_user_id="alice",
        raw_query="What protects the gateway?",
        rewritten_query=None,
        answer="An Aurora Key protects it.",
        answer_policy="grounded_only",
        source_kind="docs",
        is_abstention=False,
        acl_scope=None,
        ingested_at=None,
        query_entities=[],
        answer_entities=[],
        cites=[{"source_id": "doc_already_deleted", "source_kind": "document"}],
        web_sources=[],
    )

    cites_queries = [cypher for cypher in driver.queries if "CITES" in cypher]
    assert cites_queries
    assert all("MERGE (d:Document" not in cypher for cypher in cites_queries)
    assert all("MATCH (d:Document {doc_id: $source_id})" in cypher for cypher in cites_queries)
