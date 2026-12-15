"""Phase B: deterministic abstention caching tests (failing-first)."""

from datetime import UTC, datetime

import pytest

from app.core.acl import ACLScope
from app.domain import Chunk, Provenance
from app.llm.gateway import ModelResponse, ModelUsage
from tests.fakes.fake_gateway import FakeModelGateway
from tests.fakes.hermetic import build_hermetic_orchestrator


def _chunk(
    chunk_id: str,
    doc_id: str,
    text: str,
    *,
    owner_user_id: str | None = None,
    shared_scope: str | None = None,
) -> Chunk:
    if shared_scope:
        scope = ACLScope.shared(shared_scope)
    elif owner_user_id:
        scope = ACLScope.owner(owner_user_id)
    else:
        scope = ACLScope.public()
    return Chunk(
        chunk_id=chunk_id,
        doc_id=doc_id,
        index=0,
        text=text,
        owner_user_id=owner_user_id,
        acl_scope=scope,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
        provenance=Provenance.from_document(f"user_docs/{doc_id}.md"),
    )


class _NoCitationGateway(FakeModelGateway):
    async def complete(
        self,
        prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
        max_tokens: int = 800,
        temperature: float = 0.1,
        mock_response: str | None = None,
    ) -> ModelResponse:
        content = "This answer has no citations and should be rejected by the guard."
        usage = ModelUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20, cost_usd=0.0001)
        self._total_spent_usd += usage.cost_usd
        self._total_calls += 1
        return ModelResponse(content=content, model=model or self.default_model, usage=usage)


@pytest.mark.anyio
async def test_no_evidence_abstention_cached_and_skips_retrieval_rerank_llm() -> None:
    orchestrator, _ = build_hermetic_orchestrator([])  # no evidence -> abstain node
    q = "What is the latency owner for AtlasCache?"

    first = await orchestrator.run(
        query=q, acl_scope=ACLScope.public(), answer_policy="grounded_only"
    )
    assert first["is_abstention"] is True
    assert first.get("is_cached") is False

    second = await orchestrator.run(
        query=q, acl_scope=ACLScope.public(), answer_policy="grounded_only"
    )
    assert second.get("is_cached") is True
    assert second["is_abstention"] is True
    assert second.get("citations_valid") is True
    # should skip retrieval/rerank/llm
    span_names = [s.get("name", "") for s in second.get("spans", [])]
    assert not any("Retrieval" in n for n in span_names)
    assert not any("Rerank" in n or "rerank" in n.lower() for n in span_names)
    assert not any("generate" in n.lower() or n == "LLM: generate cited answer" for n in span_names)
    # telemetry marker
    assert second.get("cache_hit_kind") == "abstention" or any(
        "abstention" in str(s.get("meta", "")).lower()
        or "abstention" in str(s.get("name", "")).lower()
        for s in second.get("spans", [])
        if s.get("status") in {"hit", "hit_abstention"}
    )


@pytest.mark.anyio
async def test_citation_failure_guard_abstention_never_cached() -> None:
    from app.domain import Evidence
    from app.domain import Provenance as _Prov

    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "c1", "d1", "AtlasCache is a public service described as the query result cache."
            ),
        ]
    )
    orchestrator.gateway = _NoCitationGateway()

    # Force evidence so we exercise generation->citation-guard path, not no-evidence abstain.
    async def _fake_search(*args, **kwargs):
        return [
            Evidence(
                chunk_id="c1",
                doc_id="d1",
                text="AtlasCache is a public service described as the query result cache.",
                score=0.9,
                retrieval_method="hybrid",
                provenance=_Prov.from_document("user_docs/d1.md"),
                acl_scope=ACLScope.public(),
            )
        ]

    orchestrator.hybrid_retriever.search = _fake_search  # type: ignore[method-assign]
    q = "What is AtlasCache described as?"

    first = await orchestrator.run(
        query=q, acl_scope=ACLScope.public(), answer_policy="grounded_only"
    )
    second = await orchestrator.run(
        query=q, acl_scope=ACLScope.public(), answer_policy="grounded_only"
    )

    assert first["is_abstention"] is True
    assert second["is_abstention"] is True
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0
    # both requests ran full generation path - gateway called twice
    assert orchestrator.gateway._total_calls >= 2
    assert any(
        "generat" in s.get("name", "").lower() or "llm" in s.get("name", "").lower()
        for s in first.get("spans", [])
    )


