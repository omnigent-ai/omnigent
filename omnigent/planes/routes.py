"""Record target ownership by URL, the contract shared by plane implementations.

/v1/projects and /v1/factory belong to project on complete path segments. Only
/health is shared; all other URLs, including docs and the SPA, belong to session.
These rules record ownership without changing which routes each process serves.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from starlette.routing import BaseRoute, Mount, WebSocketRoute

Plane = Literal["session", "project"]
RoutePlane = Literal["session", "project", "shared"]

# Both processes need a dependency-free probe for process health.
SHARED_ROUTES = {"omnigent.server.app:create_app.health": "Process health probe"}

# Phase 0 serves only this read on project. Phase 2 moves targets here one at a time.
# Ticket writes move here so that their notifications are planned right after commit.
PROJECT_SERVED_NOW = frozenset(
    {
        "omnigent.factory.module:create_factory_router.get_factory_settings",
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


def route_identity(route: BaseRoute) -> str:
    """Identify a handler independently of its path aliases and HTTP methods."""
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
        if isinstance(self.route, Mount):
            return frozenset({"MOUNT"})
        if isinstance(self.route, WebSocketRoute):
            return frozenset({"WEBSOCKET"})
        return frozenset(getattr(self.route, "methods", ()))


def record_route_planes(routes: Sequence[BaseRoute]) -> tuple[PlaneRoute, ...]:
    """Record each route once, preserving route identity and registration order."""
    targets = target_route_planes(routes)
    return tuple(PlaneRoute(route, targets[getattr(route, "path", "") or "/"]) for route in routes)
