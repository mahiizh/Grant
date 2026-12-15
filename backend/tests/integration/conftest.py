import asyncio
import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path

import pytest
from neo4j import AsyncGraphDatabase
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import text

from app.core.config import get_settings
from app.db.models import Base
from app.db.postgres import get_engine


def _run_integration_migrations() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["POSTGRES_DB"] = get_settings().POSTGRES_DB
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(backend_dir),
        env=env,
        check=True,
    )


async def _prepare_integration_stores() -> None:
    """Reset only the isolated test stores before live integration tests."""
    settings = get_settings()

    qdrant = AsyncQdrantClient(
        url=f"http://{settings.QDRANT_HOST}:{settings.QDRANT_PORT}",
        check_compatibility=False,
    )
    try:
        for name in (settings.QDRANT_COLLECTION, settings.QDRANT_ENTITY_COLLECTION):
            if await qdrant.collection_exists(name):
                await qdrant.delete_collection(name)

        await qdrant.create_collection(
            collection_name=settings.QDRANT_COLLECTION,
            vectors_config={
                "dense": models.VectorParams(
                    size=settings.EMBEDDING_DIM,
                    distance=models.Distance.COSINE,
                )
            },
            sparse_vectors_config={"sparse": models.SparseVectorParams()},
        )
        await qdrant.create_collection(
            collection_name=settings.QDRANT_ENTITY_COLLECTION,
            vectors_config=models.VectorParams(
                size=settings.EMBEDDING_DIM,
                distance=models.Distance.COSINE,
            ),
        )
    finally:
        await qdrant.close()

    neo4j = AsyncGraphDatabase.driver(
        settings.NEO4J_URI,
        auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
    )
    try:
        async with neo4j.session(database=settings.NEO4J_DATABASE) as session:
            await session.run("MATCH (n) DETACH DELETE n")
    finally:
        await neo4j.close()

    engine = get_engine()
    async with engine.connect() as conn:
        version_table = (
            await conn.execute(text("select to_regclass('public.alembic_version')"))
        ).scalar()
        docs_table = (await conn.execute(text("select to_regclass('public.documents')"))).scalar()
    if version_table is None and docs_table is not None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await asyncio.to_thread(_run_integration_migrations)

    async with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(table.delete())


@pytest.fixture(scope="session", autouse=True)
def integration_stores() -> Generator[None, None, None]:
    """Guarantee integration tests never observe leftovers from another run."""
    asyncio.run(_prepare_integration_stores())
    yield
