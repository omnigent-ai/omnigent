"""Who may use the embedded-browser action bridge.

The bridge has two ends. A session's bound runner requests an action after its
own policy evaluation, and the session owner's desktop app claims and resolves
it in that owner's browser. A session editor who posts to the bridge directly
skips the runner's policy and reaches the owner's browser, so each end is
checked against the principal that legitimately holds it.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import Any, Protocol

from fastapi import Request
from opentelemetry import metrics as otel_metrics
from opentelemetry.util.types import Attributes

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.server.auth import local_single_user_enabled
from omnigent.server.routes._auth_helpers import get_session_owner_id
from omnigent.stores.permission_store import PermissionStore

_OTEL_METER_NAME = "omnigent.browser_bridge"
UNAUTHORIZED_CALLERS_METRIC_NAME = "omnigent.browser_bridge.unauthorized_callers"

ROUTE_ACTION_REQUEST = "action_request"
ROUTE_ACTION_CLAIM = "action_claim"
ROUTE_ACTION_RESULT = "action_result"


class _CounterLike(Protocol):
    """Subset of the OpenTelemetry counter API used here."""

    def add(self, amount: int | float, attributes: Attributes = None) -> None:
        """Add a value with optional metric attributes."""


@lru_cache(maxsize=1)
def _unauthorized_callers() -> _CounterLike:
    return otel_metrics.get_meter(_OTEL_METER_NAME).create_counter(
        UNAUTHORIZED_CALLERS_METRIC_NAME,
        unit="{request}",
        description=(
            "Browser bridge requests from a caller that is not the session's bound runner "
            "(action_request) or its owner (action_claim, action_result), by route and by "
            "whether the request was refused."
        ),
    )


@telemetry_guarded
def record_unauthorized_caller(route: str, *, enforced: bool) -> None:
    """Count one bridge request from a caller without the route's authority.

    :param route: One of the ``ROUTE_*`` constants.
    :param enforced: Whether the request was refused.
    """
    _unauthorized_callers().add(1, {"route": route, "enforced": enforced})


def is_enforced(enforced: bool | Callable[[], bool] | None) -> bool:
    """Resolve the enforcement setting, which may be read per request.

    :param enforced: A fixed value, a callable returning one, or ``None`` (off).
    """
    if callable(enforced):
        return bool(enforced())
    return bool(enforced)


def is_bound_runner(request: Request, conversation: Any) -> bool:
    """Whether *request* carries the tunnel token of the runner bound to *conversation*."""
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if not token:
        return False
    runner_id = getattr(conversation, "runner_id", None)
    return isinstance(runner_id, str) and token_bound_runner_id(token) == runner_id


def is_session_owner(
    user_id: str | None,
    session_id: str,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether *user_id* owns *session_id*.

    A server with no permission store, or in local single-user mode, has one
    user and no collaborators, so every caller is the owner.
    """
    if permission_store is None or local_single_user_enabled():
        return True
    return user_id is not None and user_id == get_session_owner_id(session_id, permission_store)
