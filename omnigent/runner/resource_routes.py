"""Runner routes for a session's resources: environments, terminals, files, and GitHub."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import mimetypes
import os
import re
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.terminals.registry import TerminalListEntry, TerminalRegistry

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.responses import RangeNotSatisfiable
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent._platform import normalize_interactive_shells
from omnigent.entities.environment_filesystem import OWNER_ONLY_WRITE_ERROR_CODE
from omnigent.entities.session_resources import (
    DEFAULT_ENVIRONMENT_ID,
    SessionResourceView,
    resolve_terminal_entry_by_resource_id,
    session_resource_view_to_dict,
    terminal_resource_id,
    wait_for_terminal_entry_by_resource_id,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import native_terminal_name
from omnigent.inner.terminal import CwdOverrideRefused
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_agent_name,
    native_coding_agent_for_terminal_name,
)
from omnigent.runner.app_support import (
    _BodyRequest,
    _client_safe_error_detail,
    _CommentRelayBinding,
    _require_full_native_lock_coverage,
    _ResourceType,
    _SpecEntry,
)
from omnigent.runner.environment_filesystem import harness_config_write_refusal
from omnigent.runner.native import (
    _COST_POPUP_REPOP_TASKS,
    _REPL_TERMINAL_NAME,
    _REPL_TERMINAL_SESSION_KEY,
    NativeLaunchContext,
    _antigravity_startup_agent_spec,
    _auto_create_qwen_terminal,
    _auto_create_repl_terminal,
    _claude_native_bridge_id_for_session,
    _codex_ensure_response_with_policy_notice,
    _ensure_native_terminal,
    _is_runner_owned_antigravity_terminal,
    _is_runner_owned_codex_terminal,
    _log_terminal_lookup_miss,
    _publish_tmux_target_for_bridge,
    _readvertise_live_claude_tmux_target,
    _resolved_spec_workdir,
    _unwrap_resolved_spec,
)
from omnigent.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    CODEX_NATIVE_TERMINAL_ROLE,
    OMNIGENT_REPL_TERMINAL_ROLE,
    QWEN_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.runner.slow_io import run_provider_cli, run_slow_io
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store import (
    AUTO_COMPACT_WINDOW_MAX,
    AUTO_COMPACT_WINDOW_MIN,
    AUTO_COMPACT_WINDOW_REQUEST_KEY,
)
from omnigent.terminals.control_bridge import bridge_tmux_control_to_websocket
from omnigent.terminals.shell_inspection import (
    TERMINAL_SHELL_NOT_FOUND,
    ShellInspection,
    ShellInspector,
)
from omnigent.terminals.ws_common import WS_CLOSE_TERMINAL_NOT_FOUND
from omnigent.util.fresh_call_coalescer import FreshCallCoalescer
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.entities.environment_filesystem import FilesystemEntry
    from omnigent.runner.environment_filesystem import CallerProcessFilesystem
    from omnigent.runtime.filesystem_registry import FilesystemRegistry

_logger = logging.getLogger("omnigent.runner.app")


def _requested_auto_compact_disabled(body: Mapping[str, Any]) -> bool:
    """Whether the server sent an explicit null window, meaning Factory's window is off."""
    return (
        AUTO_COMPACT_WINDOW_REQUEST_KEY in body and body[AUTO_COMPACT_WINDOW_REQUEST_KEY] is None
    )


