"""Record target ownership by URL, the contract shared by plane implementations.

/v1/projects and /v1/factory belong to project on complete path segments. Only
/health is shared; all other URLs, including docs and the SPA, belong to session.
These rules record ownership without changing which routes each process serves.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from starlette.routing import BaseRoute, Mount, WebSocketRoute

Plane = Literal["session", "project"]
RoutePlane = Literal["session", "project", "shared"]

# Both processes need a dependency-free probe for process health.
SHARED_ROUTES = {"omnigent.server.app:create_app.health": "Process health probe"}

# The factory settings read the session plane drops from its own routes (the
# session plane serves every other factory route read-only or not at all).
FACTORY_SETTINGS_ROUTE = "omnigent.factory.module:create_factory_router.get_factory_settings"

# Keep the client method and path beside the handler identity used by the server.
_TICKETS = "/v1/projects/{project_id}/tickets"
_TICKET = _TICKETS + "/{ticket_id}"
_TICKET_ROUTER = "omnigent.factory.ticket_routes:create_ticket_router."
PROJECT_ROUTE_HANDLERS = {
    ("GET", "/v1/projects/{project_id}/factory"): FACTORY_SETTINGS_ROUTE,
    ("POST", _TICKETS + ":delete-all"): _TICKET_ROUTER + "delete_all_tickets",
    ("POST", _TICKETS): _TICKET_ROUTER + "create_ticket",
    ("POST", _TICKET + "/owner"): _TICKET_ROUTER + "reassign_ticket_owner",
    ("PATCH", _TICKET): _TICKET_ROUTER + "update_ticket",
    ("POST", _TICKET + "/comments"): _TICKET_ROUTER + "comment_on_ticket",
    ("POST", _TICKET + "/sign-offs"): _TICKET_ROUTER + "approve_sign_off",
    ("PUT", _TICKET + "/sessions/{session_id}"): _TICKET_ROUTER + "link_session",
    ("DELETE", _TICKET + "/sessions/{session_id}"): _TICKET_ROUTER + "unlink_session",
    ("POST", _TICKET + "/seen"): _TICKET_ROUTER + "mark_seen",
}
PROJECT_SERVED_NOW = frozenset(PROJECT_ROUTE_HANDLERS.values())

# Match complete path segments. All other URLs, including docs and the SPA, use session.
TARGET_ROUTE_RULES: tuple[tuple[str, Plane], ...] = (
    ("/v1/projects", "project"),
    ("/v1/factory", "project"),
)


def original_route(route: Any) -> Any:
    """Unwrap fastapi's ``RouteContext`` proxy to the route object it presents.

    ``iter_effective_routes`` yields these on fastapi 0.137+; they proxy the
    route's attributes (path with include prefixes applied, name, methods) but
    do not subclass it, so ``isinstance`` checks must see the wrapped route.
    """
    return getattr(route, "route", route)


@dataclass(frozen=True)
class _IncludedRouteView:
    """The ``RouteContext`` shape for fastapi 0.137.0 and 0.137.1, which predate it.

    ``route`` is the original route; every other attribute reads the include's
    prefix-applied context, as ``RouteContext`` does from 0.137.2 on.
    """

    route: BaseRoute
    context: Any

    def __getattr__(self, name: str) -> Any:
        return getattr(self.context, name)


def iter_effective_routes(routes: Sequence[BaseRoute]) -> Iterator[Any]:
    """Yield the app's routes with fastapi's included-router markers flattened.

    Since fastapi 0.137, ``include_router`` no longer copies the included
    router's routes into the parent list; it appends one marker route that hides
    the child routes — and their include prefixes — from anything walking
    ``app.routes``. fastapi's ``iter_route_contexts`` (0.137.2+) yields one
    prefix-applied view per route, in dispatch order (include order, then
    per-router registration order — the order that decides literal-over-parameter
    matches across routers); 0.137.0 and 0.137.1 have the markers but only the
    private walk that helper wraps. Older fastapi flattened includes at include
    time, so the plain list already is the effective one.
    """
    try:
        from fastapi.routing import iter_route_contexts
    except ImportError:
        pass
    else:
        yield from iter_route_contexts(routes)
        return
    try:
        from fastapi.routing import _iter_routes_with_context
    except ImportError:  # fastapi < 0.137 flattened includes into the parent list
        yield from routes
        return
    for route, context in _iter_routes_with_context(routes):
        yield route if context is None else _IncludedRouteView(route, context)


def retain_routes(routes: list[BaseRoute], keep: Callable[[Any], bool]) -> None:
    """Filter ``routes`` in place, descending into fastapi 0.162's include markers.

    ``keep`` sees each route the way dispatch does: top-level routes as they
    are, included ones as the prefix-applied views of ``iter_effective_routes``
    (markers nest, so each view's path carries every include prefix between
    this list and the endpoint). Subtrees that lose routes are re-served from
    list-isolated clones behind fresh include markers, so the retained list
    serves exactly the routes ``keep`` accepts, like the flat-list filtering
    older fastapi allowed at the same spots. The two invariants that make the
    clone-and-fresh-marker shape load-bearing: the original routers must stay
    untouched, because module-level routers are shared with every later app
    built in this process; and a surviving marker's cached flattened view must
    never outlive a prune, which in-place edits cannot guarantee. Acceptance
    is by route-object identity — a route exposed twice under one marker's
    subtree stays served under both exposures if ``keep`` accepts either
    view — so predicates should key on route identity, or on a path that
    names one route; per-prefix filtering is not expressible.
    """
    retained: list[BaseRoute] = []
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None and hasattr(included, "routes"):
            # Judge every descendant by its view from this list, where the
            # path is complete; a nested marker would present shorter ones.
            views = list(iter_effective_routes([route]))
            kept_ids = {id(original_route(view)) for view in views if keep(view)}
            if len(kept_ids) == len(views):
                # Nothing dropped: leave the marker and its caches untouched.
                retained.append(route)
                continue
            clone = _pruned_clone(included, kept_ids)
            if clone is not None:
                retained.append(_fresh_marker(route, clone))
            continue
        if keep(route):
            retained.append(route)
    routes[:] = retained


def _fresh_marker(marker: Any, original_router: Any) -> Any:
    """A fresh include marker of ``marker``'s kind, serving ``original_router``.

    A fresh instance starts with empty candidate caches, so no view from
    before a prune can survive one.
    """
    constructor = cast(Any, type(marker))
    return constructor(original_router=original_router, include_context=marker.include_context)


def _pruned_clone(router: Any, kept_ids: set[int]) -> Any | None:
    """A router serving only ``kept_ids``, through fresh lists and markers.

    The clone shares the immutable route objects but owns fresh route lists
    and include markers, so serving from it reaches neither the original
    router (see ``retain_routes``) nor a marker cache predating the prune.
    Returns ``None`` when nothing survives. ``_low_priority_routes`` and
    ``_frontend_routes`` stay shared and unfiltered; omnigent registers no
    frontend routes today.
    """
    clone = copy.copy(router)
    retained: list[BaseRoute] = []
    for route in clone.routes:
        included = getattr(route, "original_router", None)
        if included is not None and hasattr(included, "routes"):
            nested = _pruned_clone(included, kept_ids)
            if nested is not None:
                retained.append(_fresh_marker(route, nested))
            continue
        if id(route) in kept_ids:
            retained.append(route)
    if not retained:
        return None
    clone.routes = retained
    return clone


def route_identity(route: BaseRoute) -> str:
    """Identify a handler independently of its path aliases and HTTP methods."""
    route = original_route(route)
    if isinstance(route, Mount):
        return f"mount:{route.name}"
    endpoint = getattr(route, "endpoint", None)
    module = getattr(endpoint, "__module__", "")
    name = getattr(endpoint, "__qualname__", "")
    return f"{module}:{name}".replace(".<locals>.", ".")


def target_route_planes(routes: Sequence[BaseRoute]) -> dict[str, RoutePlane]:
    """Resolve mounted URL paths using the ordered prefix rules and health exception."""
    result: dict[str, RoutePlane] = {}
    for route in routes:
        path = getattr(route, "path", "") or "/"
        if path == "/health":
            result[path] = "shared"
            continue
        result[path] = next(
            (
                plane
                for prefix, plane in TARGET_ROUTE_RULES
                if path == prefix or path.startswith(prefix + "/")
            ),
            "session",
        )
    return result


@dataclass(frozen=True)
class PlaneRoute:
    """One original route and its recorded target, including WebSockets and mounts."""

    route: BaseRoute
    target: RoutePlane

    @property
    def path(self) -> str:
        return getattr(self.route, "path", "") or "/"

    @property
    def methods(self) -> frozenset[str]:
        route = original_route(self.route)
        if isinstance(route, Mount):
            return frozenset({"MOUNT"})
        if isinstance(route, WebSocketRoute):
            return frozenset({"WEBSOCKET"})
        return frozenset(getattr(route, "methods", None) or ())


def record_route_planes(routes: Sequence[BaseRoute]) -> tuple[PlaneRoute, ...]:
    """Record each route once, preserving route identity and registration order."""
    effective = tuple(iter_effective_routes(routes))
    targets = target_route_planes(effective)
    return tuple(
        PlaneRoute(route, targets[getattr(route, "path", "") or "/"]) for route in effective
    )
