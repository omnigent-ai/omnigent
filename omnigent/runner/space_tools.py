"""Runner-side handlers for the ``sys_space_*`` tools.

The runner has no space store, so each tool calls the server's ``/v1/spaces``
routes as the session's owner, naming the calling session in the orchestration
header so the server can refuse a call from a shared session. ``sys_space_records``
goes through the same data bridge the sandboxed frame uses (``POST .../rpc``),
against the space's published revision. Results come back as the routes' JSON.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
import weakref
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import REQUEST_HOST_EXTENSION
from omnigent.stores.space_store import is_space_id
from omnigent.tools.builtins.spaces import SPACE_RECORD_OPS, SPACE_TOOL_NAMES

__all__ = ["SPACE_TOOL_NAMES", "execute_space_tool"]

_BASE = "/v1/spaces"
_TIMEOUT = 30.0
# What a server answers for a path it has no route for: FastAPI's default body, or
# the web UI catch-all's generic error.
_UNROUTED_NOT_FOUND_BODIES = (
    {"detail": "Not Found"},
    {"error": {"code": "not_found", "message": "Not found"}},
)
_UNSUPPORTED = "this Omnigent server has no spaces"


class _ToolError(Exception):
    """A tool failure reported to the agent as ``{"error": ...}``."""

    def __init__(self, error: Any) -> None:
        super().__init__(str(error))
        self.error = error


def _segment(value: Any, label: str) -> str:
    """*value* as one URL path segment."""
    if not isinstance(value, str) or not value:
        raise _ToolError(f"invalid_input: {label} is required")
    return quote(value, safe="")


def _space_id(args: dict[str, Any]) -> str:
    value = args.get("space_id")
    if not isinstance(value, str) or not is_space_id(value):
        raise _ToolError("invalid_input: space_id must be a space's ID from sys_space_list")
    return value


def _invocation(
    conversation_id: str, call_id: str | None, invocation_id: str | None
) -> str | None:
    """What names this tool invocation for a derived operation ID, or ``None``.

    The harness's output item ID is minted once per invocation, so a redelivered call
    keeps it while an independent call gets another, even one with the same call ID (a
    harness can derive call IDs from the call's content, as the Gemini adapter does).
    Without one, the call ID within this session is the best there is. Either is scoped
    to the session, so another session's call never matches.
    """
    if invocation_id:
        return f"item\0{conversation_id}\0{invocation_id}"
    if call_id:
        return f"call\0{conversation_id}\0{call_id}"
    return None


def _operation_id(args: dict[str, Any], invocation: str | None) -> str:
    """The agent's operation ID, or one derived from the invocation so its retries match."""
    given = args.get("operation_id")
    if isinstance(given, str) and given:
        return given
    seed = invocation or uuid.uuid4().hex
    return "tool-" + hashlib.sha256(seed.encode()).hexdigest()[:40]


def _is_unrouted(response: httpx.Response) -> bool:
    if response.status_code == 405:
        return True
    if response.status_code != 404:
        return False
    try:
        return response.json() in _UNROUTED_NOT_FOUND_BODIES
    except ValueError:
        return False


def _space_of(path: str) -> str | None:
    """The space ID a route path names (``/<space>/rpc``), or ``None`` for a collection route."""
    segment = path.strip("/").split("/", 1)[0]
    return segment if is_space_id(segment) else None


# Learned keys live as long as the client they were learned on, across tool invocations.
_ROUTING_KEYS_BY_CLIENT: weakref.WeakKeyDictionary[httpx.AsyncClient, dict[str, str]] = (
    weakref.WeakKeyDictionary()
)


def _routing_keys_of(client: httpx.AsyncClient) -> dict[str, str]:
    keys = _ROUTING_KEYS_BY_CLIENT.get(client)
    if keys is None:
        keys = _ROUTING_KEYS_BY_CLIENT[client] = {}
    return keys


def _wrong_replica_key(error: Any) -> str | None:
    """The routing key a ``wrong_replica`` refusal names, or ``None`` for any other error."""
    if not isinstance(error, dict) or error.get("code") != "wrong_replica":
        return None
    details = error.get("details")
    key = details.get("routing_key") if isinstance(details, dict) else None
    return key if isinstance(key, str) else None


class _Server:
    """The session owner's calls to the space routes.

    A space's responses carry its routing key once the server's owner cache is on. The client
    then sends it with every later call for that space, and a ``wrong_replica`` refusal is retried
    once with the key the refusal names.
    """

    def __init__(self, client: httpx.AsyncClient, conversation_id: str) -> None:
        self._client = client
        self._headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id}
        self._routing_keys = _routing_keys_of(client)

    async def call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """The route's JSON, or raise :class:`_ToolError` with the server's error."""
        space_id = _space_of(path)
        for attempt in range(2):
            key = self._routing_keys.get(space_id) if space_id is not None else None
            # The key travels as the host-key extension, which the auth flow turns into the routing
            # header. The header is also set here, so a key still reaches the server when the
            # runner's own routing-header emission is turned off.
            headers = dict(self._headers)
            extensions = None
            if key is not None:
                headers[OMNIGENT_SLICE_KEY_HEADER] = key
                extensions = {REQUEST_HOST_EXTENSION: key}
            try:
                response = await self._client.request(
                    method,
                    f"{_BASE}{path}",
                    json=body,
                    params={
                        key: value for key, value in (params or {}).items() if value is not None
                    }
                    or None,
                    headers=headers,
                    extensions=extensions,
                    timeout=_TIMEOUT,
                )
            except httpx.HTTPError as exc:
                raise _ToolError(f"could not reach the server: {exc}") from exc
            if _is_unrouted(response):
                raise _ToolError(_UNSUPPORTED)
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if space_id is not None and isinstance(payload, dict):
                learned = payload.get("routing_key")
                if isinstance(learned, str):
                    self._routing_keys[space_id] = learned
            if response.status_code >= 400:
                error = payload.get("error") if isinstance(payload, dict) else None
                refused_key = _wrong_replica_key(error)
                if space_id is not None and refused_key is not None and attempt == 0:
                    self._routing_keys[space_id] = refused_key
                    continue
                if isinstance(error, dict) and error.get("message") == "Not found":
                    # The spaces feature is off on this server.
                    raise _ToolError(_UNSUPPORTED)
                raise _ToolError(error if error is not None else response.text[:500])
            return payload
        raise _ToolError("This space is served by another replica; try again")


