"""Batch 1 RED tests for answer scope derived from cited evidence."""

from app.cache.keys import generate_exact_cache_key
from app.core.acl import ACLScope
from app.domain import Evidence, Provenance
from app.orchestration.answer_scope import derive_answer_scope, should_bypass_exact_cache
from app.retrieval.hybrid import HybridRetriever


def _evidence(
    *,
    chunk_id: str,
    scope: ACLScope | None,
    doc_id: str = "doc_1",
) -> Evidence:
    return Evidence(
        chunk_id=chunk_id,
        doc_id=doc_id,
        text="reference text",
        score=1.0,
        retrieval_method="hybrid",
        provenance=Provenance.from_document(f"user_docs/{doc_id}.md"),
        evidence_id=f"ev_{chunk_id}",
        acl_scope=scope,
    )


def test_mixed_scope_evidence_forces_owner_only_answer_scope() -> None:
    thread_scope = ACLScope(owner_user_id="bob", shared_scope="operations")
    evidence = [
        _evidence(chunk_id="private", scope=ACLScope.owner("bob"), doc_id="doc_private"),
        _evidence(chunk_id="shared", scope=ACLScope.shared("operations"), doc_id="doc_shared"),
    ]

    derived = derive_answer_scope(
        thread_scope=thread_scope,
        evidence=evidence,
        owner_user_id="bob",
    )

    assert derived.owner_user_ids == frozenset({"bob"})
    assert not derived.shared_scopes
    assert derived.scope_key() != ACLScope.public().scope_key()


def test_visible_evidence_keeps_thread_scope() -> None:
    thread_scope = ACLScope(owner_user_id="bob", shared_scope="operations")
    evidence = [
        _evidence(chunk_id="shared", scope=ACLScope.shared("operations"), doc_id="doc_shared"),
        _evidence(chunk_id="public", scope=ACLScope.public(), doc_id="doc_public"),
    ]

    derived = derive_answer_scope(
        thread_scope=thread_scope,
        evidence=evidence,
        owner_user_id="bob",
    )

    assert derived.scope_key() == thread_scope.scope_key()


def test_every_owner_in_thread_scope_must_see_evidence() -> None:
    thread_scope = ACLScope(owner_user_ids=frozenset({"alice", "bob"}))
    evidence = [
        _evidence(chunk_id="alice_private", scope=ACLScope.owner("alice"), doc_id="doc_a")
    ]

    derived = derive_answer_scope(
        thread_scope=thread_scope,
        evidence=evidence,
        owner_user_id="alice",
    )

    assert derived.scope_key() != thread_scope.scope_key()
    assert derived.owner_user_ids == frozenset({"alice"})


def test_unknown_evidence_scope_fails_closed() -> None:
    derived = derive_answer_scope(
        thread_scope=ACLScope.shared("operations"),
        evidence=[_evidence(chunk_id="unknown", scope=None)],
        owner_user_id=None,
    )

    assert derived.deny_all


def test_exact_cache_key_includes_selected_shared_scope() -> None:
    key_a = generate_exact_cache_key(
        "same question",
        ACLScope.shared("operations"),
        owner_user_id="bob",
        answer_policy="grounded_only",
    )
    key_b = generate_exact_cache_key(
        "same question",
        ACLScope.shared("other-team"),
        owner_user_id="bob",
        answer_policy="grounded_only",
    )
    key_again = generate_exact_cache_key(
        "same question",
        ACLScope.shared("operations"),
        owner_user_id="bob",
        answer_policy="grounded_only",
    )

    assert key_a != key_b
    assert key_a == key_again


def test_evidence_carries_citation_id_and_acl_scope_from_payload() -> None:
    evidence = HybridRetriever._to_evidence(
        "chk_1",
        0.9,
        {
            "doc_id": "doc_1",
            "text": "body",
            "acl_scope": {"owner_user_id": None, "shared_scope": "operations"},
        },
        "hybrid",
        None,
    )

    assert evidence is not None
    assert evidence.evidence_id == "ev_chk_1"
    assert evidence.acl_scope is not None
    assert evidence.acl_scope.shared_scopes == frozenset({"operations"})


def test_regeneration_bypasses_exact_cache() -> None:
    assert should_bypass_exact_cache({"force_regenerate": True})
    assert should_bypass_exact_cache({"force_web": True})
    assert not should_bypass_exact_cache({})


def test_deny_all_scope_survives_payload_roundtrip() -> None:
    payload = ACLScope(deny_all=True).model_dump(mode="json")
    parsed = ACLScope.from_payload(payload)

    assert parsed is not None
    assert parsed.deny_all
    assert not parsed.permits(owner_user_id="anyone", is_admin=False)
