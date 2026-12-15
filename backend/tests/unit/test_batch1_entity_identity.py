"""Batch 1 RED tests for scoped entity identity and set-based ACL grants."""

import pytest

from app.core.acl import ACLScope
from app.domain.ids import generate_entity_id, normalize_entity_name
from app.graph.retrievers import same_as_traversal_clause
from app.ingestion.entity_resolution import IngestionEntityResolver
from app.retrieval.filters import RetrievalFilter
from tests.fakes.in_memory_indexers import FakeEntityVectorIndex


def test_acl_scope_stores_and_permits_all_grants() -> None:
    scope = ACLScope(
        owner_user_ids=frozenset({"alice", "bob"}), shared_scopes=frozenset({"g1", "g2"})
    )

    assert scope.permits(owner_user_id="alice")
    assert scope.permits(owner_user_id="bob")
    assert scope.permits(shared_scopes={"g2"})
    assert not scope.permits(owner_user_id="carol", shared_scopes={"g3"})

    # Scalar fields remain readable for legacy serializers and Cypher helpers.
    assert scope.owner_user_id in {"alice", "bob"}
    assert scope.shared_scope in {"g1", "g2"}


def test_acl_scope_union_and_intersection_are_set_operations() -> None:
    left = ACLScope(owner_user_ids=frozenset({"alice"}), shared_scopes=frozenset({"g1"}))
    right = ACLScope(owner_user_ids=frozenset({"bob"}), shared_scopes=frozenset({"g2"}))

    merged = left.union(right)
    assert merged.permits(owner_user_id="alice")
    assert merged.permits(owner_user_id="bob")
    assert merged.permits(shared_scopes={"g1"})
    assert merged.permits(shared_scopes={"g2"})

    shared_only = ACLScope.shared("g1").intersection(ACLScope.shared("g2"))
    assert not shared_only.permits(shared_scopes={"g1"})
    assert not shared_only.permits(shared_scopes={"g2"})

    public_and_private = ACLScope.public().intersection(ACLScope.owner("alice"))
    assert public_and_private.permits(owner_user_id="alice")
    assert not public_and_private.permits(owner_user_id="bob")


def test_acl_scope_key_is_canonical_for_identity_and_vectors() -> None:
    left = ACLScope(owner_user_ids=frozenset({"bob", "alice"}), shared_scopes=frozenset({"b", "a"}))
    right = ACLScope(
        owner_user_ids=frozenset({"alice", "bob"}), shared_scopes=frozenset({"a", "b"})
    )
    other = ACLScope.owner("alice")

    assert left.scope_key() == right.scope_key()
    assert left.scope_key() != other.scope_key()
    assert left.scope_key() != ACLScope.public().scope_key()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Acme Inc.", "acme"),
        ("ACME, LLC", "acme"),
        ("Acme Corporation", "acme"),
        ("Acme Ltd.", "acme"),
        ("PaymentGateway", "paymentgateway"),
    ],
)
def test_normalize_entity_name_strips_legal_suffixes(name: str, expected: str) -> None:
    assert normalize_entity_name(name) == expected


def test_generate_entity_id_is_scoped() -> None:
    public = generate_entity_id("PaymentGateway", "Service", acl_scope=ACLScope.public())
    alice = generate_entity_id("PaymentGateway", "Service", acl_scope=ACLScope.owner("alice"))
    bob = generate_entity_id("PaymentGateway", "Service", acl_scope=ACLScope.owner("bob"))

    assert len({public, alice, bob}) == 3
    assert public == generate_entity_id("PaymentGateway", "Service", acl_scope=ACLScope.public())
    assert alice == generate_entity_id(
        "PaymentGateway", "Service", acl_scope=ACLScope.owner("alice")
    )
    assert public == generate_entity_id("PaymentGateway", "Service")


def test_retrieval_filter_checks_all_viewer_shared_scopes() -> None:
    payload = {
        "doc_id": "doc_1",
        "acl_scope": {"owner_user_id": None, "shared_scope": "g2"},
    }
    criteria = RetrievalFilter(
        acl_scope=ACLScope(shared_scopes=frozenset({"g1", "g2"})),
        owner_user_id="bob",
    )

    assert criteria.permits_payload(payload)
    assert not criteria.permits_payload({**payload, "acl_scope": {"shared_scope": "g3"}})


@pytest.mark.asyncio
async def test_resolver_never_merges_same_surface_across_scopes() -> None:
    """A matching vector in another ACL scope must not become the canonical id."""
    index = FakeEntityVectorIndex()
    private_scope = ACLScope.owner("alice")
    public_scope = ACLScope.public()
    private_id = generate_entity_id("PaymentGateway", "Service", private_scope)
    public_id = generate_entity_id("PaymentGateway", "Service", public_scope)

    await index.upsert_entity(
        entity_id=private_id,
        name="PaymentGateway",
        entity_type="Service",
        type_group="technology",
        owner_user_id="alice",
        acl_scope=private_scope,
    )
    resolver = IngestionEntityResolver(entity_index=index)

    public, _ = await resolver.resolve(
        name="PaymentGateway Inc.",
        entity_type="Service",
        acl_scope=public_scope,
        owner_user_id=None,
        source_id="doc_public",
        doc_id="doc_public",
    )
    # Positive control: legal-suffix normalization keeps within-scope merging.
    assert public.entity_id == public_id
    assert public.is_new

    private, _ = await resolver.resolve(
        name="PaymentGateway",
        entity_type="Service",
        acl_scope=private_scope,
        owner_user_id="alice",
        source_id="doc_private",
        doc_id="doc_private",
    )
    assert private.entity_id == private_id
    assert not private.is_new, "positive control: same-scope vector did not resolve"

    again, _ = await resolver.resolve(
        name="PaymentGateway",
        entity_type="Service",
        acl_scope=private_scope,
        owner_user_id="alice",
        source_id="doc_private_two",
        doc_id="doc_private",
    )
    assert again.entity_id == private_id
    assert again.entity_id != public.entity_id


def test_same_as_traversal_guards_both_endpoints() -> None:
    """SAME_AS may be traversed only when both endpoints are visible."""
    criteria = RetrievalFilter(
        acl_scope=ACLScope.shared("operations"),
        owner_user_id="bob",
    )
    clause, params = same_as_traversal_clause(criteria)

    assert "SAME_AS" in clause
    assert "a.owner_user_id" in clause
    assert "b.owner_user_id" in clause
    assert clause.count("$acl_is_admin") == 2
    assert params["acl_shared_scopes"] == ["operations"]
    assert params["acl_owner_user_id"] == "bob"