async def _record(
    server: _Server, args: dict[str, Any], space_id: str, invocation: str | None
) -> Any:
    op = args.get("op")
    if not isinstance(op, str) or op not in SPACE_RECORD_OPS:
        raise _ToolError(f"invalid_input: op must be one of {', '.join(SPACE_RECORD_OPS)}")
    params = {
        key: value
        for key, value in args.items()
        if key in {"collection", "id", "value", "if_version", "limit", "cursor"}
    }
    if op in {"create", "replace", "delete"}:
        params["operation_id"] = _operation_id(args, invocation)
    path = f"/{space_id}"
    revision = (await server.call("GET", path)).get("published_revision")
    if not isinstance(revision, str):
        raise _ToolError("This space has not been published; publish a revision first")
    request = {"protocol": 1, "method": SPACE_RECORD_OPS[op], "params": params}
    for attempt in range(2):
        try:
            answer = await server.call(
                "POST",
                f"{path}/rpc",
                body={**request, "request_id": uuid.uuid4().hex, "revision_id": revision},
            )
        except _ToolError as exc:
            details = exc.error.get("details") if isinstance(exc.error, dict) else None
            # Someone published meanwhile; the records stay the same, so ask again.
            if attempt == 0 and isinstance(details, dict) and "published_revision" in details:
                revision = details["published_revision"]
                continue
            raise
        result = answer.get("result") if isinstance(answer, dict) else answer
        # Always an object, so a missing record reads the same in every harness.
        return {"record": result} if op == "get" else result
    raise AssertionError("unreachable")