def _requested_auto_compact_window(body: Mapping[str, Any]) -> int | None:
    """The window the server sent with a terminal ensure, or ``None`` when absent or invalid."""
    raw = body.get(AUTO_COMPACT_WINDOW_REQUEST_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    if not AUTO_COMPACT_WINDOW_MIN <= raw <= AUTO_COMPACT_WINDOW_MAX:
        return None
    return raw


def _download_byte_range(header: str, size: int) -> tuple[int, int] | None:
    """Resolve one byte range; ignore malformed and multipart ranges."""
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", header.strip(), re.IGNORECASE)
    if match is None or not any(match.groups()):
        return None
    first, last = match.groups()
    try:
        start = int(first) if first else 0
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if first:
        if last and end < start:
            return None
    else:
        start, end = max(0, size - end), size - 1
    if start >= size or start > end:
        raise RangeNotSatisfiable(size)
    return start, min(end + 1, size)


class _EnsureCommentRelayStartedFn(Protocol):
    async def __call__(
        self,
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
        memory_suppressed: bool | None = None,
    ) -> None: ...


@dataclasses.dataclass(frozen=True)
class ResourceRoutes:
    """Resource-route helpers the rest of the runner app calls directly."""

    ensure_native_terminal_for_turn: Callable[[str, str | None], Coroutine[Any, Any, None]]
    require_os_env: Callable[[str], Coroutine[Any, Any, AgentSpec | None]]
    resolve_conversation_id: Callable[[str], Coroutine[Any, Any, str | None]]


def _server_tracking_fields(body: Mapping[str, Any]) -> dict[str, Any]:
    """Read the server's vouching for a POST body's PR (see ``pr_resource.server_tracking``)."""
    return {
        "server_tracked": body.get("server_tracked"),
        "default_pr_url": body.get("default_pr_url"),
    }


# Leading characters checked for a NUL when classifying a diff baseline, like git's
# own binary heuristic and the Files panel's read.
_DIFF_BINARY_SNIFF_CHARS = 8192


def _text_diff_unavailable(text: str, max_bytes: int) -> str | None:
    """Why a diff side has no text diff to show, or ``None`` when it has one.

    :param text: One side's content, e.g. a baseline read from ``git show``.
    :param max_bytes: Size in UTF-8 bytes above which the side is too large to
        diff, e.g. the read route's 10 MiB cap.
    :returns: ``"binary"`` when the leading characters hold a NUL,
        ``"too_large"`` when the text encodes to more than ``max_bytes``, else
        ``None``.
    """
    if "\x00" in text[:_DIFF_BINARY_SNIFF_CHARS]:
        return "binary"
    # A character is at least one UTF-8 byte, so more than max_bytes characters
    # is too large without encoding; at most max_bytes // 4 characters always fit
    # (at most four bytes each). Only the middle range needs the byte count.
    if len(text) > max_bytes or (
        len(text) > max_bytes // 4 and len(text.encode("utf-8")) > max_bytes
    ):
        return "too_large"
    return None


def _invalid_write_body(message: str) -> JSONResponse:
    """Refuse a file write whose body isn't a JSON object.

    :param message: The reason, worded as the server words it.
    :returns: A 400 the server passes through to its caller.
    """
    return JSONResponse(
        status_code=400, content={"error": {"code": "invalid_input", "message": message}}
    )


class _GitHubReadBudget:
    """Serve each GitHub resource request under the server's ``github_read_budget`` and
    ``github_etag_reads`` stamps.

    Pure ASGI, so the stamp's context reaches the route and the worker thread it runs ``gh`` on.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or "/resources/github" not in scope.get("path", ""):
            await self.app(scope, receive, send)
            return
        from omnigent.runner import github_etag_reads, pr_resource

        query = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin-1"))
        stamp = query.get("github_read_budget", [None])[-1]
        etag_reads = query.get("github_etag_reads", [None])[-1]
        # Anything but a read may change a pull request in ways no ETag probe sees.
        writes = scope.get("method", "GET") not in ("GET", "HEAD")
        with (
            pr_resource.github_read_budget_scope(stamp, etag_reads),
            github_etag_reads.forgetting_after() if writes else nullcontext(),
        ):
            await self.app(scope, receive, send)


def register_resource_routes(
    app: FastAPI,
    *,
    _antigravity_terminal_ensure_locks: dict[str, asyncio.Lock],
    _claude_terminal_ensure_locks: dict[str, asyncio.Lock],
    _codex_terminal_ensure_locks: dict[str, asyncio.Lock],
    _cursor_terminal_ensure_locks: dict[str, asyncio.Lock],
    _devin_terminal_ensure_locks: dict[str, asyncio.Lock],
    _discard_comment_relay: Callable[[str, ClaudeNativeToolRelay], None],
    _ensure_comment_relay_started: _EnsureCommentRelayStartedFn,
    _ensure_session_registered: Callable[[str], Coroutine[Any, Any, None]],
    _goose_terminal_ensure_locks: dict[str, asyncio.Lock],
    _hermes_terminal_ensure_locks: dict[str, asyncio.Lock],
    _kimi_terminal_ensure_locks: dict[str, asyncio.Lock],
    _kiro_terminal_ensure_locks: dict[str, asyncio.Lock],
    _native_pane_names: Callable[[str], set[str]],
    _opencode_terminal_ensure_locks: dict[str, asyncio.Lock],
    _pi_terminal_ensure_locks: dict[str, asyncio.Lock],
    _publish_event: Callable[[str, Mapping[str, object]], None],
    _qwen_terminal_ensure_locks: dict[str, asyncio.Lock],
    _rebind_claude_bridge: Callable[[str, str], Coroutine[Any, Any, None]],
    _record_session_claude_launch_config: Callable[[str, ClaudeNativeUcodeConfig | None], None],
    _repl_terminal_ensure_locks: dict[str, asyncio.Lock],
    _repop_pending_cost_popup_on_attach: Callable[[str, str, str], Coroutine[Any, Any, None]],
    _resolve_session_agent_spec: Callable[[str], Coroutine[Any, Any, AgentSpec | None]],
    _resolve_session_agent_spec_or_none: Callable[[str], Coroutine[Any, Any, AgentSpec | None]],
    _resolve_session_claude_launch_config: Callable[
        [str], Coroutine[Any, Any, ClaudeNativeUcodeConfig | None]
    ],
    _resolve_session_fs_registry: Callable[[str], Coroutine[Any, Any, FilesystemRegistry | None]],
    _resolve_session_spec_entry: Callable[[str], Coroutine[Any, Any, _SpecEntry | None]],
    _resp_to_conv: dict[str, str],
    _search_registry_for_root: Callable[[Path], FilesystemRegistry],
    _session_comment_relays: dict[str, _CommentRelayBinding],
    auth_token_factory: Callable[[], str | None] | None,
    filesystem_registry: FilesystemRegistry | None,
    resource_registry: SessionResourceRegistry,
    server_client: httpx.AsyncClient,
    terminal_registry: TerminalRegistry | None,
) -> ResourceRoutes:
    """Register the ``/v1/sessions/{id}/resources/...`` routes on *app*.

    The keyword arguments are the runner app's shared session state and helpers.
    """
    from omnigent.runtime.filesystem_registry import detect_git_root

    app.add_middleware(_GitHubReadBudget)

    async def _resolve_conversation_id(response_id: str) -> str | None:
        return _resp_to_conv.get(response_id)

    @app.get("/v1/sessions/{session_id}/resources")
    async def list_session_resources(
        session_id: str,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        type: str | None = Query(default=None),
    ) -> JSONResponse:
        from omnigent.entities.pagination import paginate_in_memory

        spec = await _resolve_session_agent_spec(session_id)
        full = resource_registry.list_resources(
            session_id,
            resource_type=cast(_ResourceType | None, type),
            agent_spec=spec,
        )
        page = paginate_in_memory(
            full.data,
            id_fn=lambda r: r.id,
            limit=limit,
            after=after,
            before=before,
            order=order,
        )
        data = [session_resource_view_to_dict(r) for r in page.data]
        return JSONResponse(
            status_code=200,
            content={
                "object": "list",
                "data": data,
                "first_id": page.first_id,
                "last_id": page.last_id,
                "has_more": page.has_more,
            },
        )

    def _build_typed_list_response(
        session_id: str,
        resource_type: _ResourceType,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
    ) -> JSONResponse:
        from omnigent.entities.pagination import paginate_in_memory

        filtered = resource_registry.list_resources(
            session_id,
            resource_type=resource_type,
        )
        page = paginate_in_memory(
            filtered.data,
            id_fn=lambda r: r.id,
            limit=limit,
            after=after,
            before=before,
            order=order,
        )
        data = [session_resource_view_to_dict(r) for r in page.data]
        return JSONResponse(
            status_code=200,
            content={
                "object": "list",
                "data": data,
                "first_id": page.first_id,
                "last_id": page.last_id,
                "has_more": page.has_more,
            },
        )

    @app.get("/v1/sessions/{session_id}/resources/environments")
    async def list_session_environments(
        session_id: str,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
    ) -> JSONResponse:
        return _build_typed_list_response(
            session_id,
            "environment",
            limit=limit,
            after=after,
            before=before,
            order=order,
        )

    def _environment_reach(root: str, agent_spec: AgentSpec | None) -> dict[str, object]:
        """Describe what the default environment's file browsing can reach.

        ``unconfined`` reports that no OS-level sandbox is applied, so the
        environment's shell already reads anything the runner can and a
        browser may range beyond the listed roots. ``roots`` always names
        the grants the environment's own file tools reach, workspace first,
        so a caller can anchor on the workspace and label the rest.

        :param root: Resolved absolute environment root.
        :param agent_spec: Agent spec for the session, if any.
        :returns: JSON-ready ``{"unconfined": bool, "roots": [...]}``.
        """
        from omnigent.inner.sandbox import (
            ReachableRoot,
            is_unconfined,
            reach_payload,
            reachable_roots,
            resolve_sandbox,
        )

        root_path = Path(root)
        spec_os_env = getattr(agent_spec, "os_env", None) if agent_spec is not None else None
        if spec_os_env is None:
            # No spec to resolve (dev/standalone): report the root alone
            # rather than guessing a wider reach.
            return reach_payload(
                [ReachableRoot(path=root_path, access="write", origin="cwd", kind="tree")],
                unconfined=False,
            )
        policy = resolve_sandbox(spec_os_env, root_path)
        return reach_payload(reachable_roots(root_path, policy), unconfined=is_unconfined(policy))

    @app.get("/v1/sessions/{session_id}/resources/environments/{environment_id}")
    async def get_session_environment(
        session_id: str,
        environment_id: str,
    ) -> JSONResponse:
        agent_spec = await _resolve_session_agent_spec(session_id)
        resource = resource_registry.get_resource(
            session_id,
            environment_id,
        )
        if resource is None or resource.type != "environment":
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": f"Environment {environment_id!r} not found",
                    }
                },
            )
        content = session_resource_view_to_dict(resource)
        if environment_id == DEFAULT_ENVIRONMENT_ID:
            root = resource_registry.compute_default_env_root(session_id, agent_spec)
            if root is not None:
                raw_metadata = content.get("metadata")
                metadata: dict[str, object] = (
                    dict(cast(Mapping[str, object], raw_metadata))
                    if isinstance(raw_metadata, Mapping)
                    else {}
                )
                metadata["root"] = root
                home = os.path.expanduser("~")
                if os.path.isabs(home):
                    metadata["home"] = home
                metadata["reachable"] = _environment_reach(root, agent_spec)
                content = {**content, "metadata": metadata}
        return JSONResponse(
            status_code=200,
            content=content,
        )

    @app.get("/v1/sessions/{session_id}/resources/terminals")
    async def list_session_terminals(
        session_id: str,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
    ) -> JSONResponse:
        return _build_typed_list_response(
            session_id,
            "terminal",
            limit=limit,
            after=after,
            before=before,
            order=order,
        )

    @app.post("/v1/sessions/{session_id}/resources/terminals")
    async def create_session_terminal(
        session_id: str,
        request: Request,
    ) -> JSONResponse:
        body = await request.json()
        terminal_name = body.get("terminal")
        session_key = body.get("session_key")
        if not terminal_name or not session_key:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": ("'terminal' and 'session_key' are required"),
                    }
                },
            )

        _ensure_agent = native_coding_agent_for_terminal_name(terminal_name)
        if (
            body.get("ensure_native_terminal")
            and _ensure_agent is not None
            and session_key == "main"
            # antigravity's ensure arm declined to auto-create when the request
            # carried a spec (the CLI-wrapper launch path owns that case).
            and not (terminal_name == "antigravity" and body.get("spec"))
        ):
            # Each native harness contributes only the ensure hooks that differ
            # from the uniform base; a single _ensure_native_terminal call runs
            # them. pi/opencode/cursor/kimi/devin/goose/hermes/kiro/qwen/claude
            # resolve an agent spec via build_context (its os_env carries the
            # terminal sandbox); codex/antigravity add an ownership check (and
            # codex a one-shot policy-notice response wrap).
            _ensure_locks = _require_full_native_lock_coverage(
                {
                    "claude": _claude_terminal_ensure_locks,
                    "codex": _codex_terminal_ensure_locks,
                    "pi": _pi_terminal_ensure_locks,
                    "cursor": _cursor_terminal_ensure_locks,
                    "kiro": _kiro_terminal_ensure_locks,
                    "antigravity": _antigravity_terminal_ensure_locks,
                    "opencode": _opencode_terminal_ensure_locks,
                    "goose": _goose_terminal_ensure_locks,
                    "hermes": _hermes_terminal_ensure_locks,
                    "qwen": _qwen_terminal_ensure_locks,
                    "kimi": _kimi_terminal_ensure_locks,
                    "devin": _devin_terminal_ensure_locks,
                }
            )[_ensure_agent.key]
            persist_resource_event = body.get("persist_resource_event") is not False

            def _publish_ensure_event(event_session_id: str, event: _JsonObject) -> None:
                """Publish terminal readiness, optionally without durable history."""
                event_type = event.get("type")
                if not persist_resource_event and event_type in (
                    "session.resource.created",
                    "session.resource.deleted",
                ):
                    event = {**event, "persist_resource_event": False}
                _publish_event(event_session_id, event)

            _ensure_ctx = NativeLaunchContext(
                session_id=session_id,
                resource_registry=resource_registry,
                publish_event=_publish_ensure_event,
                server_client=server_client,
                event_dispatcher=getattr(app.state, "runner_event_dispatcher", None),
                ensure_comment_relay=_ensure_comment_relay_started,
                rebind_bridge=_rebind_claude_bridge,
                auto_compact_window=_requested_auto_compact_window(body),
                auto_compact_disabled=_requested_auto_compact_disabled(body),
            )
            _ensure_build: (
                Callable[[NativeLaunchContext], Awaitable[NativeLaunchContext]] | None
            ) = None
            _ensure_is_owned: (
                Callable[[SessionResourceRegistry, SessionResourceView], bool] | None
            ) = None
            _ensure_finalize: Callable[[SessionResourceView], JSONResponse] | None = None
            _ensure_conflict: str | None = None

            if terminal_name == "claude":

                async def _claude_ensure_build(
                    ctx: NativeLaunchContext,
                ) -> NativeLaunchContext:
                    # Resolve the entry, not just the spec: a sub-agent session
                    # must launch against its own bundle dir so --plugin-dir
                    # carries its skills rather than the parent's.
                    claude_entry = await _resolve_session_spec_entry(session_id)
                    claude_agent_spec = _unwrap_resolved_spec(claude_entry)
                    return dataclasses.replace(
                        ctx,
                        agent_spec=claude_entry,
                        bundle_dir=_resolved_spec_workdir(claude_entry),
                        agent_name=getattr(claude_agent_spec, "name", None),
                        skills_filter=getattr(claude_agent_spec, "skills_filter", "all"),
                        auth_token_factory=auth_token_factory,
                        resolve_launch_config=lambda: _resolve_session_claude_launch_config(
                            session_id
                        ),
                        record_launch_config=_record_session_claude_launch_config,
                    )

                _ensure_build = _claude_ensure_build

            elif terminal_name == "codex":

                async def _codex_ensure_build(
                    ctx: NativeLaunchContext,
                ) -> NativeLaunchContext:
                    # Entry, not bare spec: a sub-agent session's CODEX_HOME
                    # skills must come from its own bundle dir.
                    codex_entry = await _resolve_session_spec_entry(session_id)
                    codex_agent_spec = _unwrap_resolved_spec(codex_entry)
                    return dataclasses.replace(
                        ctx,
                        agent_spec=codex_entry,
                        bundle_dir=_resolved_spec_workdir(codex_entry),
                        skills_filter=getattr(codex_agent_spec, "skills_filter", "all"),
                    )

                _ensure_build = _codex_ensure_build
                _ensure_is_owned = _is_runner_owned_codex_terminal
                _ensure_finalize = lambda view: _codex_ensure_response_with_policy_notice(  # noqa: E731
                    session_id, view
                )
                _ensure_conflict = (
                    "Existing codex terminal is not a runner-owned Codex TUI "
                    "and could not be closed."
                )

            elif terminal_name in ("pi", "opencode"):
                # pi/opencode resolve the spec unwrapped — a resolution error
                # surfaces as a terminal-start error (the resolver does not
                # swallow it).
                async def _spec_ensure_build(
                    ctx: NativeLaunchContext,
                ) -> NativeLaunchContext:
                    return dataclasses.replace(
                        ctx, agent_spec=await _resolve_session_agent_spec(session_id)
                    )

                _ensure_build = _spec_ensure_build

            elif terminal_name in (
                "antigravity",
                "cursor",
                "kimi",
                "devin",
                "goose",
                "hermes",
                "kiro",
                "qwen",
            ):

                async def _spec_or_none_ensure_build(
                    ctx: NativeLaunchContext,
                ) -> NativeLaunchContext:
                    spec = (
                        await _antigravity_startup_agent_spec(
                            session_id, _resolve_session_agent_spec_or_none
                        )
                        if terminal_name == "antigravity"
                        else await _resolve_session_agent_spec_or_none(session_id)
                    )
                    return dataclasses.replace(ctx, agent_spec=spec)

                _ensure_build = _spec_or_none_ensure_build
                if terminal_name == "antigravity":
                    _ensure_is_owned = _is_runner_owned_antigravity_terminal
                    _ensure_conflict = (
                        "Existing antigravity terminal is not a runner-owned agy TUI "
                        "and could not be closed."
                    )

            _ensure_result = await _ensure_native_terminal(
                terminal_name,
                _ensure_ctx,
                ensure_locks=_ensure_locks,
                build_context=_ensure_build,
                is_owned=_ensure_is_owned,
                conflict_message=_ensure_conflict,
                finalize=_ensure_finalize,
            )
            if _ensure_result is not None:
                return _ensure_result

        from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

        cwd_override = body.get("cwd")
        sandbox_override = body.get("sandbox")
        spec = body.get("spec") or {}

        agent_spec = await _resolve_session_agent_spec(session_id)
        agent_os_env = getattr(agent_spec, "os_env", None) if agent_spec is not None else None

        declared_terminal = None
        terminals_map = {}
        if agent_spec is not None:
            terminals_map = getattr(agent_spec, "terminals", None) or {}
            declared_terminal = terminals_map.get(terminal_name)

        if (
            declared_terminal is None
            and native_coding_agent_for_agent_name(getattr(agent_spec, "name", None)) is not None
            and normalize_interactive_shells([terminal_name])
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": ErrorCode.INVALID_INPUT,
                        "message": (
                            f"Shell {terminal_name!r} is not available on this host. "
                            f"Available shells: {list(terminals_map) or 'none'}."
                        ),
                    }
                },
            )

        if declared_terminal is not None:
            from omnigent.tools.builtins.sys_terminal import (
                _materialize_terminal_spec_for_launch,
                _synthesize_parent_os_env,
            )

            default_root = resource_registry.compute_default_env_root(session_id, agent_spec)
            env_spec = _materialize_terminal_spec_for_launch(declared_terminal, default_root)
            agent_os_env = _synthesize_parent_os_env(agent_os_env, default_root)
            cwd_override = cwd_override or spec.get("cwd")
        else:
            spec_cwd = spec.get("cwd")
            if spec_cwd is None or spec_cwd in (".", "./"):
                spec_cwd = resource_registry.compute_default_env_root(session_id, agent_spec)
            env_spec = TerminalEnvSpec(
                os_env=OSEnvSpec(
                    type=spec.get("os_env_type", "caller_process"),
                    cwd=spec_cwd,
                    sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
                ),
                command=spec.get("command", "bash"),
                args=spec.get("args", []),
                env=spec.get("env", {}),
                scrollback=spec.get("scrollback", 10000),
                tmux_allow_passthrough=bool(spec.get("tmux_allow_passthrough", False)),
                tmux_start_on_attach=bool(spec.get("tmux_start_on_attach", False)),
            )
        prepare_settings = None
        settings_start = body.get("claude_settings_args_start")
        settings_command = body.get("claude_settings_command")
        if body.get("bridge_inject_dir") and settings_start is not None:
            if (
                type(settings_start) is not int
                or not 0 <= settings_start <= len(env_spec.args)
                or list(env_spec.args) != spec.get("args", [])
                or env_spec.command != spec.get("command", "bash")
                or (
                    settings_command is not None
                    and (not isinstance(settings_command, str) or not settings_command)
                )
            ):
                raise OmnigentError(
                    "Invalid Claude settings argument boundary", code=ErrorCode.INVALID_INPUT
                )

            async def prepare_settings(instance: TerminalInstance) -> None:
                from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id
                from omnigent.harnesses.claude_native.caller_settings import (
                    prepare_claude_caller_settings,
                )
                from omnigent.runner.identity import (
                    runner_mcp_disabled_servers_active_harnesses,
                )

                await prepare_claude_caller_settings(
                    instance,
                    bridge_dir=bridge_dir_for_bridge_id(bridge_id),
                    args_start=settings_start,
                    active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
                    selected_command=settings_command,
                )

        bridge_inject = bool(body.get("bridge_inject_dir"))
        bridge_id = session_id
        # Set only when this launch installed the relay, so a failure rolls
        # back what it started and leaves a relay that was already serving
        # the session (or that another path installed meanwhile) alone.
        launched_relay: ClaudeNativeToolRelay | None = None
        if bridge_inject:
            bridge_id = await _claude_native_bridge_id_for_session(
                server_client=server_client,
                session_id=session_id,
            )
            relay_before = _session_comment_relays.get(session_id)
            await _ensure_comment_relay_started(session_id, bridge_id=bridge_id)
            relay_after = _session_comment_relays.get(session_id)
            if relay_after is not None and (
                relay_before is None or relay_before.relay is not relay_after.relay
            ):
                launched_relay = relay_after.relay

        # A spec-declared terminal is one the agent's sys_terminal tools may reach;
        # body-synthesized and bridge panes stay runner-owned. The flag applies only
        # to an instance this launch creates, so a declared name that collides with a
        # live runner pane leaves that pane runner-owned.
        launch_options: dict[str, Any] = {}
        if declared_terminal is not None and not bridge_inject:
            launch_options["agent_accessible"] = True
        if prepare_settings is not None:
            launch_options["prepare_terminal"] = prepare_settings
        try:
            launch_method = (
                resource_registry.launch_required_terminal
                if bridge_inject
                else resource_registry.launch_auxiliary_terminal
            )
            resource_view = await launch_method(
                session_id=session_id,
                terminal_name=terminal_name,
                session_key=session_key,
                spec=env_spec,
                cwd_override=cwd_override,
                sandbox_override=sandbox_override,
                parent_os_env=agent_os_env,
                resource_role=(CLAUDE_NATIVE_TERMINAL_ROLE if bridge_inject else None),
                **launch_options,
            )
        except CwdOverrideRefused as exc:
            if launched_relay is not None:
                _discard_comment_relay(session_id, launched_relay)
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": ErrorCode.INVALID_INPUT,
                        "message": str(exc),
                    }
                },
            )
        except RuntimeError as exc:
            if launched_relay is not None:
                _discard_comment_relay(session_id, launched_relay)
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "code": "terminal_launch_failed",
                        "message": _client_safe_error_detail(exc, context="terminal launch"),
                    }
                },
            )

        except (Exception, asyncio.CancelledError):
            if launched_relay is not None:
                _discard_comment_relay(session_id, launched_relay)
            raise

        if bridge_inject:
            _publish_tmux_target_for_bridge(
                resource_registry=resource_registry,
                session_id=session_id,
                bridge_id=bridge_id,
                terminal_name=terminal_name,
                session_key=session_key,
            )

        return JSONResponse(
            status_code=200,
            content=session_resource_view_to_dict(resource_view),
        )

    async def _readvertise_live_claude_pane(
        conv_id: str, instance: TerminalInstance, terminal_registry: TerminalRegistry
    ) -> None:
        """Restore a live Claude pane's missing or stale ``tmux.json`` before a turn.

        The relay binding already knows the bridge dir; the session labels
        (a server round trip) are the fallback. Best-effort.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            warn_if_connection_files_missing,
        )

        binding = _session_comment_relays.get(conv_id)
        if binding is not None:
            bridge_dir = binding.bridge_dir
        else:
            try:
                bridge_id = await _claude_native_bridge_id_for_session(
                    server_client=server_client,
                    session_id=conv_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.warning(
                    "could not resolve the claude bridge dir for conv=%s; skipping re-advertise",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
                return
            bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await asyncio.to_thread(warn_if_connection_files_missing, bridge_dir, conv_id)
        await asyncio.to_thread(
            _readvertise_live_claude_tmux_target,
            bridge_dir,
            instance,
            terminal_registry=terminal_registry,
            session_id=conv_id,
        )

    async def _ensure_native_terminal_for_turn(conv_id: str, harness_name: str | None) -> None:
        """Re-create a reaped native pane before forwarding a turn (self-heal).

        The native-pane idle reaper may reclaim an idle pane while a session sits
        between turns. ``NativeServerHarness.run_turn`` forwards into the live
        pane and assumes it exists, so a turn arriving WITHOUT a client handshake
        (a sub-agent or API forward to a long-idle session) would otherwise inject
        into a dead tmux target and lose the message. This re-ensures the pane
        first. Idempotent: a no-op when the harness is not a native CLI harness or
        the pane is already live. Reuses ``create_session_terminal``'s
        ``ensure_native_terminal`` path. Healing restores a live pane, not the
        CLI's in-context history: a harness that records a resumable chat id may
        relaunch with its own ``--resume``, but continuity is best-effort, and a
        harness without one (kimi — exempt from the reaper, so this only fires
        for a crashed pane) always restarts a fresh TUI. Either way the prior
        turns are guaranteed only in the server transcript.

        Detect missing or dead panes and owned Codex panes whose app-server
        stopped. Probe only when a turn arrives, not on a poll. Every native
        short-name this can target has a matching
        ``ensure_native_terminal`` branch in ``create_session_terminal``
        (kept in lockstep with ``harness_aliases.NATIVE_HARNESSES``).
        """
        terminal_name = native_terminal_name(harness_name)
        if terminal_name is None:
            return
        terminal_registry = resource_registry.terminal_registry if resource_registry else None
        if terminal_registry is None:
            return
        instance = terminal_registry.get(conv_id, terminal_name, "main")
        if instance is not None and await instance.is_alive():
            if terminal_name == "claude":
                # A live pane still needs its advertisement for message delivery.
                await _readvertise_live_claude_pane(conv_id, instance, terminal_registry)
            if terminal_name != "codex":
                return
            terminal_id = terminal_resource_id("codex", "main")
            if (
                resource_registry.terminal_resource_role(conv_id, terminal_id)
                != CODEX_NATIVE_TERMINAL_ROLE
            ):
                return
            resource = await resource_registry.get_terminal_resource(conv_id, terminal_id)
            if resource is None or _is_runner_owned_codex_terminal(resource_registry, resource):
                return
            # The terminal ensure rechecks ownership under its launch lock.
        elif instance is not None:
            _logger.info(
                "native pane registered but dead for conv=%s harness=%s; closing stale entry",
                conv_id,
                harness_name,
                extra={"session_id": conv_id},
            )
            # Re-check the registry before closing: a concurrent ensure/recreate
            # path may have already replaced this entry with a live pane between
            # our get() and now.  Only close if the registry still points at the
            # same dead instance we just probed.
            current = terminal_registry.get(conv_id, terminal_name, "main")
            if current is instance:
                try:
                    await terminal_registry.close(conv_id, terminal_name, "main")
                except asyncio.CancelledError:
                    raise
                except Exception:  # cleanup is best-effort
                    _logger.warning(
                        "failed to close stale native pane for conv=%s; proceeding to re-create",
                        conv_id,
                        exc_info=True,
                        extra={"session_id": conv_id},
                    )
            else:
                _logger.info(
                    "stale entry already replaced for conv=%s; skipping close",
                    conv_id,
                    extra={"session_id": conv_id},
                )
        _logger.info(
            "native pane missing for conv=%s harness=%s; re-ensuring before turn (#1349)",
            conv_id,
            harness_name,
            extra={"session_id": conv_id},
        )
        try:
            resp = await create_session_terminal(
                conv_id,
                cast(
                    Request,
                    _BodyRequest(
                        {
                            "terminal": terminal_name,
                            "session_key": "main",
                            "ensure_native_terminal": True,
                        }
                    ),
                ),
            )
        except Exception:
            _logger.exception(
                "native pane self-heal failed for conv=%s",
                conv_id,
                extra={"session_id": conv_id},
            )
            return
        status = getattr(resp, "status_code", 200)
        if status >= 400:
            _logger.warning(
                "native pane self-heal returned status %s for conv=%s (%s)",
                status,
                conv_id,
                terminal_name,
                extra={"session_id": conv_id},
            )

    @app.get("/v1/sessions/{session_id}/resources/terminals/{terminal_id}")
    async def get_session_terminal(
        session_id: str,
        terminal_id: str,
    ) -> JSONResponse:
        resource = await resource_registry.get_terminal_resource(
            session_id,
            terminal_id,
        )
        if resource is None:
            _log_terminal_lookup_miss(resource_registry, session_id, terminal_id)
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": (f"Terminal {terminal_id!r} not found"),
                    }
                },
            )
        return JSONResponse(
            status_code=200,
            content=session_resource_view_to_dict(resource),
        )

    shell_inspector = ShellInspector()

    @app.get("/v1/sessions/{session_id}/resources/terminals/{terminal_id}/shell")
    async def get_session_terminal_shell(session_id: str, terminal_id: str) -> JSONResponse:
        """Whether one of this session's terminals runs anything besides its login shell.

        Looked up under this session only. A missing terminal, another session's and a stopped
        one all answer the same 404, so none can be told apart from the others.

        :param session_id: Owning session id.
        :param terminal_id: Terminal resource id, e.g. ``"terminal_bash_s1"``.
        :returns: ``{"state", "foreground", "background_jobs"}``; see :class:`ShellInspection`.
        """
        entry = resolve_terminal_entry_by_resource_id(session_id, terminal_id, terminal_registry)
        if entry is None or not entry.instance.running:
            return JSONResponse(status_code=404, content=TERMINAL_SHELL_NOT_FOUND)
        instance = entry.instance

        async def read_live_shell() -> ShellInspection | None:
            # Live tmux state, not the optimistic flag: a stopped terminal is a miss too.
            if not await instance.is_alive():
                return None
            return await instance.inspect_shell()

        # Concurrent requests share one liveness check and one read, both inside the budget.
        inspection = await shell_inspector.inspect(str(instance.socket_path), read_live_shell)
        if inspection is None:
            return JSONResponse(status_code=404, content=TERMINAL_SHELL_NOT_FOUND)
        return JSONResponse(status_code=200, content=inspection.to_dict())

    def _terminal_files_refused(status_code: int, code: str) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"error": {"code": code, "message": "The file wasn't added to the terminal"}},
        )

    def _terminal_for_files(session_id: str, terminal_id: str) -> TerminalInstance | None:
        # Looked up under this session only: another session's terminal is the same 404.
        entry = resolve_terminal_entry_by_resource_id(session_id, terminal_id, terminal_registry)
        return entry.instance if entry is not None and entry.instance.running else None

    @app.get("/v1/sessions/{session_id}/resources/terminals/{terminal_id}/files")
    async def get_session_terminal_files(session_id: str, terminal_id: str) -> JSONResponse:
        """Whether this terminal takes staged files, asked before the server reads any body.

        :param session_id: Owning session id.
        :param terminal_id: Terminal resource id, e.g. ``"terminal_bash_s1"``.
        :returns: ``{"max_bytes"}``, or a refusal code such as ``sandbox_unsupported``.
        """
        from omnigent.terminals.file_names import TERMINAL_FILE_MAX_BYTES
        from omnigent.terminals.file_staging import StagingRefused, check_staging_anchor

        instance = _terminal_for_files(session_id, terminal_id)
        if instance is None:
            return _terminal_files_refused(404, "not_found")
        try:
            # The anchor too, so an unusable one is refused before the file is sent.
            check_staging_anchor(instance.staging_area())
        except StagingRefused as refused:
            return _terminal_files_refused(409, refused.code)
        return JSONResponse(status_code=200, content={"max_bytes": TERMINAL_FILE_MAX_BYTES})

    @app.post("/v1/sessions/{session_id}/resources/terminals/{terminal_id}/files")
    async def stage_session_terminal_file(
        session_id: str, terminal_id: str, request: Request
    ) -> JSONResponse:
        """Stage one file for this terminal on this host and answer its path; nothing is typed.

        :param session_id: Owning session id.
        :param terminal_id: Terminal resource id.
        :param request: The file's bytes, its name percent-encoded in ``X-Omnigent-Filename``.
        :returns: ``{"path"}``, or a refusal code; names and bytes are never logged.
        """
        from omnigent.terminals.file_names import TERMINAL_FILE_MAX_BYTES
        from omnigent.terminals.file_staging import StagingRefused, terminal_file_staging

        instance = _terminal_for_files(session_id, terminal_id)
        if instance is None:
            return _terminal_files_refused(404, "not_found")
        try:
            name = urllib.parse.unquote_to_bytes(
                request.headers.get("x-omnigent-filename", "")
            ).decode("utf-8")
        except UnicodeDecodeError:
            return _terminal_files_refused(400, "invalid_name")
        declared = request.headers.get("content-length")
        if declared is None:
            return _terminal_files_refused(411, "length_required")
        if not declared.isdigit() or int(declared) > TERMINAL_FILE_MAX_BYTES:
            return _terminal_files_refused(413, "too_large")
        length = int(declared)
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > length:
                return _terminal_files_refused(413, "too_large")
            chunks.append(chunk)
        if received != length:
            return _terminal_files_refused(400, "incomplete")
        content = b"".join(chunks)
        del chunks
        # The body can take minutes: the terminal may have closed or moved meanwhile.
        if _terminal_for_files(session_id, terminal_id) is not instance:
            return _terminal_files_refused(404, "not_found")
        staging = terminal_file_staging()
        try:
            area = instance.staging_area()
            path = await asyncio.to_thread(staging.stage, area, name, content)
        except StagingRefused as refused:
            _logger.info("terminal file staging refused: %s", refused.code)
            status_code = {"too_large": 413, "invalid_name": 400}.get(refused.code, 409)
            return _terminal_files_refused(status_code, refused.code)
        # Closed or moved during the write: this file goes, the terminal's earlier ones stay.
        if _terminal_for_files(session_id, terminal_id) is not instance:
            await asyncio.to_thread(staging.discard, area, path)
            return _terminal_files_refused(404, "not_found")
        _logger.info("terminal file staged (%d bytes)", len(content))
        return JSONResponse(status_code=200, content={"path": str(path)})

    @app.get("/v1/sessions/{session_id}/sign-in-link")
    async def get_session_sign_in_link(session_id: str) -> JSONResponse:
        """
        Return the sign-in prompt a session's terminal is showing right now, if any.

        A launcher wrapper can park a native pane on a device-style sign-in
        (an address to open, often with a code) before the agent runs. The
        address is bound to that launcher process, so a link saved in an
        earlier error card goes stale once the process moves on. The web asks
        here at click time and opens whatever the pane shows now.

        :param session_id: Session/conversation id.
        Only the native agent's own pane is read (see ``_native_pane_names``):
        another terminal in the session must not supply the address.

        :returns: ``{"pending": true, "url", "code", "terminal_id"}`` when the
            running agent pane shows a prompt; ``{"pending": false}`` otherwise.
        """
        from omnigent.harnesses.diagnostics import detect_sign_in_prompt

        registry = resource_registry.terminal_registry
        entries = registry.list_for_conversation(session_id) if registry is not None else []
        pane_names = _native_pane_names(session_id)
        for entry in entries:
            if entry.terminal_name not in pane_names or not entry.instance.running:
                continue
            # Wrapped rows joined: the address is far wider than the pane.
            result = await entry.instance.read(join_wrapped=True)
            screen = result.get("screen") if isinstance(result, dict) else None
            prompt = detect_sign_in_prompt(screen if isinstance(screen, str) else None)
            if prompt is None:
                continue
            return JSONResponse(
                status_code=200,
                content={
                    "pending": True,
                    "url": prompt.url,
                    "code": prompt.code,
                    "terminal_id": terminal_resource_id(entry.terminal_name, entry.session_key),
                },
            )
        return JSONResponse(status_code=200, content={"pending": False, "url": None, "code": None})

    @app.post("/v1/sessions/{session_id}/resources/terminals/{terminal_id}/transfer")
    async def transfer_session_terminal(
        session_id: str,
        terminal_id: str,
        request: Request,
    ) -> JSONResponse:
        body = await request.json()
        target_session_id = body.get("target_session_id") if isinstance(body, dict) else None
        if not isinstance(target_session_id, str) or not target_session_id:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'target_session_id' is required",
                    }
                },
            )
        try:
            resource = await resource_registry.transfer_terminal(
                source_session_id=session_id,
                target_session_id=target_session_id,
                terminal_id=terminal_id,
            )
        except RuntimeError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "error": {
                        "code": "resource_conflict",
                        "message": _client_safe_error_detail(exc, context="terminal transfer"),
                    }
                },
            )
        if resource is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": f"Terminal {terminal_id!r} not found",
                    }
                },
            )
        return JSONResponse(
            status_code=200,
            content=session_resource_view_to_dict(resource),
        )

    @app.delete("/v1/sessions/{session_id}/resources/terminals/{terminal_id}")
    async def delete_session_terminal(
        session_id: str,
        terminal_id: str,
    ) -> JSONResponse:
        closed = await resource_registry.close_terminal(
            session_id,
            terminal_id,
        )
        if not closed:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": (f"Terminal {terminal_id!r} not found"),
                    }
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "id": terminal_id,
                "object": "session.resource.deleted",
                "deleted": True,
            },
        )

    async def _recreate_repl_terminal(
        session_id: str, terminal_id: str
    ) -> TerminalListEntry | None:
        if resource_registry is None or resource_registry.terminal_registry is None:
            return None
        registry = resource_registry.terminal_registry
        lock = _repl_terminal_ensure_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            existing = registry.get(session_id, _REPL_TERMINAL_NAME, _REPL_TERMINAL_SESSION_KEY)
            if existing is None or not existing.running or not await existing.is_alive():
                await registry.close(session_id, _REPL_TERMINAL_NAME, _REPL_TERMINAL_SESSION_KEY)
                try:
                    repl_agent_spec = await _resolve_session_agent_spec(session_id)
                except OmnigentError:
                    repl_agent_spec = None
                try:
                    await _auto_create_repl_terminal(
                        session_id,
                        resource_registry,
                        _publish_event,
                        server_client=server_client,
                        agent_spec=repl_agent_spec,
                    )
                except Exception:
                    _logger.exception(
                        "Failed to recreate omnigent REPL terminal for %s",
                        session_id,
                    )
                    return None
        return resolve_terminal_entry_by_resource_id(session_id, terminal_id, registry)

    async def _recreate_qwen_terminal(
        session_id: str, terminal_id: str
    ) -> TerminalListEntry | None:
        if resource_registry is None or resource_registry.terminal_registry is None:
            return None
        registry = resource_registry.terminal_registry
        lock = _qwen_terminal_ensure_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            existing = registry.get(session_id, "qwen", "main")
            if existing is None or not existing.running or not await existing.is_alive():
                await registry.close(session_id, "qwen", "main")
                try:
                    await _auto_create_qwen_terminal(
                        session_id,
                        resource_registry,
                        _publish_event,
                        server_client=server_client,
                        ensure_comment_relay=_ensure_comment_relay_started,
                        agent_spec=await _resolve_session_agent_spec_or_none(session_id),
                    )
                except Exception:
                    _logger.exception(
                        "Failed to recreate omnigent qwen terminal for %s",
                        session_id,
                    )
                    return None
        return resolve_terminal_entry_by_resource_id(session_id, terminal_id, registry)

    @app.websocket("/v1/sessions/{session_id}/resources/terminals/{terminal_id}/attach")
    async def terminal_resource_attach_ws(
        websocket: WebSocket,
        session_id: str,
        terminal_id: str,
        read_only: bool = Query(default=False),
        await_launch: bool = Query(default=False),
    ) -> None:
        await websocket.accept()
        entry = resolve_terminal_entry_by_resource_id(
            session_id,
            terminal_id,
            terminal_registry,
        )
        if entry is None and await_launch:
            entry = await wait_for_terminal_entry_by_resource_id(
                session_id,
                terminal_id,
                terminal_registry,
            )
        terminal_role = (
            resource_registry.terminal_resource_role(session_id, terminal_id)
            if resource_registry is not None
            else None
        )
        if entry is None or not entry.instance.running or not await entry.instance.is_alive():
            if terminal_role == OMNIGENT_REPL_TERMINAL_ROLE:
                entry = await _recreate_repl_terminal(session_id, terminal_id)
            elif terminal_role == QWEN_NATIVE_TERMINAL_ROLE:
                entry = await _recreate_qwen_terminal(session_id, terminal_id)
            else:
                entry = None
            if entry is None:
                await websocket.close(
                    code=WS_CLOSE_TERMINAL_NOT_FOUND,
                    reason="terminal resource not found or not running",
                )
                return
        _repop_task = asyncio.create_task(
            _repop_pending_cost_popup_on_attach(
                session_id,
                str(entry.instance.socket_path),
                entry.instance.tmux_target,
            )
        )
        _COST_POPUP_REPOP_TASKS.add(_repop_task)
        _repop_task.add_done_callback(_COST_POPUP_REPOP_TASKS.discard)
        await bridge_tmux_control_to_websocket(
            websocket,
            socket_path=str(entry.instance.socket_path),
            tmux_target=entry.instance.tmux_target,
            read_only=read_only,
            on_client_interaction=entry.instance.note_client_interaction,
        )

    # Reused by the loopback direct-attach listener (see
    # ``omnigent.runner.direct_attach``): same attach handler served on a
    # token-gated 127.0.0.1 port so a same-machine browser can skip the
    # server relay.
    app.state.terminal_attach_handler = terminal_resource_attach_ws

    async def _require_os_env(session_id: str) -> AgentSpec | None:
        spec = await _resolve_session_agent_spec(session_id)
        if spec is not None and getattr(spec, "os_env", None) is None:
            raise HTTPException(
                status_code=404,
                detail="Session agent has no os_env configured; filesystem API unavailable.",
            )
        return spec

    @app.get("/v1/sessions/{session_id}/resources/environments/{environment_id}/filesystem")
    async def list_environment_root(
        session_id: str,
        environment_id: str,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
    ) -> JSONResponse:
        await _require_os_env(session_id)
        return await _fs_list_or_read(
            session_id,
            environment_id,
            "",
            limit=limit,
            after=after,
            before=before,
            order=order,
        )

    @app.get("/v1/sessions/{session_id}/resources/environments/{environment_id}/content-search")
    async def search_environment_content(
        session_id: str,
        environment_id: str,
        q: str = Query(min_length=1, max_length=4096, pattern=r".*\S.*"),
        case_sensitive: bool = False,
        regex: bool = False,
        include: str = Query(default="", max_length=4096),
        exclude: str = Query(default="", max_length=4096),
        limit: int = Query(default=500, ge=1, le=500),
    ) -> JSONResponse:
        """Search live file contents inside the session's environment."""
        from omnigent.runner.content_search import search_content

        agent_spec = await _require_os_env(session_id)
        await _ensure_session_registered(session_id)
        env = resource_registry.resolve_environment(session_id, environment_id, agent_spec)
        result = await search_content(
            env,
            q,
            case_sensitive=case_sensitive,
            regex=regex,
            include=include,
            exclude=exclude,
            limit=limit,
        )
        return JSONResponse(result)

    @app.get("/v1/sessions/{session_id}/resources/environments/{environment_id}/search")
    async def search_environment_files(
        session_id: str,
        environment_id: str,
        q: str = Query(min_length=1, pattern=r".*\S.*"),
        include: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        limit: int = Query(default=500, ge=1, le=500),
    ) -> JSONResponse:
        return await _fs_search(
            session_id,
            environment_id,
            "",
            q=q,
            include=include,
            exclude=exclude,
            limit=limit,
        )

    @app.get(
        "/v1/sessions/{session_id}/resources/environments/{environment_id}/search/{path:path}"
    )
    async def search_environment_files_under(
        session_id: str,
        environment_id: str,
        path: str,
        q: str = Query(min_length=1, pattern=r".*\S.*"),
        include: str | None = Query(default=None),
        exclude: str | None = Query(default=None),
        limit: int = Query(default=500, ge=1, le=500),
    ) -> JSONResponse:
        """Search under a directory, so results match what the tree shows."""
        return await _fs_search(
            session_id,
            environment_id,
            path,
            q=q,
            include=include,
            exclude=exclude,
            limit=limit,
        )

    async def _fs_search(
        session_id: str,
        environment_id: str,
        path: str,
        *,
        q: str,
        include: str | None,
        exclude: str | None,
        limit: int,
    ) -> JSONResponse:
        import asyncio as _asyncio

        from omnigent.runner.environment_filesystem import (
            CallerProcessFilesystem,
            _validate_path,
            index_search,
            merge_entries,
            split_glob_list,
        )

        include_patterns = split_glob_list(include)
        exclude_patterns = split_glob_list(exclude)

        agent_spec = await _require_os_env(session_id)  # also resolves spec
        await _ensure_session_registered(session_id)
        env = resource_registry.resolve_environment(session_id, environment_id, agent_spec)
        fs = CallerProcessFilesystem(env)

        # The budgeted walk is the only source for ignored files (and, until a
        # ``git status`` has run, untracked ones), so it always runs. Alongside
        # it, git's index adds every tracked file in one read however large the
        # repo, and the Changed tab's latest ``git status`` adds untracked files
        # past the budget. Absolute (browse-anywhere) paths have no registry.
        walk = _asyncio.ensure_future(
            fs.search_files(
                q,
                path=path,
                include=include_patterns,
                exclude=exclude_patterns,
                limit=limit,
            )
        )
        indexed: list[FilesystemEntry] | None = None
        try:
            registry = None
            if not fs._absolute(path):
                env_root = fs._resolve("")
                registry = await _resolve_session_fs_registry(session_id)
                if (
                    registry is None
                    or registry.cwd != env_root
                    or registry.git_root != detect_git_root(env_root)
                ):
                    # The session registry watches a different tree than this
                    # walk covers, or a repository boundary moved since it was
                    # built; either way its index would answer for the wrong
                    # files. Consult one rooted where the search actually runs.
                    registry = _search_registry_for_root(env_root)
            if registry is not None:
                indexed = await run_slow_io(
                    index_search,
                    registry,
                    fs._resolve(path),
                    _validate_path(path) if path else "",
                    q,
                    include=include_patterns,
                    exclude=exclude_patterns,
                    limit=limit,
                )
        except BaseException:
            walk.cancel()
            raise
        entries, truncated = await walk
        if indexed is not None:
            entries = merge_entries(indexed, entries, limit)
        data = [_fs_entry_to_dict(e) for e in entries]
        return JSONResponse(
            status_code=200,
            content={
                "object": "list",
                "base": str(fs._resolve(path)),
                "data": data,
                "has_more": len(entries) >= limit,
                # The scan budget ran out before the tree did, so "no matches"
                # here would be a lie — the caller must be able to say so.
                "truncated": truncated,
            },
        )

    async def _changes_registry(
        session_id: str, environment_id: str, agent_spec: AgentSpec | None
    ) -> FilesystemRegistry | None:
        from omnigent.runtime.filesystem_registry import MultiRepositoryFilesystemRegistry

        if environment_id != DEFAULT_ENVIRONMENT_ID:
            try:
                resource_registry.resolve_environment(session_id, environment_id, agent_spec)
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.NOT_FOUND) from exc
        registry = await _resolve_session_fs_registry(session_id)
        if isinstance(registry, MultiRepositoryFilesystemRegistry):
            return registry.with_git_runner(
                lambda argv, cwd, timeout: resource_registry.resolve_environment(
                    session_id, environment_id, agent_spec
                ).run_git(argv, cwd, timeout)
            )
        return registry

    # A browser abandons a slow listing but its git status keeps running, so
    # refetches would pile up on the slow-IO pool; concurrent ones share a scan.
    changes_scans: FreshCallCoalescer[tuple[str, str], list[dict[str, Any]]] = FreshCallCoalescer()

    @app.get("/v1/sessions/{session_id}/resources/environments/{environment_id}/changes")
    async def list_filesystem_changes(
        session_id: str,
        environment_id: str,
    ) -> JSONResponse:
        from omnigent.runtime.filesystem_registry import GitStatusUnavailable

        agent_spec = await _require_os_env(session_id)
        await _ensure_session_registered(session_id)

        async def scan() -> list[dict[str, Any]]:
            # Resolved when the scan starts, so a multi-repository Git budget
            # does not run down while the request waits its turn.
            session_registry = await _changes_registry(session_id, environment_id, agent_spec)
            if session_registry is None:
                return []
            # git status can take seconds; keep it off the loop (relay probes)
            # and off the default pool (native message delivery).
            return await run_slow_io(session_registry.list_changed_files, session_id, limit=10_000)

        try:
            raw_changes = await changes_scans.run((session_id, environment_id), scan)
        except GitStatusUnavailable as exc:
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "git_status_failed", "message": exc.reason}},
            )
        data = [
            {
                "object": "session.environment.filesystem.entry",
                "path": rec["path"],
                "name": rec["path"].split("/")[-1],
                "status": rec["status"],
                "bytes": rec.get("bytes"),
                "modified_at": rec.get("modified_at"),
                "lines_added": rec.get("lines_added"),
                "lines_removed": rec.get("lines_removed"),
                "untracked_lines": rec.get("untracked_lines"),
                **(
                    {"repository_root": rec["repository_root"]} if "repository_root" in rec else {}
                ),
            }
            for rec in raw_changes
        ]
        return JSONResponse(
            status_code=200,
            content={"object": "list", "data": data, "has_more": False},
        )

    @app.get(
        "/v1/sessions/{session_id}/resources/environments"
        "/{environment_id}/diff/{relative_path:path}"
    )
    async def read_environment_file_diff(
        session_id: str,
        environment_id: str,
        relative_path: str,
    ) -> JSONResponse:
        agent_spec = await _require_os_env(session_id)
        await _ensure_session_registered(session_id)
        session_registry = await _changes_registry(session_id, environment_id, agent_spec)

        from omnigent.entities.environment_filesystem import InvalidPath
        from omnigent.runner.environment_filesystem import _validate_path

        try:
            relative_path = _validate_path(relative_path)
        except InvalidPath as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_path",
                        "message": str(exc),
                    }
                },
            )
        if not relative_path:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_path",
                        "message": "Cannot diff the environment root",
                    }
                },
            )

        from omnigent.runtime.filesystem_registry import GitStatusUnavailable

        try:
            # Offloaded like list_filesystem_changes: get_changed_file shells out
            # to git (status + show) synchronously, so keep it off the loop.
            record = (
                await run_slow_io(session_registry.get_changed_file, session_id, relative_path)
                if session_registry is not None
                else None
            )
        except GitStatusUnavailable as exc:
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "git_status_failed", "message": exc.reason}},
            )
        if record is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": (
                            f"Path {relative_path!r} is not in the "
                            "changed-files registry for this session"
                        ),
                    }
                },
            )
        is_deleted = record.get("status") == "deleted"

        from omnigent.runner.environment_filesystem import _MAX_READ_BYTES, CallerProcessFilesystem

        def no_text_diff(content_state: str) -> JSONResponse:
            # A binary or oversized file has no text diff worth showing, and its
            # bytes as replacement-character text would be a response several
            # times the file's size, encoded and sent on this loop.
            return JSONResponse(
                status_code=200,
                content={
                    "object": "session.environment.filesystem.file_diff",
                    "path": relative_path,
                    "before": None,
                    "after": None,
                    "content_state": content_state,
                },
            )

        after: str | None = None
        if not is_deleted:
            env = resource_registry.resolve_environment(session_id, environment_id, agent_spec)
            fs = CallerProcessFilesystem(env)
            content = await fs.read(relative_path, limit=None, max_bytes=_MAX_READ_BYTES)
            # The read classifies the file the way the Files panel does: binary
            # content comes back as raw bytes with no text encoding.
            if content.encoding is None:
                return no_text_diff("binary")
            if content.truncated:
                return no_text_diff("too_large")
            after = content.data.decode(content.encoding, errors="replace")

        try:
            before = (
                await run_slow_io(session_registry.get_baseline, relative_path)
                if session_registry is not None
                else None
            )
        except GitStatusUnavailable as exc:
            return JSONResponse(
                status_code=500,
                content={"error": {"code": "git_status_failed", "message": exc.reason}},
            )
        if before is not None:
            before_state = _text_diff_unavailable(before, _MAX_READ_BYTES)
            if before_state is not None:
                return no_text_diff(before_state)

        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.filesystem.file_diff",
                "path": relative_path,
                "before": None if record.get("status") == "created" and before == "" else before,
                "after": after,
                **(
                    {"baseline_state": "unknown"}
                    if before is None and record.get("status") != "created"
                    else {}
                ),
            },
        )

    # Pull request reads use the provider dispatcher; route names stay compatible.
    # Provider calls block on a CLI or API, so run them outside the event loop.

    async def _github_workspace_root(session_id: str) -> str:
        """Resolve the workspace root for GitHub routes, or 404 when headless."""
        agent_spec = await _require_os_env(session_id)
        root = resource_registry.compute_default_env_root(session_id, agent_spec)
        if root is None:
            raise HTTPException(
                status_code=404,
                detail="Session has no filesystem; GitHub API unavailable.",
            )
        return root

    async def _github_call(
        session_id: str,
        operation: str,
        *,
        server_tracked: object = False,
        default_pr_url: object = None,
        **kwargs: Any,
    ) -> JSONResponse:
        from omnigent.runner import pr_resource

        root = await _github_workspace_root(session_id)
        function = getattr(pr_resource, operation)

        def call() -> dict[str, Any]:
            with pr_resource.server_tracking(server_tracked, default_pr_url):
                return function(root, session_id=session_id, **kwargs)

        try:
            result = await run_provider_cli(call)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(status_code=200, content=result)

    @app.get("/v1/sessions/{session_id}/resources/repository-branches")
    async def get_repository_branches(session_id: str, repositories: str) -> JSONResponse:
        """Inspect server-provided repository targets in the existing workspace."""
        from omnigent.workspace_fs import WorkspaceReaderError, read_repository_branches

        root = await _github_workspace_root(session_id)
        try:
            targets = json.loads(repositories)
            if not isinstance(targets, list) or any(
                not isinstance(target, dict)
                or not isinstance(target.get("url"), str)
                or not isinstance(target.get("path"), str)
                for target in targets
            ):
                raise ValueError("Invalid repository targets")
            result = await run_slow_io(read_repository_branches, Path(root), targets)
        except WorkspaceReaderError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid repository targets") from exc
        return JSONResponse(content=result)

    @app.get("/v1/sessions/{session_id}/resources/github")
    async def read_github_info(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        allow_cached: bool = False,
        account_rights: bool = False,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "cached_pr_info",
            pr_url=pr_url,
            allow_cached=allow_cached,
            account_rights=account_rights,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/changes")
    async def read_github_changes(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        head_sha: str | None = None,
        base_sha: str | None = None,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_changed_files",
            head_sha=head_sha,
            base_sha=base_sha,
            pr_url=pr_url,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/commits")
    async def read_github_commits(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        head_sha: str | None = None,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_commits",
            head_sha=head_sha,
            pr_url=pr_url,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/diff")
    async def read_github_pr_diff(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        head_sha: str | None = None,
        base_sha: str | None = None,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_diff",
            head_sha=head_sha,
            base_sha=base_sha,
            pr_url=pr_url,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/commit-diff")
    async def read_github_commit_diff(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        commit_sha: str | None = None,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_commit_diff",
            commit_sha=commit_sha,
            pr_url=pr_url,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/compare-diff")
    async def read_github_compare_diff(
        session_id: str,
        pr_url: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        head_sha: str | None = None,
        from_sha: str | None = None,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_compare_diff",
            head_sha=head_sha,
            from_sha=from_sha,
            pr_url=pr_url,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/diff/{relative_path:path}")
    async def read_github_file_diff(
        session_id: str,
        relative_path: str,
        base: str | None = None,
        pr_url: str | None = None,
        previous_path: str | None = None,
        head_sha: str | None = None,
        base_sha: str | None = None,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
    ) -> JSONResponse:
        if relative_path.startswith("/") or any(
            seg in ("", "..") for seg in relative_path.split("/")
        ):
            raise HTTPException(status_code=400, detail="Invalid path")
        return await _github_call(
            session_id,
            "pr_file_diff",
            base=base or "",
            path=relative_path,
            pr_url=pr_url,
            previous_path=previous_path,
            head_sha=head_sha,
            base_sha=base_sha,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.post("/v1/sessions/{session_id}/resources/github/prs")
    async def update_github_pr_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "update_session_pr",
            url=body["url"],
            action=body.get("action", "attach"),
            reply=body.get("reply"),
            **_server_tracking_fields(body),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/preferences")
    async def set_github_preference_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        return await _github_call(
            session_id,
            "set_pr_preference",
            account=body.get("account"),
            remote=body.get("remote"),
            pr_url=body.get("pr_url"),
            **_server_tracking_fields(body),
        )

    @app.get("/v1/sessions/{session_id}/resources/github/labels")
    async def read_github_labels(
        session_id: str, pr_url: str | None = None, server_tracked: bool = False
    ) -> JSONResponse:
        return await _github_call(
            session_id, "pr_labels", pr_url=pr_url, server_tracked=server_tracked
        )

    @app.post("/v1/sessions/{session_id}/resources/github/labels")
    async def update_github_labels_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "update_pr_labels",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
            add=body.get("add", []),
            remove=body.get("remove", []),
        )

    @app.get("/v1/sessions/{session_id}/resources/github/merge-options")
    async def read_github_merge_options(
        session_id: str, pr_url: str | None = None, server_tracked: bool = False
    ) -> JSONResponse:
        return await _github_call(
            session_id, "pr_merge_options", pr_url=pr_url, server_tracked=server_tracked
        )

    @app.post("/v1/sessions/{session_id}/resources/github/merge")
    async def merge_github_pr_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "merge_pr",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
            merge_method=body.get("merge_method"),
            expected_head=body.get("expected_head"),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/merge-as")
    async def merge_github_pr_as_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "merge_pr_as",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
            merge_method=body.get("merge_method"),
            expected_head=body.get("expected_head"),
            account=body.get("account"),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/disable-auto-merge")
    async def disable_github_auto_merge_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "disable_pr_auto_merge",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
        )

    @app.get("/v1/sessions/{session_id}/resources/github/reviewers")
    async def read_github_reviewers(
        session_id: str, pr_url: str | None = None, server_tracked: bool = False
    ) -> JSONResponse:
        return await _github_call(
            session_id, "pr_review_candidates", pr_url=pr_url, server_tracked=server_tracked
        )

    @app.post("/v1/sessions/{session_id}/resources/github/reviewers")
    async def update_github_reviewers_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "update_pr_reviewers",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
            add=body.get("add", []),
            remove=body.get("remove", []),
        )

    @app.get("/v1/sessions/{session_id}/resources/github/review-threads")
    async def read_review_threads_route(
        session_id: str,
        pr_url: str,
        after: str = "",
        head_sha: str = "",
        base_sha: str = "",
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        account_rights: bool = False,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_review_threads",
            pr_url=pr_url,
            after=after,
            head_sha=head_sha,
            base_sha=base_sha,
            account_rights=account_rights,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.get("/v1/sessions/{session_id}/resources/github/review-threads/{thread_id}/comments")
    async def read_review_thread_comments_route(
        session_id: str,
        thread_id: str,
        pr_url: str,
        after: str,
        server_tracked: bool = False,
        default_pr_url: str | None = None,
        account_rights: bool = False,
    ) -> JSONResponse:
        return await _github_call(
            session_id,
            "pr_review_thread_comments",
            pr_url=pr_url,
            thread_id=thread_id,
            after=after,
            account_rights=account_rights,
            server_tracked=server_tracked,
            default_pr_url=default_pr_url,
        )

    @app.post("/v1/sessions/{session_id}/resources/github/review-threads")
    async def create_review_thread_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "create_pr_review_thread",
            pr_url=body["pr_url"],
            body=body.get("body"),
            anchor=body.get("anchor"),
            **_server_tracking_fields(body),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/review-threads/{thread_id}/replies")
    async def reply_to_review_thread_route(
        session_id: str, thread_id: str, request: Request
    ) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "reply_to_pr_review_thread",
            thread_id=thread_id,
            pr_url=body["pr_url"],
            body=body.get("body"),
            **_server_tracking_fields(body),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/comments")
    async def create_github_comment_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "create_pr_comment",
            pr_url=body["pr_url"],
            body=body.get("body"),
            **_server_tracking_fields(body),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/details")
    async def update_github_details_route(session_id: str, request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pr_url"), str):
            raise HTTPException(status_code=400, detail="Expected a pull request URL")
        return await _github_call(
            session_id,
            "update_pr_details",
            pr_url=body["pr_url"],
            **_server_tracking_fields(body),
            title=body.get("title"),
            body=body.get("body"),
        )

    @app.post("/v1/sessions/{session_id}/resources/github/attachments")
    async def upload_github_attachment_route(
        session_id: str,
        request: Request,
        pr_url: str,
        name: str = "",
        server_tracked: bool = False,
    ) -> JSONResponse:
        # The server forwards the file's raw bytes, already capped at its size limit.
        return await _github_call(
            session_id,
            "upload_pr_attachment",
            pr_url=pr_url,
            name=name,
            content=await request.body(),
            server_tracked=server_tracked,
        )

    @app.get(
        "/v1/sessions/{session_id}/resources/environments"
        "/{environment_id}/filesystem/{relative_path:path}"
    )
    async def read_or_list_environment_path(
        session_id: str,
        environment_id: str,
        relative_path: str,
        request: Request,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        download: bool = False,
        # ``reach`` admits a workspace symlink whose target lies outside the
        # workspace but within the environment's reach. Only the server sends
        # it, for a caller who may browse that target by absolute path.
        scope: str = Query(default="workspace", pattern="^(workspace|reach)$"),
    ) -> Response:
        await _require_os_env(session_id)
        follow_outward_links = scope == "reach"
        if download:
            return await _fs_download(
                session_id,
                environment_id,
                relative_path,
                range_header=request.headers.get("range")
                if "if-range" not in request.headers
                else None,
                follow_outward_links=follow_outward_links,
            )
        return await _fs_list_or_read(
            session_id,
            environment_id,
            relative_path,
            limit=limit,
            after=after,
            before=before,
            order=order,
            follow_outward_links=follow_outward_links,
        )

    async def _read_editor_text(fs: CallerProcessFilesystem, relative_path: str) -> str | None:
        """Return *relative_path*'s complete UTF-8 text, or ``None`` when it has none."""
        try:
            existing = await fs.read(relative_path, limit=None)
        except Exception:  # noqa: BLE001
            return None  # a new or unreadable file has no text to keep
        if existing.encoding != "utf-8" or existing.truncated:
            return None
        return existing.data.decode("utf-8")

    def _forget_other_environment_original(
        relative_path: str, session_id: str, environment_id: str
    ) -> None:
        """Make the original unknown before a non-default environment changes the path."""
        if filesystem_registry is not None and environment_id != DEFAULT_ENVIRONMENT_ID:
            # Another environment may hold a different file at this relative path.
            filesystem_registry.forget_original(relative_path, session_id=session_id)

    async def _seed_editor_original(
        fs: CallerProcessFilesystem, relative_path: str, session_id: str, environment_id: str
    ) -> None:
        """Seed the original an editor save replaces, when it is complete text."""
        if filesystem_registry is None:
            return
        _forget_other_environment_original(relative_path, session_id, environment_id)
        original = await _read_editor_text(fs, relative_path)
        filesystem_registry.seed_snapshot(relative_path, original, session_id=session_id)

    async def _record_editor_change(
        fs: CallerProcessFilesystem, relative_path: str, operation: str, session_id: str
    ) -> None:
        """Record an editor save, passing its text when it may restore the original."""
        if filesystem_registry is None:
            return
        await filesystem_registry.record_tracked_change(
            relative_path, operation, session_id, lambda: _read_editor_text(fs, relative_path)
        )

    def _owner_only_write_refusal(
        session_id: str,
        environment_id: str,
        env: Any,
        agent_spec: AgentSpec | None,
        relative_path: str,
        *,
        follow_leaf: bool,
        recursive: bool = False,
    ) -> JSONResponse | None:
        """The refusal for a non-owner's change the server asked this runner to check.

        The server sends ``harness_config_guard`` only for a non-owner while its owner-only gate
        is on; it can't see where a symlink leads.

        :returns: A 403 naming the reason and the matched entry, or ``None`` to proceed.
        """
        workspace = (
            env
            if environment_id == DEFAULT_ENVIRONMENT_ID
            else resource_registry.resolve_environment(
                session_id, DEFAULT_ENVIRONMENT_ID, agent_spec
            )
        ).cwd
        refusal = harness_config_write_refusal(
            env.cwd, workspace, relative_path, follow_leaf=follow_leaf, recursive=recursive
        )
        if refusal is None:
            return None
        reason, entry = refusal
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "code": OWNER_ONLY_WRITE_ERROR_CODE,
                    "message": "Only the session's owner can make this change",
                    "reason": reason,
                    "entry": entry,
                }
            },
        )

    @app.put(
        "/v1/sessions/{session_id}/resources/environments"
        "/{environment_id}/filesystem/{relative_path:path}"
    )
    async def write_environment_file(
        session_id: str,
        environment_id: str,
        relative_path: str,
        request: Request,
        harness_config_guard: bool = Query(default=False),
    ) -> JSONResponse:
        from omnigent.runner.environment_filesystem import (
            CallerProcessFilesystem,
            ContentTooLargeToHash,
        )

        # A server forwards a large body unparsed, so refuse a bad one here as it would.
        try:
            body = await request.json()
        except (ValueError, RecursionError) as exc:  # invalid JSON or text encoding
            return _invalid_write_body(f"Request body must be a JSON object: {exc}")
        if not isinstance(body, dict):
            return _invalid_write_body("Request body must be a JSON object.")
        agent_spec = await _require_os_env(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )
        if harness_config_guard and (
            refusal := _owner_only_write_refusal(
                session_id, environment_id, env, agent_spec, relative_path, follow_leaf=True
            )
        ):
            return refusal
        fs = CallerProcessFilesystem(env)
        content_str = body.get("content", "")
        encoding = body.get("encoding", "utf-8")
        create_parents = body.get("create_parents", True)
        content_bytes = content_str.encode(encoding)
        if_match = request.headers.get("if-match")
        if if_match is not None and if_match.strip() != "*":
            # RFC 9110 If-Match: a different current ETag means a newer write, so refuse it.
            # Not atomic with the write below: this narrows the race but doesn't close it.
            # A file too large to hash never had an ETag issued, so it never matches.
            try:
                current_sha256 = await fs.content_sha256(relative_path)
            except ContentTooLargeToHash:
                current_sha256 = None
            current_etag = f'"{current_sha256}"' if current_sha256 else None
            offered = {tag.strip() for tag in if_match.split(",")}
            if current_etag is None or current_etag not in offered:
                return JSONResponse(
                    status_code=412,
                    content={
                        "error": {
                            "code": "precondition_failed",
                            "message": (
                                f"Path {relative_path!r} changed since it was "
                                "read; reopen it and save again"
                            ),
                        }
                    },
                )
        await _seed_editor_original(fs, relative_path, session_id, environment_id)
        result = await fs.write(
            relative_path,
            content_bytes,
            create_parents=create_parents,
        )
        await _record_editor_change(fs, relative_path, result.operation, session_id)
        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.filesystem.write_result",
                "operation": result.operation,
                "path": result.path,
                "created": result.created,
                "bytes_written": result.bytes_written,
                "entry": _fs_entry_to_dict(result.entry) if result.entry else None,
            },
        )

    @app.patch(
        "/v1/sessions/{session_id}/resources/environments"
        "/{environment_id}/filesystem/{relative_path:path}"
    )
    async def edit_environment_file(
        session_id: str,
        environment_id: str,
        relative_path: str,
        request: Request,
        harness_config_guard: bool = Query(default=False),
    ) -> JSONResponse:
        from omnigent.entities.environment_filesystem import TextEditRequest
        from omnigent.runner.environment_filesystem import CallerProcessFilesystem

        agent_spec = await _require_os_env(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )
        if harness_config_guard and (
            refusal := _owner_only_write_refusal(
                session_id, environment_id, env, agent_spec, relative_path, follow_leaf=True
            )
        ):
            return refusal
        fs = CallerProcessFilesystem(env)
        await _seed_editor_original(fs, relative_path, session_id, environment_id)
        body = await request.json()
        edit_req = TextEditRequest(
            old_text=body.get("old_text"),
            new_text=body.get("new_text"),
            replace_all=body.get("replace_all", False),
        )
        result = await fs.edit_text(relative_path, edit_req)
        await _record_editor_change(fs, relative_path, result.operation, session_id)
        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.filesystem.edit_result",
                "operation": result.operation,
                "path": result.path,
                "replacements": result.replacements,
                "bytes_before": result.bytes_before,
                "bytes_after": result.bytes_after,
                "entry": _fs_entry_to_dict(result.entry) if result.entry else None,
            },
        )

    @app.delete(
        "/v1/sessions/{session_id}/resources/environments"
        "/{environment_id}/filesystem/{relative_path:path}"
    )
    async def delete_environment_path(
        session_id: str,
        environment_id: str,
        relative_path: str,
        recursive: bool = Query(default=False),
        harness_config_guard: bool = Query(default=False),
    ) -> JSONResponse:
        from omnigent.runner.environment_filesystem import CallerProcessFilesystem

        agent_spec = await _require_os_env(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )
        if harness_config_guard and (
            refusal := _owner_only_write_refusal(
                session_id,
                environment_id,
                env,
                agent_spec,
                relative_path,
                follow_leaf=False,
                recursive=recursive,
            )
        ):
            return refusal
        fs = CallerProcessFilesystem(env)
        _forget_other_environment_original(relative_path, session_id, environment_id)
        result = await fs.delete(relative_path, recursive=recursive)
        if filesystem_registry is not None and result.type in ("file", "symlink"):
            filesystem_registry.record_change(relative_path, "deleted", session_id)
        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.filesystem.delete_result",
                "operation": result.operation,
                "path": result.path,
                "deleted": result.deleted,
                "type": result.type,
                "bytes_deleted": result.bytes_deleted,
                "entries_deleted": result.entries_deleted,
            },
        )

    async def _fs_download(
        session_id: str,
        environment_id: str,
        path: str,
        *,
        range_header: str | None = None,
        follow_outward_links: bool = False,
    ) -> Response:
        """Serve complete or ranged file bytes from the authorized descriptor.

        The read path inlines content in a JSON envelope, so it caps at
        ``_MAX_READ_BYTES``. A download streams from a descriptor and needs
        no cap; ``open_download`` binds that descriptor to what the sandbox
        can read before a byte is served.

        :param session_id: Session identifier.
        :param environment_id: Environment resource id.
        :param path: Path within the environment, or an absolute path.
        :param range_header: An optional HTTP byte range for media seeking.
        :param follow_outward_links: Admit a workspace symlink whose target
            lies outside the workspace but within the environment's reach.
        :returns: The file streamed with ``Content-Disposition: attachment``.
        :raises InvalidPath: If the path names a directory.
        :raises FilesystemPathNotFound: If nothing the caller may see exists
            at the path.
        """
        from omnigent.runner.environment_filesystem import CallerProcessFilesystem

        await _ensure_session_registered(session_id)
        agent_spec = await _resolve_session_agent_spec(session_id)
        env = resource_registry.resolve_environment(session_id, environment_id, agent_spec)
        fs = CallerProcessFilesystem(env, follow_outward_links=follow_outward_links)
        fobj, resolved, size = await fs.open_download(path)
        headers = {"Accept-Ranges": "bytes"}
        try:
            byte_range = _download_byte_range(range_header, size) if range_header else None
        except RangeNotSatisfiable:
            fobj.close()
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)
        start, end = byte_range if byte_range is not None else (0, size)
        length = end - start
        if byte_range is not None:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"

        async def _chunks() -> AsyncIterator[bytes]:
            # Stop at the size announced in Content-Length so a file growing
            # underneath the download cannot overrun the response.
            remaining = length
            try:
                if start:
                    await asyncio.to_thread(fobj.seek, start)
                while remaining > 0:
                    chunk = await asyncio.to_thread(fobj.read, min(64 * 1024, remaining))
                    if not chunk:
                        # Ending short of Content-Length would hand the client
                        # a silently incomplete file; abort the transfer instead
                        # so the connection drops and the client sees a failure.
                        _logger.warning(
                            "Download of %s aborted: file shrank while streaming "
                            "(sent %d of %d announced bytes)",
                            resolved.name,
                            length - remaining,
                            length,
                        )
                        raise RuntimeError(f"{resolved.name} shrank during download")
                    remaining -= len(chunk)
                    yield chunk
            finally:
                fobj.close()

        # Same header Starlette's FileResponse builds: a plain quoted filename
        # when it is URL-safe, else the RFC 5987 encoded form.
        quoted = urllib.parse.quote(resolved.name)
        disposition = (
            f'attachment; filename="{resolved.name}"'
            if quoted == resolved.name
            else f"attachment; filename*=utf-8''{quoted}"
        )
        return StreamingResponse(
            _chunks(),
            status_code=206 if byte_range is not None else 200,
            media_type=mimetypes.guess_type(resolved.name)[0] or "application/octet-stream",
            headers={
                **headers,
                "Content-Length": str(length),
                "Content-Disposition": disposition,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _fs_list_or_read(
        session_id: str,
        environment_id: str,
        path: str,
        *,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
        follow_outward_links: bool = False,
    ) -> JSONResponse:
        from omnigent.runner.environment_filesystem import _MAX_READ_BYTES, CallerProcessFilesystem

        await _ensure_session_registered(session_id)
        agent_spec = await _resolve_session_agent_spec(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )

        fs = CallerProcessFilesystem(env, follow_outward_links=follow_outward_links)
        resolved = fs._resolve(path)

        if resolved.is_dir():
            page = await fs.list_dir(
                path,
                limit=limit,
                after=after,
                before=before,
                order=order,
            )
            data = [_fs_entry_to_dict(e) for e in page.data]
            return JSONResponse(
                status_code=200,
                content={
                    "object": "list",
                    # Absolute base the entry paths are relative to. Callers
                    # that only ever browse the workspace can keep ignoring it.
                    "base": str(resolved),
                    "data": data,
                    "first_id": page.first_id,
                    "last_id": page.last_id,
                    "has_more": page.has_more,
                },
            )

        # File previews need every line within the byte cap.
        content = await fs.read(path, max_bytes=_MAX_READ_BYTES)
        content_type_guess, _ = mimetypes.guess_type(path)
        payload: dict[str, object] = {
            "object": "session.environment.filesystem.file_content",
            "path": content.path,
            "content_type": content_type_guess,
            "bytes": content.bytes,
            "truncated": content.truncated,
        }
        if content.encoding:
            payload["encoding"] = content.encoding
            payload["content"] = content.data.decode(content.encoding)
        else:
            import base64

            payload["encoding"] = "base64"
            payload["content"] = base64.b64encode(content.data).decode()
        headers = {}
        if not content.truncated:
            # Strong validator over the bytes a conditional write compares against.
            headers["ETag"] = f'"{hashlib.sha256(content.data).hexdigest()}"'
        return JSONResponse(status_code=200, content=payload, headers=headers)

    def _fs_entry_to_dict(entry: FilesystemEntry) -> dict[str, object]:
        from omnigent.runner.environment_filesystem import entry_payload

        return entry_payload(entry)

    return ResourceRoutes(
        ensure_native_terminal_for_turn=_ensure_native_terminal_for_turn,
        require_os_env=_require_os_env,
        resolve_conversation_id=_resolve_conversation_id,
    )
