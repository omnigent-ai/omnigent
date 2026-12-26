"""Top-level ``omnigent resume`` dispatch.

Glue layer that converts the user's "take me back to where I was"
intent into the right wrapper invocation. Lives outside ``cli.py`` so
the dispatch logic (HTTP lookup, picker, claude-native handoff) is
testable without spinning up a Click runner, and so ``cli.py`` does
not need to import the claude-native wrapper at every CLI startup.

The dispatch contract:

- ``omnigent resume <conv_id>`` — fetch the conversation, read its
  ``omnigent.wrapper`` label, and dispatch by runtime.
- ``omnigent resume`` (no id) — open the cross-agent picker (see
  :func:`omnigent.repl._resume_picker.pick_conversation_cross_agent_from_sdk`)
  and dispatch the selection the same way.

Terminal-native conversations are dispatched in-process today.
Everything else surfaces a copy-pasteable hint to the existing
``omnigent run --resume`` invocation — the agentless ``run
--resume`` shape is tracked separately.
"""

from __future__ import annotations

import asyncio
import logging

import click
import httpx

from omnigent._wrapper_labels import (
    WRAPPER_LABEL_KEY as _WRAPPER_LABEL_KEY,
)
from omnigent.cli_invocation import cli_invocation
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.native.native_dispatch import resolve_hook_for_key

_logger = logging.getLogger(__name__)

# Characters a copy-paste commonly drags along around an id (sentence
# punctuation, quoting, brackets). Never valid in any id spelling, so
# stripping them from the ends cannot change which conversation resolves.
_PASTE_PUNCTUATION = " \t`'\"()[]{}<>.,;:"


def run_resume(
    *,
    target: str | None,
    server: str | None,
) -> None:
    """
    Resolve the user's resume request and dispatch by runtime.

    Direct-id form (``target`` provided) is the common CUJ — the user
    knows the conversation they want and types its id; we hit the
    server once for the wrapper label and route to the right wrapper.
    Picker form (``target`` is None) requires ``--server`` because
    starting an empty local server just to host the picker would
    leak state and collide with any other in-flight ``omnigent``
    process the user has running.

    :param target: Optional conversation id, e.g. ``"conv_abc123"``.
        ``None`` selects the picker form.
    :param server: Optional remote Omnigent server URL. Required in the
        picker form (no agent is supplied so we can't bootstrap a
        local server). For the direct-id form, ``None`` reads the
        persistent local session store and dispatches to the matching
        native wrapper.
    :returns: None when the dispatched wrapper exits.
    :raises click.UsageError: When the picker form is invoked
        without ``--server`` (the user-facing message names both
        recoverable paths).
    :raises click.ClickException: When the conversation cannot be
        resolved or the dispatched wrapper raises.
    """
    if target is None:
        if server is None:
            raise click.UsageError(
                f"`{cli_invocation()} resume` (no id) requires `--server <url>`. "
                f"Pass a conversation id (`{cli_invocation()} resume conv_...`) "
                "to use the persistent local store.",
            )
        target = _pick_conversation_for_resume(server=server)
        if target is None:
            # Picker cancelled (or no prior conversations on this
            # server). Treat as a clean exit — the user explicitly
            # chose not to pick anything.
            return

    _dispatch_by_runtime(
        target=target,
        server=server,
    )


def _pick_conversation_for_resume(
    *,
    server: str,
) -> str | None:
    """
    Run the cross-agent picker against *server* and return the choice.

    Wires the SDK client up just for the picker call; closes it on
    exit so a long picker hold doesn't keep the connection open.
    Cancellation (user hits ``q`` / Enter on an empty line) and
    empty-list both surface as ``None`` — the caller treats both as
    "no resume requested" and exits cleanly.

    :param server: Remote Omnigent server URL, e.g.
        ``"https://example.databricksapps.com"``.
    :returns: Selected conversation id, or ``None`` on cancel.
    """
    from omnigent.chat import _remote_headers
    from omnigent.repl._resume_picker import pick_conversation_cross_agent_from_sdk

    base_url = server.rstrip("/")
    headers = _remote_headers(server_url=base_url, host_id=None)
    # Resume is owner-only, so the picker lists only the caller's own
    # sessions — never ones merely shared with them. Resolve who the
    # caller is here so the picker can drop shared rows; best-effort, so
    # an unresolved identity just leaves the list unfiltered.
    owner_user_id = _resolve_current_user_id(base_url=base_url, headers=headers)

    async def _drive() -> str | None:
        """
        Open one SDK client, run the picker, close on exit.

        :returns: Selected conversation id, ``None`` on cancel /
            empty list.
        """
        # Deferred import: the SDK client is only needed for the picker, not for
        # every ``omnigent`` invocation. It waits out a rate-limited list.
        from omnigent.cli_auth import open_sdk_client

        async with open_sdk_client(base_url, headers=headers) as client:
            return await pick_conversation_cross_agent_from_sdk(
                client, owner_user_id=owner_user_id
            )

    try:
        return asyncio.run(_drive())
    except click.ClickException:
        raise
    except httpx.HTTPError as exc:
        # Network failure reaching ``server``. Surface a clear error
        # rather than a raw httpx traceback — the user can act on
        # "couldn't reach <url>" but not on a stack frame.
        raise click.ClickException(
            f"Failed to load conversations from {base_url!r}: {exc}",
        ) from exc
    except Exception as exc:
        # Catch-all to translate any other SDK/transport failure into
        # a user-actionable error. Re-raises ``ClickException`` so
        # other Click handlers don't double-wrap.
        raise click.ClickException(
            f"Picker failed against {base_url!r}: {type(exc).__name__}: {exc}",
        ) from exc