async def _run(
    tool_name: str,
    args: dict[str, Any],
    *,
    server: _Server,
    conversation_id: str,
    invocation: str | None,
) -> Any:
    if tool_name == "sys_space_list":
        query = {"limit": args.get("limit"), "cursor": args.get("cursor")}
        return await server.call("GET", "", params=query)
    if tool_name == "sys_space_create":
        as_template = args.get("as_template")
        if as_template is not None and not isinstance(as_template, bool):
            raise _ToolError("invalid_input: as_template must be a boolean")
        created = await server.call(
            "POST", "", body={"name": args.get("name"), "as_template": as_template is True}
        )
        # Checked after the create, as a scope check is: an older server makes a space. That
        # space is removed again, so a retry doesn't leave one behind.
        if as_template is True and not (
            isinstance(created, dict) and created.get("share_mode") == "template"
        ):
            removed = False
            if isinstance(created, dict) and isinstance(created.get("id"), str):
                with contextlib.suppress(_ToolError):
                    await server.call("DELETE", f"/{_segment(created['id'], 'id')}")
                    removed = True
            raise _ToolError(
                "this Omnigent server doesn't support template spaces; "
                + ("the space it made was removed" if removed else "it kept the space it made")
                + ", so don't use it as a template"
            )
        session_id = args.get("session_id", conversation_id)
        if session_id is None:
            return created
        try:
            await server.call(
                "PUT",
                f"/{created['id']}/sessions/{_segment(session_id, 'session_id')}",
                body={"linked": True},
            )
        except _ToolError as exc:
            # The space exists either way; say so rather than lose its ID.
            return {**created, "shown_in_session": None, "show_error": exc.error}
        return {**created, "shown_in_session": session_id}
    space_id = _space_id(args)
    path = f"/{space_id}"
    if tool_name == "sys_space_get":
        return await server.call("GET", path)
    if tool_name == "sys_space_describe":
        return await server.call("GET", f"{path}/describe")
    if tool_name == "sys_space_rename":
        return await server.call("PATCH", path, body={"name": args.get("name")})
    if tool_name == "sys_space_action_list":
        query = {"limit": args.get("limit"), "cursor": args.get("cursor")}
        return await server.call("GET", f"{path}/actions", params=query)
    if tool_name == "sys_space_action_update":
        changes = {
            key: value for key, value in args.items() if key in {"state", "summary", "session_id"}
        }
        body = {
            "if_version": args.get("if_version"),
            "operation_id": _operation_id(args, invocation),
            **changes,
        }
        action = _segment(args.get("id"), "id")
        return await server.call("PATCH", f"{path}/actions/{action}", body=body)
    if tool_name == "sys_space_comment_list":
        query = {
            "status": args.get("status"),
            "limit": args.get("limit"),
            "cursor": args.get("cursor"),
        }
        return await server.call("GET", f"{path}/comments", params=query)
    if tool_name == "sys_space_comment_update":
        comment = _segment(args.get("id"), "id")
        return await server.call(
            "PATCH", f"{path}/comments/{comment}", body={"status": args.get("status")}
        )
    if tool_name == "sys_space_revision_get":
        revision = args.get("revision_id") or "published"
        return await server.call("GET", f"{path}/revisions/{_segment(revision, 'revision_id')}")
    if tool_name == "sys_space_revision_create":
        body = {key: value for key, value in args.items() if key != "space_id"}
        scopes = body.get("collection_scopes")
        # Checked before anything is saved: an older server would store the revision and
        # leave nothing to check its answer against.
        if scopes is not None and (
            not isinstance(scopes, dict)
            or any(
                not isinstance(name, str) or not isinstance(v, str) for name, v in scopes.items()
            )
        ):
            raise _ToolError(
                "invalid_input: collection_scopes must map collection names to shared or viewer"
            )
        created = await server.call("POST", f"{path}/revisions", body=body)
        return _check_scopes_kept(body, created)
    if tool_name == "sys_space_publish":
        body = {"revision_id": args.get("revision_id"), "if_version": args.get("if_version")}
        return await server.call("POST", f"{path}/publish", body=body)
    if tool_name == "sys_space_records":
        return await _record(server, args, space_id, invocation)
    raise _ToolError(f"unknown space tool {tool_name}")


def _check_scopes_kept(body: dict, created: Any) -> Any:
    """Refuse a revision whose viewer collections the server didn't keep.

    A server from before per-viewer collections ignores ``collection_scopes`` and stores
    the revision with every collection shared; publishing it would put records meant to be
    private where every viewer reads them. Such a server answers without naming the scopes.
    """
    if not isinstance(created, dict) or "error" in created:
        return created
    wanted = {
        name: scope
        for name, scope in (body.get("collection_scopes") or {}).items()
        if scope == "viewer"
    }
    if not wanted:
        return created
    if created.get("collection_scopes") != wanted:
        raise _ToolError(
            "this Omnigent server doesn't support per-viewer collections; the revision "
            f"{created.get('id')} keeps every collection shared, so don't publish it. "
            "Leave collection_scopes out, or use a newer server"
        )
    return created


async def execute_space_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    call_id: str | None = None,
    invocation_id: str | None = None,
) -> str:
    """Run one ``sys_space_*`` call against the server's space routes.

    :param tool_name: One of :data:`SPACE_TOOL_NAMES`.
    :param arguments: The call's JSON arguments.
    :param server_client: HTTP client pointed at the Omnigent server, authenticated
        as the session's owner.
    :param conversation_id: The calling session.
    :param call_id: The harness's tool call ID.
    :param invocation_id: The harness's output item ID for this call. A write without
        an ``operation_id`` derives one from this, or else from *call_id*, within the
        session, so a retried call is applied once and an independent one is not taken
        for it.
    :returns: The route's JSON; ``{"error": ...}`` on failure, with the server's
        ``code``, ``message`` and ``details`` when it refused the call.
    """
    if server_client is None or not conversation_id:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    try:
        result = await _run(
            tool_name,
            args,
            server=_Server(server_client, conversation_id),
            conversation_id=conversation_id,
            invocation=_invocation(conversation_id, call_id, invocation_id),
        )
    except _ToolError as exc:
        return json.dumps({"error": exc.error}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)
