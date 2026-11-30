"""Create a native ``/clear`` replacement session and tell the old one it moved.

Native ``/clear`` (Claude Code's hook, Codex's new app-server thread) rotates
the terminal onto a fresh Omnigent session. The replacement keeps the old
session's title and project; the old session never sees another turn, so its
viewers need an explicit notice and redirect.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import urllib.parse
from collections.abc import AsyncIterator, Mapping
from pathlib import Path

import httpx

from omnigent.entities.conversation import USER_SESSION_TITLE_MAX_CHARS

_logger = logging.getLogger(__name__)

_PROJECT_CREATE_FIELDS = ("project_id", "workspace", "git")

# The server refuses the redirect when it could not end the old session's loops,
# so a few tries ride out a brief storage failure there.
_REDIRECT_POST_ATTEMPTS = 3
_REDIRECT_RETRY_SECONDS = 1.0


def clear_replacement_create_body(
    old_session: Mapping[str, object],
    *,
    agent_id: str,
    labels: dict[str, str],
) -> dict[str, object]:
    """
    Build the ``POST /v1/sessions`` body for a native ``/clear`` replacement.

    ``/clear`` resets only the conversation, so the replacement inherits the
    old session's title and first-class project. Explicit ``workspace`` and
    ``git`` nulls stop project defaults from starting a new workspace or
    worktree for the terminal that is being transferred.

    :param old_session: ``GET /v1/sessions/{id}`` snapshot of the session
        being cleared, e.g. ``{"title": "Fix login", "project_id": "proj_1"}``.
    :param agent_id: Agent for the replacement, e.g. ``"agent_claude"``.
    :param labels: Labels for the replacement, including its bridge id.
    :returns: JSON body for the create request.
    """
    body: dict[str, object] = {"agent_id": agent_id, "labels": labels}
    title = old_session.get("title")
    if isinstance(title, str) and title:
        body["title"] = title[:USER_SESSION_TITLE_MAX_CHARS]
    project_id = old_session.get("project_id")
    if isinstance(project_id, str) and project_id:
        body |= {"project_id": project_id, "workspace": None, "git": None}
    return body


def unfiled_clear_replacement_body(
    create_body: Mapping[str, object],
    response: httpx.Response,
) -> dict[str, object] | None:
    """
    Return the create body without its project after a project 404.

    The server answers 404 when the project was deleted or belongs to another
    user (a guest on a shared host). ``/clear`` still needs a continuation
    session, so the caller retries it unfiled.

    :param create_body: Body from :func:`clear_replacement_create_body`.
    :param response: Response to the first create request.
    :returns: Body to retry without project fields, or ``None`` when the
        first response needs no retry.
    """
    if response.status_code != httpx.codes.NOT_FOUND or "project_id" not in create_body:
        return None
    _logger.warning(
        "Could not file /clear replacement session in project %s; creating it unfiled",
        create_body["project_id"],
    )
    return {key: value for key, value in create_body.items() if key not in _PROJECT_CREATE_FIELDS}


def supersession_notice_text(
    new_session_id: str,
    *,
    outcome: str = "This conversation was ended by `/clear`.",
    link_text: str = "the new chat",
) -> str:
    """
    Return the notice a superseded session keeps, linking to its successor.

    :param new_session_id: Conversation the work moved to, e.g. ``"conv_new"``.
    :param outcome: Sentence saying what happened to this conversation.
    :param link_text: Text of the link to the successor.
    :returns: Markdown notice text.
    """
    return (
        f"{outcome} Continue in [{link_text}](/c/{new_session_id}). "
        "You can also send a message here to resume this conversation."
    )


def _pending_handoff_path(bridge_dir: Path, source: str, target: str) -> Path:
    key = hashlib.sha256((source + "\0" + target).encode()).hexdigest()
    return bridge_dir / "pending-supersessions" / (key + ".json")


def queue_native_supersession(bridge_dir: Path, source: str, target: str) -> None:
    """Save the handoff before changing the local active-session mapping."""
    if source == target:
        return
    path = _pending_handoff_path(bridge_dir, source, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = output.name
            json.dump({"source": source, "target": target}, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


async def retry_pending_supersessions(client: httpx.AsyncClient, bridge_dir: Path) -> None:
    """Replay durable handoffs, including ones saved by an earlier bridge process."""
    for path in (bridge_dir / "pending-supersessions").glob("*.json"):
        try:
            handoff = json.loads(await asyncio.to_thread(path.read_text))
            source, target = handoff["source"], handoff["target"]
            response = await client.post(
                f"/v1/sessions/{urllib.parse.quote(source, safe='')}/events",
                json={
                    "type": "external_session_superseded",
                    "data": {"target_conversation_id": target},
                },
            )
            if response.status_code != 404:
                response.raise_for_status()
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except FileNotFoundError:
            continue
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
            _logger.warning("Native handoff %s awaits retry", path.name, exc_info=True)


@contextlib.asynccontextmanager
async def retry_native_supersessions(
    client: httpx.AsyncClient, bridge_dir: Path
) -> AsyncIterator[None]:
    async def run() -> None:
        while True:
            await retry_pending_supersessions(client, bridge_dir)
            await asyncio.sleep(5)

    task = asyncio.create_task(run(), name="native-supersession-recovery")
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def post_clear_supersession(
    client: httpx.AsyncClient,
    *,
    old_session_id: str,
    new_session_id: str,
    agent_name: str,
    bridge_dir: Path | None = None,
) -> None:
    """
    Notify the superseded session that a ``/clear`` rotated it away.

    Posts three best-effort events to the OLD conversation, in order:

    1. An ``external_session_status: idle`` so the old conversation's
       "Working…" spinner stops — its terminal moved to the new session,
       so it will never receive the turn-end edge that would normally
       clear it.
    2. A persisted assistant ``message`` item linking to the new
       conversation, so a later reload of the cleared conversation
       explains what happened and offers the continuation link. This is
       the durable record — it survives reconnects.
    3. A transient ``external_session_superseded`` event the server
       republishes as ``session.superseded``, so a client *actively*
       viewing the old conversation auto-redirects to the new one. It
       also ends the old session's ``/loop`` timers, so a server error
       (a 5xx reply) is retried up to ``_REDIRECT_POST_ATTEMPTS`` times.

    Each failure is logged and swallowed: the rotation has already
    completed and reset forwarder state, and a notification error must
    not disrupt the poll loop or stop the new session from forwarding.

    :param client: Omnigent HTTP client (``base_url`` = AP server).
    :param old_session_id: Superseded conversation id, e.g. ``"conv_old"``.
    :param new_session_id: Rotated-to conversation id, e.g. ``"conv_new"``.
    :param agent_name: Agent name to stamp on the notice message — an
        assistant ``message`` item requires one.
    :returns: None.
    """
    if old_session_id == new_session_id:
        # Defensive: never address the notice/redirect at the live session.
        # The caller resolves the old id from the pre-rotation forwarder
        # state, but if that ever collapses to the new id, posting here
        # would dump the "you were cleared" banner onto the active chat.
        return
    if bridge_dir is not None:
        await asyncio.to_thread(
            queue_native_supersession, bridge_dir, old_session_id, new_session_id
        )
    events_path = f"/v1/sessions/{urllib.parse.quote(old_session_id, safe='')}/events"
    try:
        status_resp = await client.post(
            events_path,
            json={
                "type": "external_session_status",
                "data": {"status": "idle"},
            },
        )
        status_resp.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "Failed to post /clear supersession idle status; old_session=%s new_session=%s",
            old_session_id,
            new_session_id,
            exc_info=True,
            extra={"session_id": old_session_id},
        )
    notice = supersession_notice_text(new_session_id)
    try:
        item_resp = await client.post(
            events_path,
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {
                        "role": "assistant",
                        "agent": agent_name,
                        "content": [{"type": "output_text", "text": notice}],
                    },
                },
            },
        )
        item_resp.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "Failed to post /clear supersession notice; old_session=%s new_session=%s",
            old_session_id,
            new_session_id,
            exc_info=True,
            extra={"session_id": old_session_id},
        )
    for attempt in range(1, _REDIRECT_POST_ATTEMPTS + 1):
        try:
            event_resp = await client.post(
                events_path,
                json={
                    "type": "external_session_superseded",
                    "data": {"target_conversation_id": new_session_id},
                },
            )
            event_resp.raise_for_status()
            if bridge_dir is not None:
                await asyncio.to_thread(
                    _pending_handoff_path(bridge_dir, old_session_id, new_session_id).unlink,
                    missing_ok=True,
                )
            return
        except httpx.HTTPError as exc:
            _logger.warning(
                "Failed to post /clear supersession redirect event; old_session=%s new_session=%s",
                old_session_id,
                new_session_id,
                exc_info=True,
                extra={"session_id": old_session_id},
            )
            # Only a server error may clear up: a refusal won't, and an unreachable
            # server would hold the bridge's poll loop for a timeout on every try.
            server_error = (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
            )
            if not server_error or attempt == _REDIRECT_POST_ATTEMPTS:
                return
        await asyncio.sleep(_REDIRECT_RETRY_SECONDS)
