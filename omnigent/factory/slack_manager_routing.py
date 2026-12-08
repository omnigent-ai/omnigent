"""Bounded replay for Factory manager setup, outside ordinary session routing."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

import httpx

#: Marks a setup request whose client resends a routing refusal; Link answers others
#: with the saved link instead of refusing it.
MANAGER_SETUP_REPLAY_HEADER = "X-Omnigent-Manager-Setup-Replay"


def manager_setup_request(request: httpx.Request) -> bool:
    """Select Factory setup URLs without reading a body or starting any work."""
    return (
        request.method == "POST"
        and re.search(r"/v1/projects/[^/]+/slack/links(?:/[^/]+/repair)?$", request.url.path)
        is not None
    )


async def route_manager_setup(
    request: httpx.Request, send: Callable[[httpx.Request], Awaitable[httpx.Response]]
) -> httpx.Response:
    """Leave ordinary requests untouched; replay only a certified manager refusal."""
    from omnigent.session_host import (
        _readdress_to_refused_host,
        _wrong_replica_refusal,
        address_request,
    )

    if not manager_setup_request(request):
        return await send(request)
    # Preserve ordinary streaming requests: only caller-buffered bodies can be replayed.
    try:
        _ = request.content
    except httpx.RequestNotRead:
        return await send(request)
    request.headers[MANAGER_SETUP_REPLAY_HEADER] = "1"
    response = await send(request)
    refusal = await _wrong_replica_refusal(response)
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
    repeated = await _wrong_replica_refusal(response)
    if (
        named
        and repeated is not None
        and "slice_key" in repeated
        and repeated["slice_key"] is None
    ):
        await response.aclose()
        address_request(request, base_url, "")
        response = await send(request)
        repeated = await _wrong_replica_refusal(response)
    if repeated is not None:
        await response.aclose()
        return httpx.Response(
            400,
            json={"error": repeated | {"message": "Your host just moved; try again."}},
            request=request,
        )
    return response
