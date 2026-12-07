"""Bounded replay for Factory manager setup, outside ordinary session routing."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

import httpx


async def _certified_refusal(
    response: httpx.Response, *, require_replay_safe: bool
) -> dict | None:
    from omnigent.session_host import _wrong_replica_refusal

    refusal = await _wrong_replica_refusal(response)
    if require_replay_safe and (refusal is None or refusal.get("replay_safe") is not True):
        return None
    return refusal


async def route_manager_setup(
    request: httpx.Request, send: Callable[[httpx.Request], Awaitable[httpx.Response]]
) -> httpx.Response:
    """Leave ordinary requests untouched; replay only a certified manager refusal."""
    from omnigent.session_host import _readdress_to_refused_host, address_request

    setup = (
        request.method == "POST"
        and re.search(r"/v1/projects/[^/]+/slack/links(?:/[^/]+/repair)?$", request.url.path)
    ) or (request.method == "PATCH" and re.search(r"/v1/scheduled-tasks/[^/]+$", request.url.path))
    if not setup:
        return await send(request)
    # Preserve ordinary streaming requests: only caller-buffered bodies can be replayed.
    try:
        _ = request.content
    except httpx.RequestNotRead:
        return await send(request)
    response = await send(request)
    refusal = await _certified_refusal(response, require_replay_safe=request.method == "PATCH")
    if refusal is None or "slice_key" not in refusal:
        return response
    named = refusal["slice_key"]
    if not isinstance(named, str) and named is not None:
        return response
    await response.aclose()
    base_path = request.url.path.partition("/v1/")[0]
    base_url = str(request.url.copy_with(path=base_path, query=None))
    _readdress_to_refused_host(request, base_url, named or "")
    response = await send(request)
    repeated = await _certified_refusal(response, require_replay_safe=request.method == "PATCH")
    if (
        named
        and repeated is not None
        and "slice_key" in repeated
        and repeated["slice_key"] is None
    ):
        await response.aclose()
        address_request(request, base_url, "")
        response = await send(request)
        repeated = await _certified_refusal(
            response, require_replay_safe=request.method == "PATCH"
        )
    if repeated is not None:
        await response.aclose()
        return httpx.Response(
            400,
            json={"error": repeated | {"message": "Your host just moved; try again."}},
            request=request,
        )
    return response
