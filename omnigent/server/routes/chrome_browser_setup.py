"""Routes the Chrome browser tab calls to set up or reset its host's Chrome profile.

Only the session's owner who also owns its host may call them, and only while the
server enables the Chrome browser, which every route checks on each request. The server forwards
each call to the session's host as a ``host.chrome_profile_setup*`` or
``host.chrome_profile_reset`` frame; the host runs the setup and its runners show
progress from the host's state file. A host too old to advertise
:data:`CAP_CHROME_PROFILE_SETUP_FLOW` gets ``not_supported`` without a frame, as does
a setup with a ``start_url`` on a host without :data:`CAP_CHROME_MANUAL_SIGN_IN`.

Settings reads and saves a host's own profile setup setting through
``/hosts/{host_id}/chrome_browser/profile_setup``, and turns host-owned Chrome on or
off through ``/hosts/{host_id}/chrome_browser/host_chrome``, for the host's owner only.

``/chrome_browser/profile_setup`` gives any signed-in user the deployment's profile
setup setting, with no session or host, for the desktop app's Mac Chrome sign-in.

``.../chrome_browser/copy_sign_ins`` copies the owner's cookies for chosen sites
from their everyday Google Chrome on the host into its running Chrome (``POST``),
or says what a copy would use (``GET``), through ``host.chrome_copy_sign_ins``; a
host without :data:`CAP_CHROME_COPY_SIGN_INS` gets ``not_supported``.
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.host.chrome_profile_setup import INVALID_START_PAGE
from omnigent.host.frames import (
    CAP_CHROME_BROWSER_CONFIG,
    CAP_CHROME_COPY_ALL_SIGN_INS,
    CAP_CHROME_COPY_SIGN_INS,
    CAP_CHROME_MANUAL_SIGN_IN,
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    CAP_CHROME_PROFILE_SETUP_FLOW,
    HostChromeBrowserConfigFrame,
    HostChromeCopySignInsFrame,
    HostChromeProfileResetFrame,
    HostChromeProfileSetupCancelFrame,
    HostChromeProfileSetupConfigFrame,
    HostChromeProfileSetupFrame,
    HostChromeProfileSetupStatusFrame,
)
from omnigent.runner.chrome_browser import navigable_url
from omnigent.runner.chrome_browser_profile import (
    ChromeBrowserProfileSetup,
    normalize_sign_in_domains,
    profile_setup_error,
)
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import (
    CHROME_BROWSER_PROFILE_SETUP_GATE,
    DeploymentGate,
    Feature,
    FeatureFlags,
    deployment_gate_enabled,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import is_session_owner, require_access, require_user
from omnigent.server.routes._host_access import HostAccessCheck
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.server.routes.hosts import proxy_host_rpc
from omnigent.stores import ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore

_START_TIMEOUT_S: Final[float] = 30.0
_STATUS_TIMEOUT_S: Final[float] = 15.0
# Cancel and reset wait for the host to relaunch its Chrome.
_CANCEL_TIMEOUT_S: Final[float] = 120.0
_RESET_TIMEOUT_S: Final[float] = 120.0
_CONFIG_TIMEOUT_S: Final[float] = 15.0
# Turning host-owned Chrome off waits for Chrome to stop.
_HOST_CHROME_TIMEOUT_S: Final[float] = 30.0
# A copy may wait on macOS's Keychain prompt (the host gives it 90 s).
_COPY_TIMEOUT_S: Final[float] = 120.0
_COPY_PREVIEW_TIMEOUT_S: Final[float] = 15.0

_STATUS_CODES: Final[dict[str, int]] = {
    "started": 200,
    "already_running": 200,
    "ok": 200,
    "rate_limited": 429,
    "busy": 409,
    "unavailable": 409,
    "not_found": 404,
    "invalid": 422,
    "set_by_deployment": 409,
    "refused": 409,
    # Setup states, for the status route.
    "running": 200,
    "idle": 200,
    "failed": 200,
}


class ChromeBrowserSetupStartRequest(BaseModel):
    """Optional body for starting setup."""

    start_url: str | None = None
    """An http(s) page to open the sign-in window at, in place of the profile
    setup setting's start page. With it, setup runs even without a setting."""


