"""Derive the ACL boundary of a synthesized answer from cited evidence."""

from collections.abc import Mapping, Sequence
from typing import Any

from app.core.acl import ACLScope
from app.domain import Evidence


def _thread_viewers(scope: ACLScope) -> list[tuple[str | None, frozenset[str]]]:
    """Represent every kind of viewer covered by a thread scope.

    An owner is assumed to hold the thread's shared grants; each shared grant
    is also checked on its own so an owner-private source cannot be mistaken
    for data visible to the whole shared scope.
    """
    owners = scope.sorted_owner_ids()
    shared = frozenset(scope.shared_scopes)
    if scope.deny_all:
        return []
    if not owners and not shared:
        return [(None, frozenset())]

    viewers: list[tuple[str | None, frozenset[str]]] = []
    for owner in owners:
        viewers.append((owner, shared))
    for group in sorted(shared):
        viewers.append((None, frozenset({group})))
    return viewers


def evidence_visible_to_scope(
    evidence_scope: ACLScope | None,
    thread_scope: ACLScope,
) -> bool:
    """Return whether one evidence item is visible to the entire thread scope."""
    if evidence_scope is None or evidence_scope.deny_all:
        return False
    viewers = _thread_viewers(thread_scope)
    if not viewers:
        return False
    return all(
        evidence_scope.permits(owner_user_id=owner, shared_scopes=shared)
        for owner, shared in viewers
    )


def derive_answer_scope(
    *,
    thread_scope: ACLScope,
    evidence: Sequence[Evidence],
    owner_user_id: str | None,
) -> ACLScope:
    """Keep the thread scope only when every cited source is visible to it.

    A single private or unverifiable source narrows the answer to its owner;
    without an owner the answer is denied to everyone rather than widened.
    """
    if not evidence:
        return thread_scope
    if all(evidence_visible_to_scope(item.acl_scope, thread_scope) for item in evidence):
        return thread_scope
    if owner_user_id:
        return ACLScope.owner(owner_user_id)
    return ACLScope(deny_all=True)


def cacheable_for_scope(
    *,
    thread_scope: ACLScope,
    evidence: Sequence[Evidence],
    owner_user_id: str | None,
) -> bool:
    """Return whether an answer may be cached under the selected query scope.

    The exact cache is looked up before retrieval, so it can only replay an
    answer under the caller's query scope. Cache a generated answer only when
    every cited source is visible to every viewer in that scope; narrowed
    answers are recorded in history but must not enter the replayable cache.
    """
    return (
        derive_answer_scope(
            thread_scope=thread_scope,
            evidence=evidence,
            owner_user_id=owner_user_id,
        ).scope_key()
        == thread_scope.scope_key()
    )


def should_bypass_exact_cache(state: Mapping[str, Any]) -> bool:
    """Regeneration probes and ``use_cache=False`` calls must never replay cached answers."""
    return bool(state.get("force_regenerate")) or not bool(state.get("use_cache", True))