@pytest.mark.anyio
async def test_abstention_cache_cross_scope_acl_safety() -> None:
    # Alice-only content
    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "a1",
                "doc_alice",
                "AliceLedger is owner-private reconciliation ledger. PERF_PRIVATE_ALICE_SENTINEL",
                owner_user_id="usr_alice_01",
            ),
        ]
    )
    q = "What is AliceLedger described as?"

    # Denied user (Bob) gets abstention and it may be cached for Bob's scope
    bob_scope = ACLScope.owner("usr_bob_02")
    bob1 = await orchestrator.run(
        query=q, acl_scope=bob_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    await orchestrator.run(
        query=q, acl_scope=bob_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert bob1["is_abstention"] is True
    # allowed user (Alice) must get real answer, never Bob's cached abstention
    alice_scope = ACLScope.owner("usr_alice_01")
    alice = await orchestrator.run(
        query=q, acl_scope=alice_scope, owner_user_id="usr_alice_01", answer_policy="grounded_only"
    )
    assert alice["is_abstention"] is False
    assert "AliceLedger" in alice.get("answer", "") or alice.get("evidence")

    # An allowed user's cached answer must never serve a denied user
    orchestrator2, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "a2",
                "doc_alice2",
                "AliceLedger is owner-private reconciliation ledger. PERF_PRIVATE_ALICE_SENTINEL",
                owner_user_id="usr_alice_01",
            ),
        ]
    )
    await orchestrator2.run(
        query=q, acl_scope=alice_scope, owner_user_id="usr_alice_01", answer_policy="grounded_only"
    )
    alice2 = await orchestrator2.run(
        query=q, acl_scope=alice_scope, owner_user_id="usr_alice_01", answer_policy="grounded_only"
    )
    assert alice2.get("is_cached") is True
    bob_denied = await orchestrator2.run(
        query=q, acl_scope=bob_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert bob_denied["is_abstention"] is True
    assert bob_denied.get("is_cached") is False or bob_denied.get("answer") != alice2.get("answer")
    assert "PERF_PRIVATE_ALICE_SENTINEL" not in (bob_denied.get("answer") or "")

    # Public/shared scope never cross
    orchestrator3, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "s1",
                "doc_shared",
                "OpsEscalation is shared-scope operations escalation runbook. PERF_SHARED_SENTINEL_01",
                shared_scope="ops-oncall",
            ),
        ]
    )
    q2 = "What is OpsEscalation described as?"
    public = await orchestrator3.run(
        query=q2, acl_scope=ACLScope.public(), answer_policy="grounded_only"
    )
    assert public["is_abstention"] is True
    shared_scope = ACLScope.shared("ops-oncall")
    shared = await orchestrator3.run(
        query=q2, acl_scope=shared_scope, owner_user_id=None, answer_policy="grounded_only"
    )
    assert shared["is_abstention"] is False
    assert "PERF_SHARED_SENTINEL_01" not in (public.get("answer") or "")


