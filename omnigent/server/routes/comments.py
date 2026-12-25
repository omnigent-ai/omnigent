"""Routes for per-session review comments.

Comments can be sent to the agent as a formatted message via the
``/comments/send`` endpoint.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator, model_validator

from omnigent.db.enum_codecs import COMMENT_STATUS
from omnigent.entities import Comment
from omnigent.entities.comment import PullRequestCommentAnchor
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server import activity_reporting
from omnigent.server.auth import LEVEL_COMMENT, LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import (
    _require_persisted_session_id,
    attribution_user,
    get_user_id,
    require_access,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.server.scheduled import session_triggers
from omnigent.stores import ConversationStore
from omnigent.stores.comment_store import (
    MAX_COMMENT_PAGE_SIZE,
    CommentStore,
    serialize_comment_anchor,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid


def _format_message(comments: list[Comment]) -> str:
    """Format a list of comments into a human-readable message for the agent.

    Groups comments by file path (alphabetical) and sorts within each group
    by ``start_index`` ascending. Each bullet shows the anchor_content
    snippet when available plus the character range (start–end), so the
    agent can locate the relevant section without needing pre-computed line
    numbers.

    :param comments: The comments to format.
    :returns: A multi-line string suitable for posting to the agent.
    """
    by_path: dict[str, list[Comment]] = {}
    for c in comments:
        by_path.setdefault(c.path, []).append(c)

    lines = ["Please address the following review comments."]
    for path in sorted(by_path):
        lines.append("")
        lines.append(f"File: {path}")
        for c in sorted(by_path[path], key=lambda c: c.start_index):
            anchor = f'"{c.anchor_content.strip()}" ' if c.anchor_content else ""
            lines.append(f"• {anchor}(offset {c.start_index}–{c.end_index}): {c.body}")

    return "\n".join(lines)


# ── Request models ─────────────────────────────────────────────────────────────


class CommentPage(BaseModel):
    """A bounded comment page; filtered pages can be empty and still have a cursor."""

    comments: list[Comment]
    next_cursor: str | None


class AddCommentRequest(BaseModel):
    """Request body for ``POST /sessions/{id}/comments``.

    :param path: File path relative to workspace root,
        e.g. ``"src/App.tsx"``.
    :param body: The comment text.
    :param start_index: 0-based absolute character offset (inclusive)
        within the file where the anchor range begins.
    :param end_index: 0-based absolute character offset (exclusive)
        within the file where the anchor range ends.
    :param anchor_content: Plain-text snapshot of the selected range, used
        to re-anchor the comment after file edits. ``None`` if not provided.
    """

    path: str
    body: str
    start_index: int
    end_index: int
    anchor_content: str | None = None
    anchor_metadata: PullRequestCommentAnchor | None = None

    @field_validator("anchor_metadata")
    @classmethod
    def _validate_anchor_storage_size(
        cls, anchor: PullRequestCommentAnchor | None
    ) -> PullRequestCommentAnchor | None:
        """Reject anchors that cannot fit the persisted column with a validation error."""
        serialize_comment_anchor(anchor)
        return anchor

    @model_validator(mode="after")
    def _validate_range(self) -> AddCommentRequest:
        """Reject semantically invalid range field combinations.

        :returns: The validated request unchanged.
        :raises ValueError: If any range field is out of bounds or inconsistent.
        """
        if self.start_index < 0:
            raise ValueError("start_index must be >= 0")
        if self.end_index < self.start_index:
            raise ValueError("end_index must be >= start_index")
        return self


class UpdateCommentRequest(BaseModel):
    """Request body for ``PATCH /sessions/{id}/comments/{comment_id}``.

    :param status: New status, e.g. ``"addressed"``. ``None`` leaves
        it unchanged.
    :param body: New comment body. ``None`` leaves it unchanged.
    """

    status: str | None = None
    body: str | None = None


class SendCommentsRequest(BaseModel):
    """Request body for ``POST .../comments/send``.

    :param comment_ids: IDs of comments to send.
    :param instruction: Optional custom instruction prefix; defaults
        to the standard "Please address the following file review
        comments." header.
    """

    comment_ids: list[str]
    instruction: str | None = None


# ── Router factory ─────────────────────────────────────────────────────────────


def create_comments_router(
    store: CommentStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
) -> APIRouter:
    """Build the comments router.

    All routes are scoped to ``/sessions/{session_id}/comments``.

    When both ``permission_store`` and ``conversation_store`` are provided
    (multi-user mode), every handler enforces session-level access:
    read endpoints require ``LEVEL_READ``; writing, editing, and deleting
    your own comments require ``LEVEL_COMMENT``; changing a comment's status
    and sending comments to the agent require ``LEVEL_EDIT``.

    :param store: The shared :class:`CommentStore` instance.
    :param auth_provider: Auth provider used to identify the requesting
        user. ``None`` in single-user mode (no attribution stored).
    :param permission_store: Permission store used to check session-level
        access grants. ``None`` disables permission enforcement.
    :param conversation_store: Conversation store used by the permission
        checker for sub-agent session delegation. Must be provided when
        ``permission_store`` is not ``None``.
    :returns: A configured :class:`APIRouter`.
    :raises ValueError: If ``permission_store`` is provided without
        ``conversation_store``.
    """
    if permission_store is not None and conversation_store is None:
        raise ValueError("conversation_store is required when permission_store is provided")
    router = APIRouter()

    async def _require_session_access(user_id: str | None, session_id: str, level: int) -> None:
        """Require access and a real session before comment store mutations.

        :param user_id: The authenticated caller, or the single-user sentinel.
        :param session_id: The session to check, e.g. ``"conv_abc123"``.
        :param level: Required permission level for auth-enabled servers.
        :raises OmnigentError: 404 when the session does not exist, or the
            auth helper's 401/403/404 when permission enforcement is active.
        """
        if permission_store is not None:
            assert conversation_store is not None
            await require_access(user_id, session_id, level, permission_store, conversation_store)
        if conversation_store is not None:
            conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conversation is None:
                raise session_not_found()

    async def _require_comment_author_access(
        user_id: str | None, session_id: str, comment_id: str, level: int
    ) -> None:
        """Authorize an author-only comment mutation with one session-access check.

        Gates the author-only operations, editing a comment's ``body`` and
        deleting a comment. A session collaborator with edit access can still
        mark *anyone's* comment addressed (a shared review-workflow action), but
        cannot rewrite or delete another user's comment.

        Comments with no recorded author (``created_by is None``: legacy
        comments created before per-user attribution, or single-user mode)
        remain editable/deletable by any editor, since there is no author to
        protect, but not by a comment-only collaborator. The session is
        checked once, at ``LEVEL_EDIT`` for an unattributed comment and at
        *level* otherwise, and nothing about the comment is reported before
        that check passes. This helper is only invoked when permission
        enforcement is active (``permission_store`` set), so single-user mode
        never reaches it.

        The synchronous store read is dispatched to a worker thread to keep
        the event loop unblocked, matching :func:`require_access`.

        :param user_id: The authenticated caller, e.g. ``"bob@example.com"``.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param comment_id: The comment being mutated, e.g. ``"a1b2c3d4-..."``.
        :param level: The level the operation needs on an attributed comment,
            e.g. ``LEVEL_COMMENT``.
        :raises OmnigentError: the auth helper's 401/403/404 if the caller lacks
            the level the comment needs; 404 if the comment is not found in this
            session; 403 if the caller is not the comment's author.
        """
        # Provisional new-chat ids stay out of the comment store, as out of the others.
        _require_persisted_session_id(session_id)
        # A comment's keys are uuids. A read by an id that isn't one would fail ahead
        # of the access check, which answers it as it does any missing comment.
        ids_are_uuids = parse_uuid(session_id) is not None and parse_uuid(comment_id) is not None
        comment = (
            await asyncio.to_thread(store.get, comment_id, session_id) if ids_are_uuids else None
        )
        unattributed = comment is not None and comment.created_by is None
        await _require_session_access(user_id, session_id, LEVEL_EDIT if unattributed else level)
        if not ids_are_uuids:
            # The answer the store's uuid bind gives such an id.
            raise OmnigentError("Not found.", code=ErrorCode.NOT_FOUND)
        if comment is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        if comment.created_by is not None and comment.created_by != user_id:
            raise OmnigentError(
                "Only the comment author can edit or delete this comment",
                code=ErrorCode.FORBIDDEN,
            )

    @router.post("/sessions/{session_id}/comments")
    async def add_comment(
        request: Request,
        session_id: str,
        body: AddCommentRequest,
    ) -> dict[str, Any]:
        """Create a new review comment.

        Requires ``LEVEL_COMMENT`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param body: Comment payload including path, body text, and the
            two range fields (start_index, end_index).
        :returns: The created comment as a serialized dict.
        :raises OmnigentError: 401/403/404 if the user lacks comment permission.
        """
        with activity_reporting.activity_report(
            "comment.created",
            session_id=session_id,
            http_status=200,
            request=request,
            body=body,
        ) as report:
            user_id = get_user_id(request, auth_provider)
            report.actor_id = user_id
            await _require_session_access(user_id, session_id, LEVEL_COMMENT)
            # Store writes run in a worker thread so a slow database doesn't stall the
            # event loop. Joined: a cancelled request still waits for its write to land.
            comment = await to_thread_joined(
                store.add,
                conversation_id=session_id,
                path=body.path,
                body=body.body,
                start_index=body.start_index,
                end_index=body.end_index,
                anchor_content=body.anchor_content,
                anchor_metadata=body.anchor_metadata,
                # Map the single-user "local" sentinel to None (matching the
                # sessions/messages write paths) so single-user comments record
                # no author and stay editable/deletable by any editor — both the
                # author-only server gate (``_require_comment_author_access``) and the
                # client's Edit/Delete affordances key off ``created_by is None``.
                created_by=attribution_user(user_id),
            )
            report.result = comment
            session_triggers.notify("comment.created", session_id, occurrence=comment.id)
            return asdict(comment)

    @router.get("/sessions/{session_id}/comments")
    async def list_comments(
        request: Request,
        session_id: str,
        path: str | None = None,
        include_pr_comments: bool = False,
        limit: int = Query(MAX_COMMENT_PAGE_SIZE, ge=1, le=MAX_COMMENT_PAGE_SIZE),
        after: str | None = Query(None, pattern=r"^[0-9a-f]{32}$"),
    ) -> list[dict[str, Any]] | CommentPage:
        """List comments for a session, optionally filtered by file.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The session to query, e.g. ``"conv_abc123"``.
        :param path: When provided, only return comments for this file,
            e.g. ``"src/App.tsx"``.
        :param include_pr_comments: Opt in to bounded pages including PR anchors.
            Legacy callers receive the Files-only array.
        :param limit: Maximum rows examined per page, plus one continuation row.
        :param after: Exclusive comment ID from the previous page's next_cursor.
        :returns: A Files-only array, or a page in ID order when opted in.
            Path filtering happens after paging; follow next_cursor even when
            comments is empty. Pagination parameters apply only to this mode.
        :raises OmnigentError: 401/403/404 if the user lacks read permission.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_READ)
        if include_pr_comments:
            comments, next_cursor = await asyncio.to_thread(
                store.list_page, session_id, limit=limit, after_id=after
            )
            return CommentPage(
                comments=[c for c in comments if path is None or c.path == path],
                next_cursor=next_cursor,
            )
        comments = await asyncio.to_thread(store.list_for_conversation, session_id, path=path)
        return [asdict(c) for c in comments if c.anchor_metadata is None]

    @router.patch("/sessions/{session_id}/comments/{comment_id}")
    async def update_comment(
        request: Request,
        session_id: str,
        comment_id: str,
        body: UpdateCommentRequest,
    ) -> dict[str, Any]:
        """Update a comment's status and/or body text.

        Editing the ``body`` requires ``LEVEL_COMMENT`` on the session in
        multi-user mode and that the caller is the comment's author:
        rewriting another user's comment is forbidden. Changing the
        ``status`` (e.g. marking it ``"addressed"``) requires ``LEVEL_EDIT``
        and stays open to any editor as a shared review-workflow action.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param comment_id: The comment to update, e.g. ``"a1b2c3d4-..."``.
        :param body: Fields to update; ``None`` fields are left unchanged.
        :returns: The updated serialized comment.
        :raises OmnigentError: 401/403/404 if the user lacks the required
            permission, 403 if a body edit is attempted on another user's
            comment, or 404 if the comment is not found.
        """
        user_id = get_user_id(request, auth_provider)
        # Only a body-only edit is a commenter action. An empty update stays an
        # editor action, which succeeds as a no-op.
        body_only = body.body is not None and body.status is None
        level = LEVEL_COMMENT if body_only else LEVEL_EDIT
        if permission_store is not None and body.body is not None:
            # Rewriting comment text is author-only; a status-only change is a
            # shared review-workflow action that any editor (and the agent's
            # update_comment tool) may perform.
            await _require_comment_author_access(user_id, session_id, comment_id, level)
        else:
            await _require_session_access(user_id, session_id, level)
        # Validate the status only after existence/ownership checks, so a
        # request targeting a comment the caller can't see still returns 404
        # (not a 400 that would leak the comment's existence). The check keeps
        # an unknown status out of the store, where the enum codec would raise
        # into an opaque 500; the column is a closed enum (draft/addressed).
        if body.status is not None and body.status not in COMMENT_STATUS:
            if await asyncio.to_thread(store.get, comment_id, session_id) is None:
                raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
            raise OmnigentError(
                f"invalid status {body.status!r}; must be one of {sorted(COMMENT_STATUS)}",
                code=ErrorCode.INVALID_INPUT,
            )
        comment = await to_thread_joined(
            store.update_comment, comment_id, session_id, status=body.status, body=body.body
        )
        if comment is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return asdict(comment)

    @router.delete("/sessions/{session_id}/comments/{comment_id}")
    async def delete_comment(
        request: Request,
        session_id: str,
        comment_id: str,
    ) -> dict[str, Any]:
        """Delete a comment.

        Requires ``LEVEL_COMMENT`` on the session in multi-user mode, and
        additionally that the caller is the comment's author — one
        collaborator may not delete another user's comment.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param comment_id: The comment to delete, e.g. ``"a1b2c3d4-..."``.
        :returns: ``{"deleted": true}``.
        :raises OmnigentError: 401/403/404 if the user lacks comment permission,
            403 if the caller is not the comment's author, or 404 if the
            comment is not found or does not belong to this session.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await _require_comment_author_access(user_id, session_id, comment_id, LEVEL_COMMENT)
        else:
            await _require_session_access(user_id, session_id, LEVEL_COMMENT)
        deleted = await to_thread_joined(store.delete, comment_id, session_id)
        if deleted is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return {"deleted": True}

    @router.post("/sessions/{session_id}/comments/send")
    async def send_to_agent(
        request: Request,
        session_id: str,
        body: SendCommentsRequest,
    ) -> dict[str, Any]:
        """Mark Files comments addressed and format them into an agent message.

        Fetches each requested comment, marks it ``addressed``,
        and formats the full set into a grouped, sorted message string
        suitable for pasting into the chat composer.

        Requires ``LEVEL_EDIT`` on the session in multi-user mode because
        it transitions comment status from ``draft`` to ``addressed``.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param body: List of comment IDs to send, with an optional
            custom instruction prefix.
        :returns: ``{"formatted_message": str, "sent_comment_ids": list[str]}``.
        :raises OmnigentError: 401/403/404 if the user lacks edit permission,
            or 404 if any requested comment is not found or does not belong to
            this session; 400 if a requested comment belongs to a PR review.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)

        # Fetch + mark-addressed for every requested comment runs N sync
        # DB gets + N sync updates. Do the whole batch in one worker-thread
        # hop so it never blocks the single-worker event loop (and can't
        # serialize concurrent requests behind it).
        def _fetch_and_mark() -> list[Comment]:
            """Resolve every comment id, then mark each addressed."""
            fetched: list[Comment] = []
            for cid in body.comment_ids:
                comment = store.get(cid, session_id)
                if comment is None:
                    raise OmnigentError(f"Comment not found: {cid}", code=ErrorCode.NOT_FOUND)
                if comment.anchor_metadata is not None:
                    raise OmnigentError(
                        "PR review comments must be sent through the chat composer",
                        code=ErrorCode.INVALID_INPUT,
                    )
                fetched.append(comment)
            for comment in fetched:
                store.update_comment(comment.id, session_id, status="addressed")
            return fetched

        to_send = await asyncio.to_thread(_fetch_and_mark)

        formatted = _format_message(to_send)
        return {
            "formatted_message": formatted,
            "sent_comment_ids": [c.id for c in to_send],
        }

    return router
