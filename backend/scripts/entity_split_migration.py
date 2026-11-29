"""Dry-run planner for splitting multi-scope entities into scoped identities.

Batch 1 makes entity identity exact per :class:`~app.core.acl.ACLScope`. Existing
entities that cite sources from several scopes must be split into one node per
scope, with SAME_AS edges recording cross-scope equivalence. This script only
computes and reports that work; ``--apply`` is intentionally disabled in this
batch so no live store can be mutated.

Run against isolated stores only (the same guard as ``make test-gate``)::

    uv run --directory backend python -m scripts.entity_split_migration \
        --out C:/Users/mahil/AppData/Local/Temp/opencode/entity_split.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core.acl import ACLScope
from app.core.config import get_settings
from app.core.store_guard import assert_writable_stores
from app.db.models import (
    AnswerRecord,
    DocumentRecord,
    EntityMentionRecord,
    EntityRecord,
    MessageRecord,
    QueryRecord,
    ThreadRecord,
)
from app.db.postgres import get_session_factory
from app.domain.ids import generate_entity_id

HIGH_FANOUT_THRESHOLD = 3


@dataclass(frozen=True)
class EntitySplit:
    """One existing entity's planned split into exact-scope identities."""

    entity_id: str
    name: str
    entity_type: str
    source_scopes: tuple[str, ...]
    targets: dict[str, str]
    sources_by_scope: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class LegalSuffixIdChange:
    """ID change caused only by legal-suffix normalization, per exact scope."""

    entity_id: str
    name: str
    entity_type: str
    legacy_ids: dict[str, str]
    scoped_ids: dict[str, str]
    mention_count: int


@dataclass(frozen=True)
class SplitPlan:
    """Aggregate dry-run report; all numbers are planned operations, not writes."""

    splits: dict[str, EntitySplit] = field(default_factory=dict)
    entities_to_split: int = 0
    edges_to_rewrite: int = 0
    vectors_to_rekey: int = 0
    high_fanout_entities: list[str] = field(default_factory=list)
    legal_suffix_id_changes: dict[str, LegalSuffixIdChange] = field(default_factory=dict)
    top_20_affected_entities: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "splits": {
                entity_id: {
                    **asdict(split),
                    "source_scopes": list(split.source_scopes),
                }
                for entity_id, split in self.splits.items()
            },
            "entities_to_split": self.entities_to_split,
            "edges_to_rewrite": self.edges_to_rewrite,
            "vectors_to_rekey": self.vectors_to_rekey,
            "high_fanout_entities": list(self.high_fanout_entities),
            "legal_suffix_id_changes": {
                entity_id: {
                    **asdict(change),
                    "legacy_ids": dict(change.legacy_ids),
                    "scoped_ids": dict(change.scoped_ids),
                }
                for entity_id, change in self.legal_suffix_id_changes.items()
            },
            "top_20_affected_entities": [dict(row) for row in self.top_20_affected_entities],
        }


def _legacy_scoped_entity_id(name: str, entity_type: str, scope: ACLScope) -> str:
    """Reproduce the scoped ID without legal-suffix stripping.

    Punctuation and whitespace normalization stay identical to the current
    generator, so any reported ID difference is attributable to legal-suffix
    normalization alone rather than to the earlier punctuation change.
    """
    spaced = re.sub(r"[^\w\s-]", " ", name.strip().lower())
    spaced = re.sub(r"\s+", " ", spaced).strip()
    normalized_name = re.sub(r"\s+", "_", spaced)
    type_prefix = re.sub(r"[^\w-]", "", entity_type.strip().lower())[:8]
    digest = hashlib.sha256(
        f"{type_prefix}:{normalized_name}:{scope.scope_key()}".encode("utf-8")
    ).hexdigest()[:10]
    return f"ent_{type_prefix}_{normalized_name[:20]}_{digest}".strip("_")


def plan_entity_split(
    entities: Mapping[str, tuple[str, str, ACLScope | None]],
    sources: Iterable[tuple[str, str, ACLScope]],
) -> SplitPlan:
    """Compute the idempotent split plan from registry and source-scope rows."""
    by_entity: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    scope_objects: dict[str, ACLScope] = {}
    for entity_id, source_id, scope in sources:
        key = scope.scope_key()
        scope_objects.setdefault(key, scope)
        by_entity[entity_id][key].append(source_id)

    splits: dict[str, EntitySplit] = {}
    legal_suffix_changes: dict[str, LegalSuffixIdChange] = {}
    affected: list[dict[str, Any]] = []
    high_fanout: list[str] = []
    edges = 0
    vectors = 0
    for entity_id, grouped in by_entity.items():
        registry = entities.get(entity_id)
        if registry is None:
            # Without a canonical name/type a deterministic scoped id cannot be
            # produced; leave the entity untouched for manual review.
            continue
        name, entity_type, _stored_scope = registry
        ordered_keys = tuple(sorted(grouped))
        mention_count = sum(len(grouped[key]) for key in ordered_keys)
        is_split = len(ordered_keys) > 1
        targets = {
            key: generate_entity_id(name, entity_type, scope_objects[key])
            for key in ordered_keys
        }
        legacy_ids = {
            key: _legacy_scoped_entity_id(name, entity_type, scope_objects[key])
            for key in ordered_keys
        }
        has_suffix_change = any(
            legacy_ids[key] != targets[key] for key in ordered_keys
        )

        if is_split:
            splits[entity_id] = EntitySplit(
                entity_id=entity_id,
                name=name,
                entity_type=entity_type,
                source_scopes=ordered_keys,
                targets=targets,
                sources_by_scope={key: tuple(grouped[key]) for key in ordered_keys},
            )
            edges += mention_count
            vectors += 1
            if len(ordered_keys) > HIGH_FANOUT_THRESHOLD:
                high_fanout.append(entity_id)

        if has_suffix_change:
            legal_suffix_changes[entity_id] = LegalSuffixIdChange(
                entity_id=entity_id,
                name=name,
                entity_type=entity_type,
                legacy_ids=legacy_ids,
                scoped_ids=targets,
                mention_count=mention_count,
            )

        if is_split or has_suffix_change:
            affected.append(
                {
                    "entity_id": entity_id,
                    "name": name,
                    "mention_count": mention_count,
                    "scope_split": is_split,
                    "legal_suffix_change": has_suffix_change,
                }
            )

    ranked = sorted(affected, key=lambda row: (-row["mention_count"], row["entity_id"]))
    return SplitPlan(
        splits=splits,
        entities_to_split=len(splits),
        edges_to_rewrite=edges,
        vectors_to_rekey=vectors,
        high_fanout_entities=sorted(high_fanout),
        legal_suffix_id_changes=legal_suffix_changes,
        top_20_affected_entities=ranked[:20],
    )


