"""An extension point for deployments that restrict which hosts a caller may use."""

from fastapi import Request

from omnigent.util.uuid import normalize_uuid


def has_request_host_check(request: Request) -> bool:
    """Whether a deployment host check is installed for this request."""
    return getattr(request.app.state, "request_host_check", None) is not None


async def check_request_host(request: Request, user_id: str | None, host_id: str) -> None:
    """An extension point for deployments that restrict which hosts a caller may use.

    Set ``app.state.request_host_check`` to an async callable taking
    ``(request, user_id, host_id)``. Pass the route's resolved caller as ``user_id``,
    or ``None`` with auth off. Factory routes pass the credential principal.
    The hook's return value is ignored; raise to refuse.
    It may raise ``HTTPException``; status, detail and headers propagate. The hook
    receives UUIDs as bare lowercase hex; the route retains the original value.
    Terminal transfer passes the source session's stored effective host, not a body id.
    Clone is the one case where a copied saved host is checked, since it creates a new task.
    A non-owner's unchanged resend of the stored placement never reaches the hook.
    No hook is installed by default. Existing ownership and launch checks still apply.
    """
    check = getattr(request.app.state, "request_host_check", None)
    if check is None:
        return
    await check(request, user_id, normalize_uuid(host_id))