def _resolve_current_user_id(
    *,
    base_url: str,
    headers: dict[str, str],
) -> str | None:
    """
    Best-effort ``GET /v1/me`` to learn who the caller is.

    The cross-agent resume picker uses this to drop sessions merely
    *shared* with the caller (resume is owner-only). It is deliberately
    best-effort: a permissionless single-user server answers
    ``user_id: null`` (no sharing — nothing to filter), and a transient
    lookup failure must never break resume. Both fall back to ``None``,
    which the picker reads as "no owner filter". Reuses the same header
    chain the picker's own requests carry, so it authenticates
    identically.

    :param base_url: Remote server URL without a trailing slash.
    :param headers: Request headers (auth) shared with the picker.
    :returns: The caller's ``user_id``, or ``None`` when it can't be
        resolved (unauthenticated, non-200, non-JSON, or unreachable).
    """
    try:
        resp = httpx.get(f"{base_url}/v1/me", headers=headers, timeout=10.0)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    user_id = body.get("user_id")
    return user_id if isinstance(user_id, str) and user_id else None


def _dispatch_by_runtime(
    *,
    target: str,
    server: str | None,
) -> None:
    """
    Fetch *target*'s wrapper label and dispatch to the matching runtime.

    Terminal-native sessions route into their wrapper entry point
    carrying ``--server`` through. Non-wrapper
    conversations surface a clear ``ClickException`` pointing at
    the existing ``omnigent run --resume`` invocation — the
    agentless ``run --resume`` (drops the ``AGENT`` requirement
    via server-side agent lookup) is tracked separately and not in
    this PR's scope.

    :param target: Conversation id, e.g. ``"conv_abc123"``.
    :param server: Optional remote Omnigent server URL. ``None`` when
        the lookup should hit a freshly-started local server (the
        claude-native wrapper owns its own local server lifecycle).
    :raises click.ClickException: When *target* is not a valid
        conversation id, the conversation can't be resolved, can't be
        classified, or is not a terminal-native session.
    """
    from omnigent.db.db_models import InvalidUuidError, uuid_to_bytes

    # Paste punctuation (trailing period, wrapping quotes/backticks) is never
    # part of an id, so strip it. Only the local path binds the id to the sqlite
    # store's Uuid16 column, so it must be a real uuid — reject a malformed one
    # loudly rather than surfacing a raw StatementError. The remote server owns
    # its id space (a managed deployment keys sessions on non-uuid ids) and
    # validates the id itself, so forward it untouched, like the runner and SDK.
    stripped = target.strip(_PASTE_PUNCTUATION)
    if server is None:
        try:
            target = uuid_to_bytes(stripped).hex()
        except InvalidUuidError as exc:
            raise click.ClickException("Invalid session id.") from exc
    else:
        target = stripped

    if server is not None:
        wrapper = _read_wrapper_label_remote(server=server, conv_id=target)
        if _dispatch_wrapper(
            wrapper=wrapper,
            server=server.rstrip("/"),
            session_id=target,
        ):
            return
        raise click.ClickException(
            f"Conversation {target!r} is not a terminal-native session "
            f"(wrapper={wrapper!r}). To resume it, run "
            f"`{cli_invocation()} run --resume {target} <agent.yaml> --server "
            f"{server}`. The agentless form is tracked separately.",
        )

    from omnigent.factory.role_launch import role_requires_approval

    labels = _read_local_session_labels(conv_id=target)
    wrapper = labels.get(_WRAPPER_LABEL_KEY)
    if _dispatch_wrapper(
        wrapper=wrapper,
        server=None,
        session_id=target,
        # Only the daemon's runner starts a role's terminal, from its validated launch args.
        ensure_local_backend=role_requires_approval(labels),
    ):
        return
    raise click.ClickException(
        f"Conversation {target!r} is not a terminal-native session "
        f"(wrapper={wrapper!r}). To resume it, run "
        f"`{cli_invocation()} run --resume {target} <agent.yaml>`. "
        "The agentless form is tracked separately.",
    )