def _scope_from_legacy(*, owner_user_id: str | None, shared_scope: str | None) -> ACLScope:
    return ACLScope(owner_user_id=owner_user_id, shared_scope=shared_scope)


async def build_live_plan() -> tuple[SplitPlan, dict[str, Any]]:
    """Read authoritative Postgres links and compute a store-invariant plan."""
    settings = get_settings()
    assert_writable_stores(settings)
    factory = get_session_factory()

    async with factory() as session:
        entity_rows = (await session.execute(select(EntityRecord))).scalars().all()
        entities = {
            row.entity_id: (
                row.canonical_name,
                row.entity_type,
                ACLScope.from_payload(row.acl_scope or {}) if row.acl_scope else None,
            )
            for row in entity_rows
        }

        document_rows = (await session.execute(select(DocumentRecord))).scalars().all()
        document_scopes = {
            row.doc_id: _scope_from_legacy(
                owner_user_id=row.owner_user_id,
                shared_scope=row.shared_scope,
            )
            for row in document_rows
        }

        thread_rows = (await session.execute(select(ThreadRecord))).scalars().all()
        thread_scopes = {
            row.thread_id: _scope_from_legacy(
                owner_user_id=row.owner_user_id,
                shared_scope=row.shared_scope,
            )
            for row in thread_rows
        }
        message_rows = (await session.execute(select(MessageRecord))).scalars().all()
        message_scopes = {
            row.message_id: thread_scopes.get(
                row.thread_id,
                _scope_from_legacy(
                    owner_user_id=row.owner_user_id,
                    shared_scope=None,
                ),
            )
            for row in message_rows
        }
        query_rows = (await session.execute(select(QueryRecord))).scalars().all()
        query_scopes = {
            row.query_id: (
                ACLScope.from_payload(row.acl_scope or {}) or ACLScope.public()
            )
            for row in query_rows
        }
        answer_rows = (await session.execute(select(AnswerRecord))).scalars().all()
        answer_scopes = {
            row.answer_id: (
                ACLScope.from_payload(row.acl_scope or {}) or ACLScope.public()
            )
            for row in answer_rows
        }

        mention_rows = (await session.execute(select(EntityMentionRecord))).scalars().all()
        sources: list[tuple[str, str, ACLScope]] = []
        unknown_scope_sources: list[str] = []
        for row in mention_rows:
            scope: ACLScope | None = None
            if row.source_kind == "document" and row.doc_id in document_scopes:
                scope = document_scopes[row.doc_id]
            elif row.source_id in message_scopes:
                scope = message_scopes[row.source_id]
            elif row.source_id.startswith("chat:query:") and row.source_id[11:] in query_scopes:
                scope = query_scopes[row.source_id[11:]]
            elif row.source_id.startswith("chat:answer:") and row.source_id[12:] in answer_scopes:
                scope = answer_scopes[row.source_id[12:]]
            elif row.owner_user_id:
                scope = ACLScope.owner(row.owner_user_id)
            if scope is None:
                unknown_scope_sources.append(row.source_id)
                continue
            sources.append((row.entity_id, row.source_id, scope))

    plan = plan_entity_split(entities, sources)
    metadata = {
        "postgres_db": settings.POSTGRES_DB,
        "entity_registry_rows": len(entities),
        "entity_mention_rows": len(mention_rows),
        "sources_with_unknown_scope": len(unknown_scope_sources),
        "high_fanout_threshold": HIGH_FANOUT_THRESHOLD,
        "same_as_edges_to_add": max(0, sum(len(s.targets) - 1 for s in plan.splits.values())),
        "entities_with_legal_suffix_id_changes": len(plan.legal_suffix_id_changes),
    }
    return plan, metadata


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("entity_split_dry_run.json"),
        help="Where to write the JSON dry-run report.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Intentionally disabled in Batch 1; accepted only to fail loudly.",
    )
    args = parser.parse_args(argv)
    if args.apply:
        raise SystemExit("Refusing to apply entity splits in Batch 1; dry run only.")

    plan, metadata = asyncio.run(build_live_plan())
    report = {
        "mode": "DRY RUN (no writes)",
        **metadata,
        **plan.to_dict(),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
