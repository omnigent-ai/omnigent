"""An extension point for deployments that restrict which hosts a caller may use."""

from fastapi import Request

from omnigent.util.uuid import normalize_uuid


async def check_request_host(request: Request, host_id: str) -> None:
    """An extension point for deployments that restrict which hosts a caller may use.

    Set ``app.state.request_host_check`` to an async callable taking ``(request, host_id)``.
    The hook's return value is ignored; raise to refuse.
    It may raise ``HTTPException``; status, detail and headers propagate. The hook
    receives UUIDs as bare lowercase hex; the route retains the original value.
    Terminal transfer passes the source session's stored effective host, not a body id.
    No hook is installed by default. Existing ownership and launch checks still apply.
    """
    check = getattr(request.app.state, "request_host_check", None)
    if check is None:
        return
    await check(request, normalize_uuid(host_id))
