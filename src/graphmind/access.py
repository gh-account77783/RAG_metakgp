"""Which document collections a signed-in caller may read or change.

One rule for every interface: an app sees only the collections it owns, a person
sees the shared ones, and an administrator sees all of them. An MCP client acts
with the rights of whoever signed in.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .identity import IdentityPrincipal
    from .metadata import MetadataStore

SHARED_OWNER = ""


@dataclass(frozen=True, slots=True)
class Access:
    """Collection ids a caller may use; ``None`` means every collection."""

    readable: frozenset[str] | None
    writable: frozenset[str] | None = frozenset()

    def can_read(self, collection_id: str) -> bool:
        return self.readable is None or collection_id in self.readable

    def can_write(self, collection_id: str) -> bool:
        return self.writable is None or collection_id in self.writable


# The operator already owns the machine and its stores. Never use this for a request.
HOST_ACCESS = Access(readable=None, writable=None)


def access_for(principal: IdentityPrincipal, metadata: MetadataStore, *, write_scope: str) -> Access:
    """Resolve rights for this request. Anything unrecognised gets the least access."""
    may_write = write_scope in principal.scopes
    if principal.kind == "app":
        owned = metadata.collection_ids(principal.subject)
        return Access(owned, owned if may_write else frozenset())
    if principal.kind == "person" and principal.role == "admin":
        return Access(None, None if may_write else frozenset())
    if principal.kind == "person":
        return Access(metadata.collection_ids(SHARED_OWNER))
    return Access(frozenset())
