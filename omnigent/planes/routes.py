"""Record target ownership by URL, the contract shared by plane implementations.

/v1/projects and /v1/factory belong to project on complete path segments. Only
/health is shared; all other URLs, including docs and the SPA, belong to session.
These rules record ownership without changing which routes each process serves.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from starlette.routing import BaseRoute, Mount, WebSocketRoute

Plane = Literal["session", "project"]
RoutePlane = Literal["session", "project", "shared"]

# Both processes need a dependency-free probe for process health.
SHARED_ROUTES = {"omnigent.server.app:create_app.health": "Process health probe"}

# The factory settings read the session plane drops from its own routes (the
# session plane serves every other factory route read-only or not at all).
FACTORY_SETTINGS_ROUTE = "omnigent.factory.module:create_factory_router.get_factory_settings"

# Phase 0 serves only this read on project. Phase 2 moves targets here one at a time.
# Ticket writes move here so that their notifications are planned right after commit.
PROJECT_SERVED_NOW = frozenset(
    {
        FACTORY_SETTINGS_ROUTE,
        "omnigent.factory.ticket_routes:create_ticket_router.delete_all_tickets",
        "omnigent.factory.ticket_routes:create_ticket_router.create_ticket",
        "omnigent.factory.ticket_routes:create_ticket_router.reassign_ticket_owner",
        "omnigent.factory.ticket_routes:create_ticket_router.update_ticket",
        "omnigent.factory.ticket_routes:create_ticket_router.comment_on_ticket",
        "omnigent.factory.ticket_routes:create_ticket_router.approve_sign_off",
        "omnigent.factory.ticket_routes:create_ticket_router.link_session",
        "omnigent.factory.ticket_routes:create_ticket_router.unlink_session",
        "omnigent.factory.ticket_routes:create_ticket_router.mark_seen",
    }
)

# Match complete path segments. All other URLs, including docs and the SPA, use session.
TARGET_ROUTE_RULES: tuple[tuple[str, Plane], ...] = (
    ("/v1/projects", "project"),
    ("/v1/factory", "project"),
)


def original_route(route: Any) -> Any:
    """Unwrap fastapi's ``RouteContext`` proxy to the route object it presents.

    ``iter_effective_routes`` yields these on fastapi 0.162+; they proxy the
    route's attributes (path with include prefixes applied, name, methods) but
    do not subclass it, so ``isinstance`` checks must see the wrapped route.
    """
    return getattr(route, "route", route)


def iter_effective_routes(routes: Sequence[BaseRoute]) -> Iterator[Any]:
    """Yield the app's routes with fastapi 0.162's included-router markers flattened.

    Since fastapi 0.162, ``include_router`` no longer copies the included
    router's routes into the parent list; it appends one marker route that hides
    the child routes — and their include prefixes — from anything walking
    ``app.routes``. fastapi's ``iter_route_contexts`` yields one prefix-applied
    view per route, in dispatch order (include order, then per-router
    registration order — the order that decides literal-over-parameter matches
    across routers). Older fastapi flattened includes at include time, so the
    plain list already is the effective one.
    """
    try:
        from fastapi.routing import iter_route_contexts
    except ImportError:  # fastapi < 0.162 flattened includes into the parent list
        yield from routes
        return
    yield from iter_route_contexts(routes)


def retain_routes(routes: list[BaseRoute], keep: Callable[[Any], bool]) -> None:
    """Filter ``routes`` in place, descending into fastapi 0.162's include markers.

    ``keep`` sees each route the way dispatch does: top-level routes as they
    are, included ones as the prefix-applied views of ``iter_effective_routes``
    (markers nest, so each view's path carries every include prefix between
    this list and the endpoint). Pruning edits the original routers the markers
    serve — a pruned-empty original drops its marker — so the retained list
    serves exactly the routes ``keep`` accepts, like the flat-list filtering
    older fastapi allowed at the same spots.
    """
    retained: list[BaseRoute] = []
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None and hasattr(included, "routes"):
            # Judge every descendant by its view from this list, where the
            # path is complete; a nested marker would present shorter ones.
            kept_ids = {
                id(original_route(view)) for view in iter_effective_routes([route]) if keep(view)
            }
            _retain_originals(included.routes, kept_ids)
            # fastapi caches each marker's flattened view keyed on the original
            # router's routes-version, which in-place edits do not bump.
            mark_changed = getattr(included, "_mark_routes_changed", None)
            if callable(mark_changed):
                mark_changed()
            if included.routes:
                retained.append(route)
            continue
        if keep(route):
            retained.append(route)
    routes[:] = retained


def _retain_originals(routes: list[BaseRoute], kept_ids: set[int]) -> None:
    """Keep only the routes whose original object ``kept_ids`` names, pruning markers."""
    retained: list[BaseRoute] = []
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None and hasattr(included, "routes"):
            _retain_originals(included.routes, kept_ids)
            # Same cache invalidation as in retain_routes, for nested markers.
            mark_changed = getattr(included, "_mark_routes_changed", None)
            if callable(mark_changed):
                mark_changed()
            if included.routes:
                retained.append(route)
            continue
        if id(route) in kept_ids:
            retained.append(route)
    routes[:] = retained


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