class ChromeBrowserCopySignInsRequest(BaseModel):
    """Optional body for copying sign-ins."""

    domains: list[str] | None = None
    """Bare domains to copy, each with its subdomains, e.g. ``["example.com"]``;
    the host's ``copy_sign_in_domains`` setting when omitted."""
    all_sites: bool = False
    """Copy every site the owner's everyday Chrome has; ``domains`` is ignored."""


class ChromeBrowserHostChromeSaveRequest(BaseModel):
    """Body for turning a host's own Chrome on or off."""

    enabled: bool


class ChromeBrowserProfileSetupSaveRequest(BaseModel):
    """Body for saving a host's own profile setup setting."""

    profile_setup: dict[str, Any] | None
    """The ``ChromeBrowserProfileSetup`` fields, or ``null`` to remove the saved setting."""


CHROME_BROWSER_TURNED_OFF: Final[str] = "The Chrome browser is turned off on this server."


def require_chrome_browser(request: Request) -> None:
    """Answer 404 unless the server enables the Chrome browser, read on each request.

    Runs before any route's own work, so a flag turned off live costs no host lookup or RPC.
    """
    flags = getattr(request.app.state, "feature_flags", FeatureFlags())
    if not flags.enabled(Feature.CHROME_BROWSER):
        raise OmnigentError(CHROME_BROWSER_TURNED_OFF, code=ErrorCode.NOT_FOUND)


def _response(status: str, http_status: int | None = None, **fields: Any) -> JSONResponse:
    content = {"status": status, **{key: value for key, value in fields.items() if value}}
    return JSONResponse(status_code=http_status or _STATUS_CODES.get(status, 502), content=content)


