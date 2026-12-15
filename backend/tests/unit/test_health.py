import pytest
from fastapi.testclient import TestClient


def test_root_endpoint(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "online"
    assert "GraphRAG" in data["name"]


def test_root_health_compatibility_alias(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code in (200, 503)
    data = response.json()
    assert data["status"] in ("ok", "degraded")
    assert "components" in data


def test_health_liveness(client: TestClient) -> None:
    response = client.get("/api/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_readiness(client: TestClient) -> None:
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "configured_stores" in data
    assert data["configured_stores"]["postgres"] is True
    assert data["configured_stores"]["qdrant"] is True
    assert data["configured_stores"]["neo4j"] is True
    assert data["configured_stores"]["redis"] is True


def test_api_v1_health_prefix(client: TestClient) -> None:
    response = client.get("/api/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_system_health_endpoint(client: TestClient) -> None:
    """System health returns 200 (ok) when all stores are reachable or 503 (degraded)
    when any store is down. The shape must always include all four components."""
    response = client.get("/api/v1/health")
    # 200 (healthy) or 503 (degraded) — both are valid without Docker.
    assert response.status_code in (200, 503)
    data = response.json()
    assert data["status"] in ("ok", "degraded")
    assert "components" in data
    assert "postgres" in data["components"]
    assert "qdrant" in data["components"]
    assert "neo4j" in data["components"]
    assert "redis" in data["components"]


def test_api_v1_system_health_endpoint(client: TestClient) -> None:
    """Alias for the system health check — asserts shape only, not store liveness."""
    response = client.get("/api/v1/health")
    assert response.status_code in (200, 503)
    data = response.json()
    assert data["status"] in ("ok", "degraded")
    assert "components" in data


@pytest.mark.integration
def test_system_health_all_stores_up(client: TestClient) -> None:
    """Requires Docker (postgres:5433, qdrant:6333, neo4j:7687, redis:6379)."""
    response = client.get("/api/v1/health")
    if response.status_code == 503:
        pytest.skip("Docker stores are offline (health returned 503 degraded)")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.anyio
async def test_health_probes_enforce_timeout_and_close_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: hung Postgres/Neo4j/Redis probes time out cleanly and close drivers."""
    import asyncio
    from contextlib import asynccontextmanager

    from app.api.routes import health as health_route

    monkeypatch.setattr(health_route, "HEALTH_PROBE_TIMEOUT_SECONDS", 0.05)

    # Hung Postgres
    class HangingEngine:
        @asynccontextmanager
        async def connect(self):  # type: ignore[no-untyped-def]
            await asyncio.sleep(1.0)
            yield None

    monkeypatch.setattr(health_route, "get_engine", lambda: HangingEngine())
    pg = await health_route.check_postgres()
    assert pg.status == "unhealthy"
    assert "timed out" in (pg.error or "").lower()

    # Hung Neo4j
    neo_closed = {"closed": False}

    class HangingNeo4jDriver:
        @asynccontextmanager
        async def session(self, **_kwargs: object):  # type: ignore[no-untyped-def]
            await asyncio.sleep(1.0)
            yield None

        async def close(self) -> None:
            neo_closed["closed"] = True

    monkeypatch.setattr(
        health_route.AsyncGraphDatabase,
        "driver",
        lambda *_a, **_kw: HangingNeo4jDriver(),
    )
    neo = await health_route.check_neo4j()
    assert neo.status == "unhealthy"
    assert "timed out" in (neo.error or "").lower()
    assert neo_closed["closed"] is True

    # Hung Redis
    redis_closed = {"closed": False}

    class HangingRedis:
        async def ping(self) -> bool:
            await asyncio.sleep(1.0)
            return True

        async def aclose(self) -> None:
            redis_closed["closed"] = True

    monkeypatch.setattr(health_route.aioredis, "from_url", lambda *_a, **_kw: HangingRedis())
    rd = await health_route.check_redis()
    assert rd.status == "unhealthy"
    assert "timed out" in (rd.error or "").lower()
    assert redis_closed["closed"] is True


@pytest.mark.anyio
async def test_metrics_overview_closes_qdrant_and_neo4j_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 8: get_overview_metrics closes QdrantIndexer and Neo4jIndexer in finally."""
    from contextlib import asynccontextmanager

    from app.api.routes import metrics as metrics_route

    closed: list[str] = []

    class DummyResult:
        def scalar(self) -> int:
            return 0

        def scalars(self) -> "DummyResult":
            return self

        def all(self) -> list[None]:
            return []

    class DummySession:
        async def execute(self, _stmt: object) -> DummyResult:
            return DummyResult()

    @asynccontextmanager
    async def dummy_get_session():  # type: ignore[no-untyped-def]
        yield DummySession()

    class StubQdrant:
        async def count(self) -> int:
            return 4

        async def close(self) -> None:
            closed.append("qdrant")

    class StubNeo4j:
        async def count_nodes(self) -> int:
            raise RuntimeError("neo4j failure")

        async def count_edges(self) -> int:
            return 0

        async def close(self) -> None:
            closed.append("neo4j")

    monkeypatch.setattr(metrics_route, "get_session", dummy_get_session)
    monkeypatch.setattr(metrics_route, "QdrantIndexer", StubQdrant)
    monkeypatch.setattr(metrics_route, "Neo4jIndexer", StubNeo4j)

    with pytest.raises(RuntimeError, match="neo4j failure"):
        await metrics_route.get_overview_metrics()

    assert closed == ["qdrant", "neo4j"]
