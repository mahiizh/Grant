"""Batch 1 dry-run planning tests for the entity-split migration."""

from app.core.acl import ACLScope
from scripts.entity_split_migration import plan_entity_split


def test_entity_split_plan_counts_scoped_splits_and_high_fanout() -> None:
    entities = {
        "ent_multi": ("PaymentGateway", "Service", ACLScope.public()),
        "ent_single": ("AuroraKey", "Concept", ACLScope.owner("alice")),
        "ent_fanout": ("WideThing", "Concept", ACLScope.public()),
    }
    sources = [
        ("ent_multi", "doc_public", ACLScope.public()),
        ("ent_multi", "doc_private", ACLScope.owner("alice")),
        ("ent_multi", "doc_shared", ACLScope.shared("operations")),
        ("ent_single", "doc_alice", ACLScope.owner("alice")),
        ("ent_fanout", "doc_1", ACLScope.owner("alice")),
        ("ent_fanout", "doc_2", ACLScope.owner("bob")),
        ("ent_fanout", "doc_3", ACLScope.shared("operations")),
        ("ent_fanout", "doc_4", ACLScope.shared("finance")),
    ]

    plan = plan_entity_split(entities, sources)

    assert plan.entities_to_split == 2
    assert plan.edges_to_rewrite == 7
    assert plan.vectors_to_rekey == 2
    assert plan.high_fanout_entities == ["ent_fanout"]
    assert set(plan.splits["ent_multi"].targets) == {
        ACLScope.public().scope_key(),
        ACLScope.owner("alice").scope_key(),
        ACLScope.shared("operations").scope_key(),
    }
    assert "ent_single" not in plan.splits


def test_entity_split_plan_is_idempotent_for_single_scope_entities() -> None:
    alice = ACLScope.owner("alice")
    entities = {
        "ent_alice": ("PaymentGateway", "Service", alice),
        "ent_bob": ("PaymentGateway", "Service", ACLScope.owner("bob")),
    }
    sources = [
        ("ent_alice", "doc_a", alice),
        ("ent_bob", "doc_b", ACLScope.owner("bob")),
    ]

    plan = plan_entity_split(entities, sources)

    assert plan.entities_to_split == 0
    assert plan.edges_to_rewrite == 0
    assert plan.vectors_to_rekey == 0
    assert plan.high_fanout_entities == []
    assert plan.legal_suffix_id_changes == {}
    assert plan.top_20_affected_entities == []


def test_legal_suffix_id_changes_are_reported_separately_from_scope_splits() -> None:
    alice = ACLScope.owner("alice")
    entities = {
        "ent_acme": ("Acme Inc.", "Company", alice),
    }
    sources = [
        ("ent_acme", "doc_1", alice),
        ("ent_acme", "doc_2", alice),
    ]

    plan = plan_entity_split(entities, sources)

    assert plan.entities_to_split == 0
    change = plan.legal_suffix_id_changes["ent_acme"]
    assert change.mention_count == 2
    scope_key = alice.scope_key()
    assert change.legacy_ids[scope_key] != change.scoped_ids[scope_key]
    assert plan.top_20_affected_entities == [
        {
            "entity_id": "ent_acme",
            "name": "Acme Inc.",
            "mention_count": 2,
            "scope_split": False,
            "legal_suffix_change": True,
        }  # type: ignore[list-item]
    ]


def test_top_20_affected_entities_are_ranked_by_mention_count() -> None:
    public = ACLScope.public()
    entities = {
        f"ent_{index:02d}": (f"Vendor {index} LLC", "Company", public)
        for index in range(25)
    }
    sources = [
        (entity_id, f"doc_{entity_id}_{number}", public)
        for entity_id in entities
        for number in range(25 - int(entity_id.rsplit("_", 1)[1]))
    ]

    plan = plan_entity_split(entities, sources)
    ranked = [item["entity_id"] for item in plan.top_20_affected_entities]  # type: ignore[index]

    assert len(ranked) == 20
    assert ranked[0] == "ent_00"
    assert ranked[-1] == "ent_19"