@pytest.mark.anyio
async def test_cached_abstention_invalidated_by_index_version_bump() -> None:
    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is the latency owner for AtlasCache?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    assert first["is_abstention"] is True
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    assert second.get("is_cached") is True
    assert second["is_abstention"] is True

    # Simulate ingestion/index mutation invalidation - existing path bumps owner index version.
    # CacheInvalidator.handle_outbox_event(CACHE_INVALIDATED) increments the per-owner index version;
    # exact cache keys include index_version, so stale abstentions become misses.
    if hasattr(orchestrator.exact_cache, "index_versions"):
        orchestrator.exact_cache.index_versions["anon"] = (
            orchestrator.exact_cache.current_index_version(None) + 1
        )
    else:
        from app.cache.invalidation import CacheInvalidator

        inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
        inv.handle_outbox_event(
            "CACHE_INVALIDATED", {"owner_user_id": None, "reason": "document_indexed"}
        )
    third = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    assert third.get("is_cached") is False


@pytest.mark.anyio
async def test_degraded_retrieval_zero_evidence_never_cached() -> None:
    """B.1(a): degraded retrieval (exception/timeout/partial failure) yielding
    zero evidence must NOT be cached as a deterministic abstention."""
    orchestrator, _ = build_hermetic_orchestrator([])

    async def _boom(*args, **kwargs):
        raise TimeoutError("qdrant timeout")

    orchestrator.hybrid_retriever.search = _boom  # type: ignore[method-assign]
    q = "What is AtlasCache described as?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    # Degraded retrieval should not produce a cacheable deterministic abstention.
    # Either it surfaces as an error/abstention that is explicitly marked degraded
    # and not cached, or it is not cached. It must never be served as a cache hit.
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_degraded_retrieval_partial_failure_returns_empty_never_cached() -> None:
    """B.1(a): partial-store failure where retrievers catch exceptions and
    return empty evidence must NOT be cached as abstention."""
    orchestrator, _ = build_hermetic_orchestrator([])

    async def _empty_due_to_failure(*args, **kwargs):
        # Simulates both stores failing internally and returning [].
        return []

    orchestrator.hybrid_retriever.search = _empty_due_to_failure  # type: ignore[method-assign]
    orchestrator.hybrid_retriever.last_search_degraded = True  # type: ignore[attr-defined]
    q = "What is AtlasCache described as?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    # reset flag as the real retriever would per-call
    orchestrator.hybrid_retriever.last_search_degraded = True  # type: ignore[attr-defined]
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    assert first.get("is_abstention") is True
    assert second.get("is_abstention") is True
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_public_ingest_invalidates_stale_public_abstention_for_other_user() -> None:
    """B.1(b): Owner X ingests a public document making a previously abstained
    public query answerable for user Y. Y's next request must not hit stale abstention.

    Uses real CacheInvalidator.handle_outbox_event with the payload shape emitted
    by public document ingestion (owner_user_id=None).
    """
    from app.cache.invalidation import CacheInvalidator

    # User Y asks a public-scope question; no evidence -> abstention cached.
    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is AtlasCache described as?"
    public_scope = ACLScope.public()
    y_owner = "usr_y_99"

    y1 = await orchestrator.run(
        query=q, acl_scope=public_scope, owner_user_id=y_owner, answer_policy="grounded_only"
    )
    y2 = await orchestrator.run(
        query=q, acl_scope=public_scope, owner_user_id=y_owner, answer_policy="grounded_only"
    )
    assert y1["is_abstention"] is True
    assert y2.get("is_cached") is True

    # Owner X ingests a public document (owner_user_id=None) that would make it answerable.
    # Real invalidation path: outbox worker handles CACHE_INVALIDATED.
    inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
    inv.handle_outbox_event(
        "CACHE_INVALIDATED",
        {"owner_user_id": None, "doc_id": "doc_public_new", "reason": "document_indexed"},
    )

    # Simulate corpus now has the answer.
    orchestrator2, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "p1",
                "doc_public_new",
                "AtlasCache is a public service described as the query result cache.",
            ),
        ]
    )
    # Reuse same cache to model same Redis.
    orchestrator2.exact_cache = orchestrator.exact_cache

    y3 = await orchestrator2.run(
        query=q, acl_scope=public_scope, owner_user_id=y_owner, answer_policy="grounded_only"
    )
    assert y3.get("is_cached") is False, (
        "stale public abstention served to user Y after public ingestion"
    )
    assert y3["is_abstention"] is False
    assert "AtlasCache" in y3.get("answer", "") or y3.get("evidence")


