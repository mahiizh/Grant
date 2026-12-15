from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import query as query_route
from app.db.models import Base
from app.db.postgres import get_db_session
from app.main import app
from app.orchestration.budget import AskBudgetExceededError
from tests.fakes.hermetic import build_hermetic_orchestrator, load_corpus_chunks

SECRET = "BOOM secret_token SELECT * FROM private_users /srv/secrets/token.pem"
LEAK_MARKERS = ("boom", "secret_token", "select", "private_users", "/srv", "token.pem")


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def client(
    db_session: AsyncSession,
    tmp_corpus_dir: Path,
) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = override_get_db
    previous_orchestrator = query_route.get_orchestrator()
    orchestrator = build_hermetic_orchestrator(load_corpus_chunks(tmp_corpus_dir))[0]
    query_route.set_orchestrator(orchestrator)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"X-Dev-User": "admin"},
        ) as ac:
            yield ac
    finally:
        query_route.set_orchestrator(previous_orchestrator)
        app.dependency_overrides.clear()


@pytest.fixture
async def thread_id(client: AsyncClient) -> str:
    response = await client.post("/api/v1/threads", json={"title": "Error tests"})
    assert response.status_code == 201
    return response.json()["thread_id"]


def _raise_secret(**_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
    async def run() -> dict[str, Any]:
        raise RuntimeError(SECRET)

    return run()


def _raise_budget(**_kwargs: Any) -> AsyncIterator[dict[str, Any]]:
    async def run() -> dict[str, Any]:
        raise AskBudgetExceededError(SECRET)

    return run()


def _assert_no_leak(text: str) -> None:
    lowered = text.lower()
    assert not any(marker in lowered for marker in LEAK_MARKERS), text


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    import json

    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.strip().split("\n\n"):
        event_name = ""
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line.removeprefix("event: ").strip()
            elif line.startswith("data: "):
                data = line.removeprefix("data: ").strip()
        if event_name and data:
            events.append((event_name, json.loads(data)))
    return events


@pytest.mark.anyio
async def test_query_json_exception_is_sanitized(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("ERROR")
    monkeypatch.setattr(query_route.get_orchestrator(), "run", _raise_secret)

    response = await client.post("/api/v1/query", json={"query": "What changed?"})

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "internal_error"
    _assert_no_leak(response.text)
    assert SECRET in caplog.text
    assert "trace_id=" in caplog.text


@pytest.mark.anyio
async def test_query_stream_exception_event_is_sanitized(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("ERROR")
    monkeypatch.setattr(query_route.get_orchestrator(), "run", _raise_secret)

    response = await client.post("/api/v1/query/stream", json={"query": "What changed?"})

    assert response.status_code == 200
    error_payloads = [payload for event, payload in _sse_events(response.text) if event == "error"]
    assert error_payloads
    assert error_payloads[-1]["detail"]["code"] == "internal_error"
    _assert_no_leak(response.text)
    assert SECRET in caplog.text
    assert "trace_id=" in caplog.text


@pytest.mark.anyio
async def test_query_budget_exception_uses_stable_code(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(query_route.get_orchestrator(), "run", _raise_budget)

    response = await client.post("/api/v1/query", json={"query": "What changed?"})

    assert response.status_code == 504
    assert response.json()["detail"]["code"] == "ask_budget_exceeded"
    _assert_no_leak(response.text)
    assert "ask request" not in response.text.lower()
    assert "45s" not in response.text


@pytest.mark.anyio
async def test_thread_json_exception_is_sanitized(
    client: AsyncClient,
    thread_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("ERROR")
    monkeypatch.setattr(query_route.get_orchestrator(), "run", _raise_secret)

    response = await client.post(
        f"/api/v1/threads/{thread_id}/messages", json={"content": "What changed?"}
    )

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "internal_error"
    _assert_no_leak(response.text)
    assert SECRET in caplog.text
    assert "trace_id=" in caplog.text


@pytest.mark.anyio
async def test_thread_stream_exception_event_is_sanitized(
    client: AsyncClient,
    thread_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("ERROR")
    monkeypatch.setattr(query_route.get_orchestrator(), "run", _raise_secret)

    response = await client.post(
        f"/api/v1/threads/{thread_id}/messages",
        json={"content": "What changed?"},
        headers={"Accept": "text/event-stream"},
    )

    assert response.status_code == 200
    error_payloads = [payload for event, payload in _sse_events(response.text) if event == "error"]
    assert error_payloads
    assert error_payloads[-1]["detail"]["code"] == "internal_error"
    _assert_no_leak(response.text)
    assert SECRET in caplog.text
    assert "trace_id=" in caplog.text


@pytest.mark.anyio
async def test_thread_global_handler_sanitizes_dependency_exception(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("ERROR")

    async def failing_session() -> AsyncGenerator[AsyncSession, None]:
        raise RuntimeError(SECRET)
        yield  # pragma: no cover - keeps this an async generator

    app.dependency_overrides[get_db_session] = failing_session
    try:
        response = await client.get("/api/v1/threads")
    finally:

        async def working_session() -> AsyncGenerator[AsyncSession, None]:
            async with async_sessionmaker(
                bind=create_async_engine("sqlite+aiosqlite:///:memory:")
            )() as session:
                yield session

        app.dependency_overrides[get_db_session] = working_session

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "internal_error"
    _assert_no_leak(response.text)
    assert SECRET in caplog.text
    assert "trace_id=" in caplog.text
