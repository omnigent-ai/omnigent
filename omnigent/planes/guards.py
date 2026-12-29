"""Read-only views of stores owned by the other plane.

See designs/PLANES.md for write ownership and cross-plane calls.
"""

from typing import Any, TypeVar, cast

# Add a Factory store to session when its last writing route or worker moves out.
READ_ONLY_STORES = {
    "project": frozenset({"conversation"}),
    "session": frozenset(),
    "all": frozenset(),
}

# Explicit reads keep newly added methods denied until their effects are reviewed.
CONVERSATION_READS = frozenset(
    {
        "list_pending_inputs_page",
        "list_pending_inputs",
        "list_pending_inputs_by_status",
        "get_session_recovery",
        "get_session_interruption_time",
        "list_host_conversation_ids",
        "list_host_startup_work_page",
        "get_conversation",
        "find_conversation_by_external_session_id",
        "get_runner_ids",
        "get_runner_liveness",
        "get_session_connectivity",
        "get_session_activity",
        "get_conversations",
        "list_child_conversation_ids_by_parent",
        "list_child_conversation_ids_page",
        "list_project_conversation_ids_page",
        "list_project_pending_periods_page",
        "list_side_chat_ids",
        "get_item",
        "has_item",
        "factory_delivery_saved",
        "transcript_boundary_after_item",
        "list_items",
        "list_latest_message_items_for_conversations",
        "list_conversations",
        "search",
        "get_labels",
        "get_session_family",
        "get_session_families",
        "get_daily_cost",
        "sum_daily_cost",
        "list_daily_costs",
        "get_daily_cost_state",
        "list_daily_cost_states",
        "get_session_owner",
        "get_session_owner_bounded",
        "get_session_owner_authority",
        "list_runner_session_statuses",
        "sessions_with_pending_inputs",
        "can_bind_profile_host",
        "get_runner_host_ids",
        "get_profile_host_binding",
        "get_profile_labels",
        "list_spawn_tree",
        "list_spawn_tree_usage",
        "list_spawn_tree_usage_page",
        "list_conversations_by_runner_id",
        "list_host_ids_for_runner",
        "list_session_roots_for_agent",
        "count_sessions_for_agent",
        "has_other_live_session_in_workspace",
        "storage_location",
        "conversation_storage_location",
        "supports_session_recovery",
    }
)


class PlaneWriteError(RuntimeError):
    """A process tried to use a store outside its write ownership."""


class _ReadOnlyStore:
    __slots__ = ("_name", "_plane", "_reads", "_store")

    def __init__(self, store: object, reads: frozenset[str], name: str, plane: str) -> None:
        self._store = store
        self._reads = reads
        self._name = name
        self._plane = plane

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._reads:
            raise PlaneWriteError(
                f"{self._name}.{name} is not allowed: "
                f"the {self._plane} plane holds this store read-only"
            )
        return getattr(self._store, name)


Store = TypeVar("Store")


def guard_store(store: Store, *, name: str, plane: str, reads: frozenset[str]) -> Store:
    """Preserve unlisted stores and expose only reviewed reads on listed stores."""
    if name not in READ_ONLY_STORES[plane]:
        return store
    return cast(Store, _ReadOnlyStore(store, reads, name, plane))