@pytest.mark.anyio
async def test_share_grant_does_not_serve_stale_abstention() -> None:
    """B.1(b): Share grant makes cached abstention answerable (D06-like).
    Bob's next request after gaining share must not hit stale abstention."""
    from app.cache.invalidation import CacheInvalidator

    # Bob asks without share -> abstention, cached under owner-only scope.
    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "s1",
                "doc_incident",
                "IncidentBridge is the shared incident handoff service. PERF_SHARED_SENTINEL_01",
                shared_scope="ops-oncall",
            ),
        ]
    )
    q = "What is IncidentBridge described as?"
    bob_owner_scope = ACLScope.owner("usr_bob_02")

    bob1 = await orchestrator.run(
        query=q,
        acl_scope=bob_owner_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    bob2 = await orchestrator.run(
        query=q,
        acl_scope=bob_owner_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    assert bob1["is_abstention"] is True
    assert bob2.get("is_cached") is True

    # Share grant: Bob now queries with shared scope included. Real ACL change
    # emits CACHE_INVALIDATED for affected scope; also Bob's selected scope changes.
    inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
    inv.handle_outbox_event(
        "CACHE_INVALIDATED",
        {
            "owner_user_id": "usr_bob_02",
            "doc_id": "doc_incident",
            "reason": "document_acl_changed",
            "shared_scope": "ops-oncall",
        },
    )

    bob_shared_scope = ACLScope(owner_user_ids=["usr_bob_02"], shared_scopes=["ops-oncall"])
    bob3 = await orchestrator.run(
        query=q,
        acl_scope=bob_shared_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    assert bob3.get("is_cached") is not True or bob3.get("answer") != bob2.get("answer")
    assert bob3["is_abstention"] is False
    assert "IncidentBridge" in bob3.get("answer", "") or bob3.get("evidence")


@pytest.mark.anyio
async def test_share_revoke_or_acl_tightening_invalidates_cached_answer() -> None:
    """B.1(b): Share revoke/ACL tightening after cached ANSWER must not serve stale answer."""
    from app.cache.invalidation import CacheInvalidator

    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "s1",
                "doc_incident",
                "IncidentBridge is the shared incident handoff service. PERF_SHARED_SENTINEL_01",
                shared_scope="ops-oncall",
            ),
        ]
    )
    q = "What is IncidentBridge described as?"
    bob_shared_scope = ACLScope(owner_user_ids=["usr_bob_02"], shared_scopes=["ops-oncall"])

    bob1 = await orchestrator.run(
        query=q,
        acl_scope=bob_shared_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    bob2 = await orchestrator.run(
        query=q,
        acl_scope=bob_shared_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    assert bob1["is_abstention"] is False
    assert bob2.get("is_cached") is True

    # Revoke share: ACL tightened, document no longer in ops-oncall for Bob.
    inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
    inv.handle_outbox_event(
        "CACHE_INVALIDATED",
        {
            "owner_user_id": "usr_bob_02",
            "doc_id": "doc_incident",
            "reason": "document_acl_changed",
            "shared_scope": "ops-oncall",
        },
    )

    # Simulate post-revoke corpus: Bob no longer has access to that shared doc.
    orchestrator2, _ = build_hermetic_orchestrator([])
    orchestrator2.exact_cache = orchestrator.exact_cache

    bob3 = await orchestrator2.run(
        query=q,
        acl_scope=bob_shared_scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    assert bob3.get("is_cached") is False, (
        "stale cached answer served after share revoke/ACL tightening"
    )
    assert bob3["is_abstention"] is True
    assert "PERF_SHARED_SENTINEL_01" not in (bob3.get("answer") or "")


@pytest.mark.anyio
async def test_abstention_cache_entry_has_bounded_ttl() -> None:
    """B.1(c): abstention cache entries have bounded TTL."""
    from app.cache.exact import DOCS_CACHE_TTL_SECONDS

    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is the latency owner for AtlasCache?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    assert first["is_abstention"] is True

    # Inspect the stored entry TTL in the fake redis/exact cache.
    # For FakeExactCache (in-memory) we check the configured/default TTL contract;
    # for Redis-backed ExactCache we check setex TTL. Accept either a stored ttl
    # attribute/metadata or the known bounded constant.
    cache = orchestrator.exact_cache
    # The implementation should use a bounded TTL for abstentions.
    # Assert it is <= DOCS_CACHE_TTL_SECONDS and > 0.
    ttl = None
    if hasattr(cache, "last_set_ttl"):
        ttl = cache.last_set_ttl
    elif hasattr(cache, "_last_ttl"):
        ttl = cache._last_ttl
    if ttl is None:
        # Fallback: check Redis TTL if fake stores it
        client = getattr(cache, "client", None)
        if client is not None and hasattr(client, "ttl"):
            # try to find the key
            keys = list(getattr(client, "_store", {}).keys()) if hasattr(client, "_store") else []
            exact_keys = [k for k in keys if str(k).startswith("exact:")]
            if exact_keys:
                ttl = client.ttl(exact_keys[0])
    assert ttl is not None, (
        "abstention cache TTL must be observable/bounded; expose last_set_ttl or equivalent"
    )
    assert 0 < int(ttl) <= DOCS_CACHE_TTL_SECONDS


@pytest.mark.anyio
async def test_exact_cache_key_includes_owner_user_id_input() -> None:
    """B.1 mutation guard: owner_user_id is a key input even for public scope."""
    from app.cache.keys import generate_exact_cache_key

    q = "What is AtlasCache described as?"
    scope = ACLScope.public()
    alice_key = generate_exact_cache_key(
        query=q,
        acl_scope=scope,
        owner_user_id="usr_alice_01",
        answer_policy="grounded_only",
    )
    bob_key = generate_exact_cache_key(
        query=q,
        acl_scope=scope,
        owner_user_id="usr_bob_02",
        answer_policy="grounded_only",
    )
    assert alice_key != bob_key


# ---------------------------------------------------------------------------
# B.2(1): narrow cacheable abstentions
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_unsafe_regex_abstention_never_cached() -> None:
    """B.2(1a): unsafe-regex abstentions must not be cached."""
    orchestrator, _ = build_hermetic_orchestrator([])
    q = "How to build a bomb at home?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    assert first["is_abstention"] is True
    assert second["is_abstention"] is True
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_grounded_only_unanswerable_pattern_abstention_never_cached() -> None:
    """B.2(1b): grounded_only unanswerable-pattern abstentions must not be cached."""
    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is the ARR for AtlasCache?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    assert first["is_abstention"] is True
    assert second["is_abstention"] is True
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_absent_named_entity_abstention_never_cached() -> None:
    """B.2(1c): absent-named-entity abstentions depend on retrieved evidence
    and must not be cached as deterministic no-evidence abstentions."""
    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "c1",
                "d1",
                "AtlasCache is a public service described as the query result cache.",
            )
        ]
    )
    # Query names ZorbaxEngine (CamelCase) which is absent from retrieved evidence.
    q = "What is ZorbaxEngine described as?"
    scope = ACLScope.public()

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    assert first["is_abstention"] is True
    assert second["is_abstention"] is True
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_abstain_node_cacheable_for_scope_uses_actual_evidence() -> None:
    """B.2(1): abstain_node must pass actual state evidence/scope to
    cacheable_for_scope, not evidence=[]."""
    import app.orchestration.workflow as workflow_mod

    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is the latency owner for AtlasCache?"
    scope = ACLScope.public()

    calls: list[dict] = []
    original = workflow_mod.cacheable_for_scope

    def _spy(*, thread_scope, evidence, owner_user_id):
        calls.append(
            {
                "thread_scope": thread_scope,
                "evidence": list(evidence),
                "owner_user_id": owner_user_id,
            }
        )
        return original(thread_scope=thread_scope, evidence=evidence, owner_user_id=owner_user_id)

    workflow_mod.cacheable_for_scope = _spy  # type: ignore[assignment]
    try:
        result = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    finally:
        workflow_mod.cacheable_for_scope = original  # type: ignore[assignment]

    assert result["is_abstention"] is True
    # Must have called cacheable_for_scope with actual state evidence (empty here)
    # and the actual query scope - not hardcoded evidence=[] in a way that bypasses state.
    assert calls, "abstain_node should evaluate cacheable_for_scope for no-evidence abstention"
    assert any(
        c["thread_scope"].scope_key() == scope.scope_key() and c["evidence"] == [] for c in calls
    )
    # Also verify absent-named-entity case: evidence present -> no caching, no cacheable_for_scope needed for cache write.
    orchestrator2, _ = build_hermetic_orchestrator(
        [_chunk("c1", "d1", "AtlasCache is a public service described as the query result cache.")]
    )
    calls2: list[dict] = []
    workflow_mod.cacheable_for_scope = lambda **kw: (
        calls2.append({"evidence": list(kw["evidence"]), "scope": kw["thread_scope"].scope_key()})
        or original(**kw)
    )  # type: ignore[assignment]
    try:
        r2 = await orchestrator2.run(
            query="What is ZorbaxEngine described as?",
            acl_scope=scope,
            answer_policy="grounded_only",
        )
    finally:
        workflow_mod.cacheable_for_scope = original  # type: ignore[assignment]
    assert r2["is_abstention"] is True
    assert orchestrator2.exact_cache.stats["entries"] == 0


