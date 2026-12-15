import hashlib
import re

from app.core.acl import ACLScope

DEFAULT_INDEX_VERSION = 0
LEGACY_PROMPT_VERSION = "v2"


def normalize_query(query: str) -> str:
    """Normalize query text by lowercasing, stripping whitespace, and normalizing spaces."""
    return re.sub(r"\s+", " ", query.strip().lower())


def hash_acl_scope(acl_scope: ACLScope) -> str:
    """Deterministic hash of a full owner/shared ACL boundary."""
    return hashlib.sha256(acl_scope.scope_key().encode("utf-8")).hexdigest()[:12]


def generate_exact_cache_key(
    query: str,
    acl_scope: ACLScope | None = None,
    index_version: int = DEFAULT_INDEX_VERSION,
    prompt_version: str = LEGACY_PROMPT_VERSION,
    owner_user_id: str | None = None,
    answer_policy: str | None = None,
    retrieval_mode: str | None = None,
    use_rerank: bool = True,
) -> str:
    """Return the exact SHA-256 key for one ACL-scoped answer.

    The cache is exact, not semantic: the owner, selected shared scope,
    per-owner index version, prompt revision, answer policy, retrieval options,
    and normalized question text are all key inputs.
    """
    policy = answer_policy
    if policy is None and ":" in prompt_version:
        policy = prompt_version.rsplit(":", 1)[-1]
    policy = policy or "grounded_only"
    parts: list[str] = [
        owner_user_id or "anon",
        str(index_version),
        prompt_version,
        policy,
        (acl_scope or ACLScope.public()).scope_key(),
        normalize_query(query),
    ]
    normalized_mode = (
        retrieval_mode.strip().lower()
        if isinstance(retrieval_mode, str) and retrieval_mode.strip()
        else None
    )
    if normalized_mode and normalized_mode != "auto":
        parts.append(f"mode={normalized_mode}")
    if not use_rerank:
        parts.append("rerank=false")
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
