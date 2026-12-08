"""Read-only views of stores owned by the other plane."""

from collections.abc import Callable
from typing import Any, TypeVar, cast

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.server.feature_flags import FeatureFlags, two_plane_enabled


class _PlaneDisabled(Exception):
    """Stop an in-flight response when its plane gate closes."""


class TwoPlaneMiddleware:
    """Close split listeners before request work and activate senders on enabled traffic."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        feature_flags: Callable[[], FeatureFlags],
        on_enabled: Callable[[], None],
    ) -> None:
        self.app = app
        self._feature_flags = feature_flags
        self._on_enabled = on_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            if not two_plane_enabled(self._feature_flags()):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1013})
                else:
                    await JSONResponse(
                        {"detail": "Separate planes are disabled"}, status_code=503
                    )(scope, receive, send)
                return
            self._on_enabled()
            if scope["type"] == "websocket":
                closed = False

                async def close() -> None:
                    nonlocal closed
                    if not closed:
                        closed = True
                        await send({"type": "websocket.close", "code": 1013})

                async def gated_receive() -> Any:
                    if not two_plane_enabled(self._feature_flags()):
                        await close()
                        return {"type": "websocket.disconnect", "code": 1013}
                    message = await receive()
                    if not two_plane_enabled(self._feature_flags()):
                        await close()
                        return {"type": "websocket.disconnect", "code": 1013}
                    return message

                async def gated_send(message: Any) -> None:
                    if not two_plane_enabled(self._feature_flags()):
                        await close()
                    elif not closed:
                        await send(message)

                await self.app(scope, gated_receive, gated_send)
                return
            started = False
            finished = False

            async def end_http() -> None:
                nonlocal finished
                if finished or started:
                    return
                await JSONResponse({"detail": "Separate planes are disabled"}, status_code=503)(
                    scope, receive, send
                )
                finished = True

            async def http_receive() -> Any:
                if not two_plane_enabled(self._feature_flags()):
                    await end_http()
                    raise _PlaneDisabled
                message = await receive()
                if not two_plane_enabled(self._feature_flags()):
                    await end_http()
                    raise _PlaneDisabled
                return message

            async def http_send(message: Any) -> None:
                nonlocal started, finished
                if not two_plane_enabled(self._feature_flags()):
                    await end_http()
                    raise _PlaneDisabled
                if message["type"] == "http.response.start":
                    started = True
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    finished = True

            try:
                await self.app(scope, http_receive, http_send)
            except* _PlaneDisabled:
                if started and not finished:
                    raise
            return
        await self.app(scope, receive, send)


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
        "get_session_recovery",
        "get_session_interruption_time",
        "list_host_conversation_ids",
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
        "list_side_chat_ids",
        "get_item",
        "transcript_boundary_after_item",
        "list_items",
        "list_latest_message_items_for_conversations",
        "list_conversations",
        "search",
        "get_labels",
        "list_projects",
        "get_session_family",
        "get_session_families",
        "get_daily_cost",
        "sum_daily_cost",
        "list_daily_costs",
        "get_daily_cost_state",
        "list_daily_cost_states",
        "get_session_owner",
        "get_session_owner_authority",
        "list_runner_session_statuses",
        "can_bind_profile_host",
        "get_runner_host_ids",
        "get_profile_host_binding",
        "get_profile_labels",
        "list_spawn_tree",
        "list_spawn_tree_usage",
        "list_conversations_by_runner_id",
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