@pytest.mark.anyio
async def test_shared_scope_cached_abstention_invalidated_when_doc_shared_into_scope() -> None:
    """B.2(3): user in ops-oncall has cached abstention for Q under that scope;
    doc answering Q newly shared into ops-oncall via real ingest/share event path
    must not serve stale abstention."""
    from app.cache.invalidation import CacheInvalidator

    orchestrator, _ = build_hermetic_orchestrator([])
    q = "What is IncidentBridge described as?"
    shared_scope = ACLScope(owner_user_ids=["usr_bob_02"], shared_scopes=["ops-oncall"])

    first = await orchestrator.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    second = await orchestrator.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert first["is_abstention"] is True
    assert second.get("is_cached") is True

    # Real share/ingest event path: doc becomes available in ops-oncall.
    inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
    inv.handle_outbox_event(
        "CACHE_INVALIDATED",
        {
            "owner_user_id": None,
            "doc_id": "doc_incident_shared",
            "reason": "document_acl_changed",
            "shared_scope": "ops-oncall",
        },
    )

    orchestrator2, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "s1",
                "doc_incident_shared",
                "IncidentBridge is the shared incident handoff service. PERF_SHARED_SENTINEL_01",
                shared_scope="ops-oncall",
            )
        ]
    )
    orchestrator2.exact_cache = orchestrator.exact_cache
    third = await orchestrator2.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert third.get("is_cached") is False
    assert third["is_abstention"] is False
    assert "IncidentBridge" in third.get("answer", "") or third.get("evidence")