def create_chrome_browser_setup_router(
    *,
    host_registry: HostRegistry,
    conversation_store: ConversationStore,
    host_store: HostStore | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    deployment_profile_setup: ChromeBrowserProfileSetup | None = None,
    chrome_browser_profile_setup_enabled: DeploymentGate = True,
) -> APIRouter:
    """
    Build the router for Chrome browser profile setup and reset.

    Each route answers JSON with a ``status``: ``started``, ``already_running``,
    ``rate_limited``, ``unavailable``, ``not_supported``, ``offline``, ``ok``,
    ``busy`` or ``not_found``, plus an ``error`` to show when one applies.

    :param host_registry: Live host connections, to reach the session's host.
    :param conversation_store: Resolves a session to its host.
    :param host_store: Host records, for the host-owner check; ``None`` when the
        server has no hosts.
    :param auth_provider: Authenticates the caller; ``None`` when auth is off.
    :param permission_store: Session grants; ``None`` disables the owner check.
    :param deployment_profile_setup: The profile setup setting this server sends
        hosts, which wins over a host's own; ``None`` when it sends none.
    :param chrome_browser_profile_setup_enabled: Static or callable deployment gate,
        resolved in a worker thread once per profile-setup configuration request.
        See :func:`omnigent.server.app.create_app` for the callable contract and
        the effect of gate changes on connected hosts.
    :returns: An :class:`APIRouter` carrying the routes.
    """

    prepared_deployment = (
        deployment_profile_setup.to_json_object() if deployment_profile_setup is not None else None
    )
    blocks_host_save = (
        deployment_profile_setup is not None
        and deployment_profile_setup.guides_sign_in
        and bool(deployment_profile_setup.copy_sign_in_domains)
    )

    def current_deployment_profile_setup() -> dict[str, Any] | None:
        return (
            prepared_deployment
            if deployment_gate_enabled(
                chrome_browser_profile_setup_enabled, CHROME_BROWSER_PROFILE_SETUP_GATE
            )
            else None
        )

    deployment_dependency = Depends(current_deployment_profile_setup)
    router = APIRouter(
        dependencies=[Depends(require_chrome_browser), Depends(HostAccessCheck(auth_provider))]
    )

    async def owned_host(request: Request, session_id: str) -> HostConnection | JSONResponse:
        user_id = require_user(request, auth_provider)
        await require_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        # Owner access includes admins; the session's real owner must ask.
        if conversation is not None and not await asyncio.to_thread(
            is_session_owner,
            user_id,
            conversation,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise OmnigentError(
                "Only the session's owner can set up its host's Chrome browser",
                code=ErrorCode.FORBIDDEN,
            )
        host_id = None
        if conversation is not None:
            from omnigent.runner.routing import routing_host_id

            host_id = await asyncio.to_thread(routing_host_id, conversation, conversation_store)
        host = None
        if host_id and host_store is not None:
            # The profile is the host's, shared by all its sessions, so session
            # access alone (which admins have everywhere) isn't enough.
            host = await asyncio.to_thread(
                resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
            )
        conn = host_registry.get(host_id) if host_id else None
        if conn is None:
            absent = host_absent_error(host) if host is not None else None
            if isinstance(absent, WrongReplicaError):
                raise absent
            return _response(
                "offline", 409, error="This session's host isn't connected to this server."
            )
        if CAP_CHROME_PROFILE_SETUP_FLOW not in conn.hello.capabilities:
            return _response(
                "not_supported",
                409,
                error="This session's host is too old to set up the Chrome browser. Update it.",
            )
        return conn

    @router.post("/sessions/{session_id}/resources/chrome_browser/setup")
    async def start_chrome_browser_setup(
        request: Request, session_id: str, body: ChromeBrowserSetupStartRequest | None = None
    ) -> JSONResponse:
        """Open the sign-in window on the session's host; joins one already running."""
        conn = await owned_host(request, session_id)
        if isinstance(conn, JSONResponse):
            return conn
        start_url = body.start_url if body is not None else None
        if start_url is not None:
            start_url = navigable_url(start_url)
            if start_url is None:
                raise OmnigentError(INVALID_START_PAGE, code=ErrorCode.INVALID_INPUT)
            if CAP_CHROME_MANUAL_SIGN_IN not in conn.hello.capabilities:
                return _response(
                    "not_supported",
                    409,
                    error=(
                        "This session's host is too old to sign the browser in from a start "
                        "page. Update it."
                    ),
                )
        request_id = secrets.token_hex(8)
        setup_id = secrets.token_hex(16)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_profile_setup_starts,
            frame=HostChromeProfileSetupFrame(
                request_id=request_id,
                setup_id=setup_id,
                session_id=session_id,
                start_url=start_url,
            ),
            timeout_s=_START_TIMEOUT_S,
            action="start Chrome browser setup",
        )
        return _response(
            str(result.get("status")),
            setup_id=result.get("setup_id"),
            error=result.get("error"),
            close_when_done=result.get("close_when_done") is True,
        )

    @router.get("/sessions/{session_id}/resources/chrome_browser/setup")
    async def get_chrome_browser_setup(request: Request, session_id: str) -> JSONResponse:
        """The host's setup state: ``running``, ``idle`` or ``failed``, read from the host.

        ``sign_in_available`` is true when the host can open a sign-in window at a
        start page the owner chooses.
        """
        conn = await owned_host(request, session_id)
        if isinstance(conn, JSONResponse):
            return conn
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_profile_setup_statuses,
            frame=HostChromeProfileSetupStatusFrame(request_id=request_id),
            timeout_s=_STATUS_TIMEOUT_S,
            action="report Chrome browser setup",
        )
        if result.get("status") != "ok":
            return _response(str(result.get("status")), error=result.get("error"))
        if result.get("setup_id"):
            status = "running"
        else:
            status = "failed" if result.get("state") == "setup_failed" else "idle"
        return _response(
            status,
            setup_id=result.get("setup_id"),
            started_by_session=result.get("started_by_session"),
            setup_completed_at=result.get("setup_completed_at"),
            sign_in_available=(
                CAP_CHROME_MANUAL_SIGN_IN in conn.hello.capabilities
                and result.get("sign_in_available") is True
            ),
            # The host answered, so it owns its Chrome; the copy says itself if it can't run.
            copy_sign_ins_available=CAP_CHROME_COPY_SIGN_INS in conn.hello.capabilities,
            # Every site in one copy; without it a pane offers chosen sites only.
            copy_all_sign_ins_available=CAP_CHROME_COPY_ALL_SIGN_INS in conn.hello.capabilities,
            # A running setup's message is progress, not an error.
            **{"message" if status == "running" else "error": result.get("message")},
        )

    @router.post("/sessions/{session_id}/resources/chrome_browser/setup/cancel")
    async def cancel_chrome_browser_setup(request: Request, session_id: str) -> JSONResponse:
        """Close the sign-in window of the host's running setup and relaunch Chrome as it was."""
        conn = await owned_host(request, session_id)
        if isinstance(conn, JSONResponse):
            return conn
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_profile_setup_cancels,
            # No id: the host cancels whichever setup runs, even one started
            # before this server or connection knew of it.
            frame=HostChromeProfileSetupCancelFrame(request_id=request_id),
            timeout_s=_CANCEL_TIMEOUT_S,
            action="cancel Chrome browser setup",
        )
        return _response(str(result.get("status")), error=result.get("error"))

    @router.post("/sessions/{session_id}/resources/chrome_browser/reset")
    async def reset_chrome_browser(request: Request, session_id: str) -> JSONResponse:
        """Delete the host's Chrome profile and relaunch it signed out."""
        conn = await owned_host(request, session_id)
        if isinstance(conn, JSONResponse):
            return conn
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_profile_resets,
            frame=HostChromeProfileResetFrame(request_id=request_id, session_id=session_id),
            timeout_s=_RESET_TIMEOUT_S,
            action="reset the Chrome browser",
        )
        return _response(str(result.get("status")), error=result.get("error"))

    async def copy_sign_ins(
        request: Request,
        session_id: str,
        *,
        preview: bool,
        domains: list[str] | None = None,
        all_sites: bool = False,
    ) -> JSONResponse:
        conn = await owned_host(request, session_id)
        if isinstance(conn, JSONResponse):
            return conn
        if CAP_CHROME_COPY_SIGN_INS not in conn.hello.capabilities:
            return _response(
                "not_supported",
                409,
                error="This session's host is too old to copy sign-ins. Update Omnigent on it.",
            )
        if all_sites and CAP_CHROME_COPY_ALL_SIGN_INS not in conn.hello.capabilities:
            # An older host would read the missing domains as its setting's few sites.
            return JSONResponse(
                status_code=409,
                content={
                    "status": "refused",
                    "reason": "all_sites_unsupported",
                    "error": "This session's host can import chosen sites only. Pick sites, or "
                    "update Omnigent on the host.",
                },
            )
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_copy_sign_ins,
            frame=HostChromeCopySignInsFrame(
                request_id=request_id,
                session_id=session_id,
                preview=preview,
                domains=domains,
                all_sites=all_sites,
            ),
            timeout_s=_COPY_PREVIEW_TIMEOUT_S if preview else _COPY_TIMEOUT_S,
            action="copy Chrome sign-ins",
        )
        status = str(result.get("status"))
        content: dict[str, Any] = {"status": status}
        for key in ("error", "reason", "source_profile"):
            if result.get(key) is not None:
                content[key] = result[key]
        if status in {"ok", "failed"}:
            for key in ("copied", "skipped"):
                content[key] = result.get(key, 0)
            # A copy of every site: totals, its lists cut to a page of names on receipt.
            for key in ("sites_total", "sites_copied_total"):
                if result.get(key) is not None:
                    content[key] = result[key]
            for key in (
                "domains",
                "domains_copied",
                "domains_without_cookies",
                "domains_rejected",
            ):
                content[key] = result.get(key, [])
        # Here "failed" is a copy Chrome broke off, not a setup state.
        http_status = 502 if status == "failed" else _STATUS_CODES.get(status, 502)
        return JSONResponse(status_code=http_status, content=content)

    @router.get("/sessions/{session_id}/resources/chrome_browser/copy_sign_ins")
    async def preview_chrome_browser_copy_sign_ins(
        request: Request, session_id: str
    ) -> JSONResponse:
        """What a copy would use: the everyday Chrome profile and the setting's domains.

        Answers ``refused`` with a ``reason`` when a copy can't run on this host.
        """
        return await copy_sign_ins(request, session_id, preview=True)

    @router.post("/sessions/{session_id}/resources/chrome_browser/copy_sign_ins")
    async def copy_chrome_browser_sign_ins(
        request: Request, session_id: str, body: ChromeBrowserCopySignInsRequest | None = None
    ) -> JSONResponse:
        """Copy the owner's cookies for the listed sites from their Chrome into the host's.

        Answers ``copied``, ``domains_without_cookies``, ``domains_rejected`` and
        ``skipped``. The host's Chrome keeps running.
        """
        if body is not None and body.all_sites:
            return await copy_sign_ins(request, session_id, preview=False, all_sites=True)
        domains = body.domains if body is not None else None
        if domains is not None:
            try:
                domains = normalize_sign_in_domains(domains)
            except ValueError as exc:
                return _response("invalid", error=f"Couldn't copy: {exc}.")
            if not domains:
                return _response("invalid", error="Add at least one site to copy.")
        return await copy_sign_ins(request, session_id, preview=False, domains=domains)

    async def owned_host_by_id(
        request: Request,
        host_id: str,
        *,
        capability: str = CAP_CHROME_PROFILE_SETUP_CONFIG,
        too_old: str = "This host is too old to save a profile setup setting. Update it.",
    ) -> HostConnection | JSONResponse:
        user_id = require_user(request, auth_provider)
        if host_store is None:
            return _response("not_found", error="This server has no hosts.")
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
        )
        conn = host_registry.get(host_id)
        if conn is None:
            absent = host_absent_error(host)
            if isinstance(absent, WrongReplicaError):
                raise absent
            return _response("offline", 409, error="This host isn't connected to this server.")
        if capability not in conn.hello.capabilities:
            return _response("not_supported", 409, error=too_old)
        return conn

    async def request_profile_setup_config(
        conn: HostConnection,
        deployment: dict[str, Any] | None,
        *,
        save: bool = False,
        profile_setup: dict[str, Any] | None = None,
    ) -> JSONResponse:
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_profile_setup_configs,
            frame=HostChromeProfileSetupConfigFrame(
                request_id=request_id, save=save, profile_setup=profile_setup
            ),
            timeout_s=_CONFIG_TIMEOUT_S,
            action=f"{'save' if save else 'read'} the Chrome browser profile setup",
        )
        status = str(result.get("status"))
        if status != "ok":
            # "failed" here is the host's write failing, not a failed setup.
            return _response(
                status, 502 if status == "failed" else None, error=result.get("error")
            )
        return JSONResponse(
            {
                "status": "ok",
                "deployment": deployment,
                "saved": result.get("profile_setup"),
                "environment": result.get("environment"),
            }
        )

    @router.get("/chrome_browser/profile_setup")
    async def get_chrome_browser_deployment_profile_setup(
        request: Request,
        deployment: dict[str, Any] | None = deployment_dependency,
    ) -> JSONResponse:
        """The server's profile setup setting, which wins over a host's own; ``null`` if none
        or while the deployment gate is off."""
        require_user(request, auth_provider)
        return JSONResponse({"deployment": deployment})

    @router.get("/hosts/{host_id}/chrome_browser/profile_setup")
    async def get_host_chrome_browser_profile_setup(
        request: Request,
        host_id: str,
        deployment: dict[str, Any] | None = deployment_dependency,
    ) -> JSONResponse:
        """The host's saved profile setup setting, and the server's, which wins when set."""
        conn = await owned_host_by_id(request, host_id)
        if isinstance(conn, JSONResponse):
            return conn
        return await request_profile_setup_config(conn, deployment)

    @router.put("/hosts/{host_id}/chrome_browser/profile_setup")
    async def save_host_chrome_browser_profile_setup(
        request: Request,
        host_id: str,
        body: ChromeBrowserProfileSetupSaveRequest,
        deployment: dict[str, Any] | None = deployment_dependency,
    ) -> JSONResponse:
        """Save the host's own profile setup setting, for sessions started afterwards."""
        conn = await owned_host_by_id(request, host_id)
        if isinstance(conn, JSONResponse):
            return conn
        # The host takes guided setup and copy sites from separate settings, so a
        # server setting blocks saving only when it sets both.
        if deployment is not None and blocks_host_save:
            return _response(
                "set_by_deployment",
                error="This server sets the profile setup for every host; it can't change here.",
            )
        profile_setup = None
        if body.profile_setup is not None:
            try:
                profile_setup = ChromeBrowserProfileSetup.model_validate(
                    body.profile_setup
                ).to_json_object()
            except ValidationError as exc:
                return _response("invalid", error=profile_setup_error(exc))
        return await request_profile_setup_config(
            conn, deployment, save=True, profile_setup=profile_setup
        )

    async def request_host_chrome(
        request: Request, host_id: str, *, save: bool = False, enabled: bool = False
    ) -> JSONResponse:
        conn = await owned_host_by_id(
            request,
            host_id,
            capability=CAP_CHROME_BROWSER_CONFIG,
            too_old="This host is too old to manage its Chrome browser here. Update it.",
        )
        if isinstance(conn, JSONResponse):
            return conn
        request_id = secrets.token_hex(8)
        result = await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=conn,
            request_id=request_id,
            pending=conn.pending_chrome_browser_configs,
            frame=HostChromeBrowserConfigFrame(request_id=request_id, save=save, enabled=enabled),
            timeout_s=_HOST_CHROME_TIMEOUT_S if save else _CONFIG_TIMEOUT_S,
            action=f"{'change' if save else 'read'} the host's Chrome browser",
        )
        status = str(result.get("status"))
        content: dict[str, Any] = {
            "status": status,
            **{
                key: result.get(key) is True
                for key in ("enabled", "saved", "requested_by_flag", "external")
            },
        }
        if result.get("error"):
            content["error"] = result["error"]
        # "failed": a host write failed (the off marker or config.yaml), not a setup state.
        http_status = 502 if status == "failed" else _STATUS_CODES.get(status, 502)
        return JSONResponse(status_code=http_status, content=content)

    @router.get("/hosts/{host_id}/chrome_browser/host_chrome")
    async def get_host_chrome_browser_host_chrome(request: Request, host_id: str) -> JSONResponse:
        """Whether the host runs its own Chrome for the Chrome browser tab, and why."""
        return await request_host_chrome(request, host_id)

    @router.put("/hosts/{host_id}/chrome_browser/host_chrome")
    async def save_host_chrome_browser_host_chrome(
        request: Request, host_id: str, body: ChromeBrowserHostChromeSaveRequest
    ) -> JSONResponse:
        """Start or stop the host's own Chrome now and save it in the host's config.yaml."""
        return await request_host_chrome(request, host_id, save=True, enabled=body.enabled)

    return router
