import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from app.web_grounding.web import GraspreachWebClient


class FakeRouter:
    def __init__(self) -> None:
        self.search_calls = 0
        self.read_calls = 0

    def search(self, request: Any) -> Any:
        self.search_calls += 1
        return SimpleNamespace(
            provider="fake",
            items=[
                SimpleNamespace(
                    url="https://example.test/page",
                    title="Example page",
                    snippet="Example snippet",
                )
            ],
        )

    def read(self, request: Any) -> Any:
        self.read_calls += 1
        return SimpleNamespace(
            url=request.url,
            title="Example page",
            markdown="A useful page body.",
            extracted_at="2026-01-01T00:00:00Z",
            provider="fake",
        )


@pytest.fixture
def fake_graspreach(monkeypatch: pytest.MonkeyPatch) -> tuple[GraspreachWebClient, FakeRouter]:
    module = ModuleType("graspreach")
    module.SearchRequest = lambda **kwargs: SimpleNamespace(**kwargs)  # type: ignore[attr-defined]
    module.FetchRequest = lambda **kwargs: SimpleNamespace(**kwargs)  # type: ignore[attr-defined]
    router = FakeRouter()
    module.build_default_router = lambda: router  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "graspreach", module)

    client = GraspreachWebClient()

    def _no_subprocess(*args: Any, **kwargs: Any) -> None:
        pytest.fail("graspreach subprocess fallback must not be used")

    monkeypatch.setattr(client, "_subprocess_json", _no_subprocess)
    return client, router


@pytest.mark.asyncio
async def test_search_uses_in_process_router(fake_graspreach: tuple[GraspreachWebClient, FakeRouter]) -> None:
    client, router = fake_graspreach

    items = await client.search("What protects the gateway?")

    assert router.search_calls == 1
    assert [item.url for item in items] == ["https://example.test/page"]
    assert items[0].provider == "fake"


@pytest.mark.asyncio
async def test_read_uses_in_process_router(fake_graspreach: tuple[GraspreachWebClient, FakeRouter]) -> None:
    client, router = fake_graspreach

    page = await client.read("https://example.test/page")

    assert router.read_calls == 1
    assert page.text == "A useful page body."
    assert page.provider == "fake"
