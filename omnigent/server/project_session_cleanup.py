"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.stores.conversation_store import ProjectFenceOptions

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime


def project_fence_options(
    factory: FactoryRuntime | None, caller_id: str | None
) -> ProjectFenceOptions:
    """Keep off callers dark; check the destination owner under its store lock."""
    if factory is not None and factory.may_be_enabled() and factory.enabled_for(caller_id):
        return {"fence_project": factory.enabled_for}
    return {}