def _dispatch_wrapper(
    *,
    wrapper: str | None,
    server: str | None,
    session_id: str,
    ensure_local_backend: bool = False,
) -> bool:
    """
    Dispatch a terminal-native wrapper session.

    :param wrapper: Value from ``labels.omnigent.wrapper``.
    :param server: Omnigent server base URL without trailing slash, or
        ``None`` for the local persistent server path.
    :param session_id: Omnigent conversation id.
    :param ensure_local_backend: With no *server*, resume through the local host
        daemon's server, as ``omnigent <cli> --resume`` does.
    :returns: ``True`` when a wrapper handled the session.
    """
    native_agent = native_coding_agent_for_wrapper_label(wrapper)
    if native_agent is None:
        return False
    run_native = resolve_hook_for_key(native_agent.key, "run_native")
    if run_native is None:
        return False
    if ensure_local_backend:
        server = _local_backend_holding(session_id)
    elif server is not None:
        # The wrapper attaches through this machine's host daemon, which the
        # `claude` / `codex` commands start before launching; resume must too.
        from omnigent.cli import _ensure_backend

        server = _ensure_backend(server)
    run_native(server=server, session_id=session_id, extra_args=())
    return True


def _local_backend_holding(session_id: str) -> str:
    """
    Start or reuse the local host daemon's server, checking it holds *session_id*.

    The session was found in the local store's ``chat.db``, but the daemon's server
    runs on ``OMNIGENT_DATABASE_URI`` when it was started with one.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: The local server URL, e.g. ``"http://127.0.0.1:6767"``.
    :raises click.ClickException: When that server doesn't hold the session.
    """
    from omnigent.chat import _omnigent_persistent_dir
    from omnigent.cli import _ensure_backend

    db_path = _omnigent_persistent_dir() / "chat.db"
    server = _ensure_backend(None)
    _read_wrapper_label_remote(
        server=server,
        conv_id=session_id,
        not_found_hint=(
            f" It's in {db_path}, so that server runs on another database "
            "(OMNIGENT_DATABASE_URI). Run `omnigent server stop`, then resume again with "
            f"OMNIGENT_DATABASE_URI unset or set to sqlite:///{db_path}."
        ),
    )
    return server


def _read_local_session_labels(*, conv_id: str) -> dict[str, str]:
    """
    Read a conversation's labels from the local persistent store.

    :param conv_id: Local Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: The labels, e.g. ``{"omnigent.wrapper": "codex-native-ui"}``;
        empty when the conversation has none.
    :raises click.ClickException: If the conversation id is not found
        in the local persistent store.
    """
    from omnigent.chat import _omnigent_persistent_dir
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    db_path = _omnigent_persistent_dir() / "chat.db"
    store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
    conversation = store.get_conversation(conv_id)
    if conversation is None:
        raise click.ClickException(
            f"Conversation {conv_id!r} not found in the local persistent store. "
            "Pass --server if the conversation lives on a remote Omnigent server.",
        )
    labels = conversation.labels
    return labels if isinstance(labels, dict) else {}


def _read_wrapper_label_remote(
    *,
    server: str,
    conv_id: str,
    not_found_hint: str = "",
) -> str | None:
    """
    GET the conversation on *server* and return its wrapper label.

    Used on the remote-server path, and to check that the local daemon's
    server holds a local role session. Other local sessions leave the label
    check to :func:`run_claude_native`'s cold-resume branch (which already
    issues a GET and surfaces a clear error on mismatch), so duplicating it
    here would mean two GETs for the same resolution.

    :param server: Remote Omnigent server URL.
    :param conv_id: Omnigent conversation id.
    :param not_found_hint: Text appended to the not-found error, e.g. how to fix it.
    :returns: Wrapper label string, or ``None`` when no
        ``omnigent.wrapper`` label is present on the row.
    :raises click.ClickException: On 404 (conv not found), other
        non-200 status, or a non-JSON / non-object response body.
    """
    from omnigent.chat import _remote_headers

    base_url = server.rstrip("/")
    headers = _remote_headers(server_url=base_url, host_id=None)
    try:
        resp = httpx.get(
            f"{base_url}/v1/sessions/{conv_id}",
            headers=headers,
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        raise click.ClickException(
            f"Failed to reach {base_url!r}: {exc}",
        ) from exc
    if resp.status_code == 404:
        raise click.ClickException(
            f"Conversation {conv_id!r} not found on {base_url!r}.{not_found_hint}",
        )
    if resp.status_code != 200:
        raise click.ClickException(
            f"Failed to fetch conversation {conv_id!r} ({resp.status_code}): {resp.text[:400]}",
        )
    try:
        body = resp.json()
    except ValueError as exc:
        raise click.ClickException(
            f"Conversation fetch returned non-JSON body: {exc}",
        ) from exc
    if not isinstance(body, dict):
        raise click.ClickException("Conversation fetch returned a non-object body.")
    labels = body.get("labels")
    if not isinstance(labels, dict):
        return None
    value = labels.get(_WRAPPER_LABEL_KEY)
    return value if isinstance(value, str) else None