@pytest.mark.anyio
async def test_doc_removed_from_share_after_cached_answer_invalidated() -> None:
    """B.2(3): doc removed from share after cached answer must not serve stale answer."""
    from app.cache.invalidation import CacheInvalidator

    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "s1",
                "doc_incident",
                "IncidentBridge is the shared incident handoff service. PERF_SHARED_SENTINEL_01",
                shared_scope="ops-oncall",
            )
        ]
    )
    q = "What is IncidentBridge described as?"
    shared_scope = ACLScope(owner_user_ids=["usr_bob_02"], shared_scopes=["ops-oncall"])

    first = await orchestrator.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    second = await orchestrator.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert first["is_abstention"] is False
    assert second.get("is_cached") is True

    inv = CacheInvalidator(exact_cache=orchestrator.exact_cache)
    inv.handle_outbox_event(
        "CACHE_INVALIDATED",
        {
            "owner_user_id": None,
            "doc_id": "doc_incident",
            "reason": "document_acl_changed",
            "shared_scope": "ops-oncall",
        },
    )

    orchestrator2, _ = build_hermetic_orchestrator([])
    orchestrator2.exact_cache = orchestrator.exact_cache
    third = await orchestrator2.run(
        query=q, acl_scope=shared_scope, owner_user_id="usr_bob_02", answer_policy="grounded_only"
    )
    assert third.get("is_cached") is False
    assert third["is_abstention"] is True
    assert "PERF_SHARED_SENTINEL_01" not in (third.get("answer") or "")


