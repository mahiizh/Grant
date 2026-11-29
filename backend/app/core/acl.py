from pydantic import BaseModel, ConfigDict, Field


class ACLScope(BaseModel):
    """Resource access boundary stored as sets of grants.

    The scalar ``owner_user_id``/``shared_scope`` fields are retained for legacy
    serializers and Cypher predicates; the frozen sets are authoritative. A
    scope with no grants is public unless ``deny_all`` is set (used for the
    empty intersection of two incompatible restricted scopes).
    """

    model_config = ConfigDict(frozen=True)

    owner_user_ids: frozenset[str] = Field(default_factory=frozenset)
    shared_scopes: frozenset[str] = Field(default_factory=frozenset)
    owner_user_id: str | None = None
    shared_scope: str | None = None
    deny_all: bool = False

    def model_post_init(self, __context: object) -> None:
        owners = frozenset(str(v) for v in self.owner_user_ids if str(v).strip())
        if self.owner_user_id:
            owners = owners | {self.owner_user_id}
        shared = frozenset(str(v) for v in self.shared_scopes if str(v).strip())
        if self.shared_scope:
            shared = shared | {self.shared_scope}
        object.__setattr__(self, "owner_user_ids", owners)
        object.__setattr__(self, "shared_scopes", shared)
        # Scalar fields keep legacy call sites working without weakening the
        # set-based grant model. Sorting makes the projection deterministic.
        object.__setattr__(self, "owner_user_id", sorted(owners)[0] if owners else None)
        object.__setattr__(self, "shared_scope", sorted(shared)[0] if shared else None)

    @classmethod
    def public(cls) -> "ACLScope":
        """Factory for unrestricted data visible to every caller."""
        return cls()

    @classmethod
    def owner(cls, owner_user_id: str) -> "ACLScope":
        """Factory for data visible only to one user."""
        return cls(owner_user_id=owner_user_id)

    @classmethod
    def shared(cls, shared_scope: str) -> "ACLScope":
        """Factory for data visible to members of a named shared scope."""
        return cls(shared_scope=shared_scope)

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> "ACLScope | None":
        """Parse a store payload, returning ``None`` for unusable legacy ACLs."""
        if any(payload.get(key) for key in ("tenant_id", "allowed_roles", "allowed_groups")):
            return None

        def flatten(key: str) -> set[str]:
            value = payload.get(key)
            if value is None:
                return set()
            values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
            return {str(item) for item in values if str(item).strip()}

        owners = flatten("owner_user_ids") | flatten("owner_user_id")
        shared = flatten("shared_scopes") | flatten("shared_scope")
        has_acl_key = any(
            key in payload
            for key in (
                "owner_user_ids",
                "owner_user_id",
                "shared_scopes",
                "shared_scope",
                "is_public",
                "deny_all",
            )
        )
        deny_all = payload.get("deny_all") is True
        if owners or shared or payload.get("is_public") is True or deny_all:
            return cls(
                owner_user_ids=frozenset(owners),
                shared_scopes=frozenset(shared),
                deny_all=deny_all,
            )
        if has_acl_key:
            return cls.public()
        return None

    def sorted_owner_ids(self) -> list[str]:
        return sorted(self.owner_user_ids)

    def sorted_shared_scopes(self) -> list[str]:
        return sorted(self.shared_scopes)

    def scope_key(self) -> str:
        """Canonical identity of this exact ACL audience."""
        if self.deny_all:
            return "deny"
        if not self.owner_user_ids and not self.shared_scopes:
            return "public"
        return (
            f"o:{','.join(sorted(self.owner_user_ids))}"
            f"|s:{','.join(sorted(self.shared_scopes))}"
        )

    def permits(
        self,
        *,
        owner_user_id: str | None = None,
        shared_scope: str | None = None,
        shared_scopes: frozenset[str] | set[str] | None = None,
        is_admin: bool = False,
    ) -> bool:
        """Return whether a caller may access data carrying this scope."""
        if is_admin:
            return True
        if self.deny_all:
            return False
        if owner_user_id and owner_user_id in self.owner_user_ids:
            return True

        allowed = set(shared_scopes or ())
        if shared_scope:
            allowed.add(shared_scope)
        if allowed & self.shared_scopes:
            return True

        return not self.owner_user_ids and not self.shared_scopes

    def union(self, other: "ACLScope") -> "ACLScope":
        """Grant the union of both audiences without widening to public."""
        if self.deny_all:
            return other
        if other.deny_all:
            return self
        return ACLScope(
            owner_user_ids=self.owner_user_ids | other.owner_user_ids,
            shared_scopes=self.shared_scopes | other.shared_scopes,
        )

    def intersection(self, other: "ACLScope") -> "ACLScope":
        """Grant only audiences common to both scopes.

        Public is the unrestricted audience, so intersecting it with a
        restricted scope keeps the restricted scope. Two incompatible
        restricted scopes produce ``deny_all`` rather than public.
        """
        if self.deny_all or other.deny_all:
            return ACLScope(deny_all=True)
        if not self.owner_user_ids and not self.shared_scopes:
            return other
        if not other.owner_user_ids and not other.shared_scopes:
            return self
        owners = self.owner_user_ids & other.owner_user_ids
        shared = self.shared_scopes & other.shared_scopes
        if not owners and not shared:
            return ACLScope(deny_all=True)
        return ACLScope(owner_user_ids=frozenset(owners), shared_scopes=frozenset(shared))