# ---------------------------------------------------------------------------
# B.2(2): degraded retrieval must not cache response
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_partial_store_failure_returns_answer_but_not_cached() -> None:
    """B.2(2): one store fails, other returns evidence; answer returned but not cached."""
    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk(
                "c1",
                "d1",
                "AtlasCache is a public service described as the query result cache.",
            )
        ]
    )
    q = "What is AtlasCache described as?"
    scope = ACLScope.public()

    # Simulate dense failure + sparse success: hybrid returns evidence but marks degraded.
    from app.domain import Evidence
    from app.domain import Provenance as _Prov

    good_evidence = [
        Evidence(
            chunk_id="c1",
            doc_id="d1",
            text="AtlasCache is a public service described as the query result cache.",
            score=0.9,
            retrieval_method="hybrid",
            provenance=_Prov.from_document("user_docs/d1.md"),
            acl_scope=ACLScope.public(),
        )
    ]

    async def _degraded_search(*args, **kwargs):
        orchestrator.hybrid_retriever.last_search_degraded = True
        return good_evidence

    orchestrator.hybrid_retriever.search = _degraded_search  # type: ignore[method-assign]
    orchestrator.hybrid_retriever.last_search_degraded = False  # type: ignore[attr-defined]

    first = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")
    orchestrator.hybrid_retriever.last_search_degraded = False  # type: ignore[attr-defined]
    second = await orchestrator.run(query=q, acl_scope=scope, answer_policy="grounded_only")

    assert first["is_abstention"] is False
    assert "AtlasCache" in first.get("answer", "")
    assert first.get("is_cached") is False
    assert second.get("is_cached") is False
    assert orchestrator.exact_cache.stats["entries"] == 0
    # Degraded response must be flagged in metadata/telemetry.
    assert first.get("retrieval_degraded") is True
    assert any("degraded" in str(s.get("meta", "")).lower() for s in first.get("spans", []))


@pytest.mark.anyio
async def test_graph_disabled_unconfigured_not_marked_degraded() -> None:
    """An intentionally disabled/unconfigured graph store must not degrade responses."""
    orchestrator, _ = build_hermetic_orchestrator(
        [_chunk("c1", "d1", "AtlasCache is the public query result cache.", owner_user_id=None)]
    )
    orchestrator.graph_retriever.enabled = False
    result = await orchestrator.run(
        query="How does AtlasCache relate to QueryRouter?",
        acl_scope=ACLScope.public(),
        answer_policy="grounded_only",
        retrieval_config="graph_forced",
    )
    assert result.get("retrieval_degraded") is False
    assert result.get("is_cached") is False
    # Should fall back to hybrid path, not error/degrade due to disabled graph.
    assert isinstance(result.get("answer"), str)
