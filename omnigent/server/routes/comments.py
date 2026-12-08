"""Routes for per-session review comments.

Comments can be sent to the agent as a formatted message via the
``/comments/send`` endpoint.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, field_validator, model_validator

from omnigent.db.enum_codecs import COMMENT_STATUS
from omnigent.entities import Comment
from omnigent.entities.comment import CommentReply, PullRequestCommentAnchor
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import (
    attribution_user,
    get_user_id,
    require_access,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.stores import ConversationStore
from omnigent.stores.comment_store import (
    AGENT_COMMENT_REPLY_WINDOW,
    MAX_COMMENT_PAGE_SIZE,
    CommentReplyLimitError,
    CommentStore,
    serialize_comment_anchor,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import normalize_uuid

COMMENT_THREAD_FENCE = "```omnigent-comment-thread"
_MESSAGE_HEADER = "Please address the following review comments."


def _reply_instruction(comment_id: str) -> str:
    return (
        "If reply_to_comment is available, answer in-thread with "
        f"reply_to_comment(comment_id={comment_id!r}, body=...)."
    )


def _format_message(
    comments: list[Comment],
    replies: dict[str, list[CommentReply]] | None = None,
) -> str:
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

    lines = [_MESSAGE_HEADER]
    for path in sorted(by_path):
        lines.append("")
        lines.append(f"File: {path}")
        for c in sorted(by_path[path], key=lambda c: c.start_index):
            anchor = f'"{c.anchor_content.strip()}" ' if c.anchor_content else ""
            lines.append(f"• {anchor}(offset {c.start_index}–{c.end_index}): {c.body}")
            thread = (replies or {}).get(c.id, [])
            if thread:
                lines.append(f"  {_reply_instruction(c.id)}")
                omitted = c.reply_count - len(thread)
                if omitted > 0:
                    # list_comments returns this same window, so no tool reaches older replies.
                    lines.append(
                        f"  ({omitted} earlier replies omitted; only the latest "
                        f"{len(thread)} are available)"
                    )
                for reply in thread:
                    label = "Agent" if reply.author_kind == "agent" else "User"
                    if reply.created_by is not None:
                        label += f" ({reply.created_by})"
                    reply_lines = reply.body.splitlines()
                    lines.append(f"  {label}: {reply_lines[0]}")
                    lines.extend(f"    {line}" for line in reply_lines[1:])

    return "\n".join(lines)


def _format_cards(
    comments: list[Comment],
    replies: dict[str, list[CommentReply]],
) -> str:
    """Format each comment and its recent thread as one fenced JSON card.

    JSON escapes newlines, so no line inside a fence can start a closing fence.
    """
    cards = [_MESSAGE_HEADER]
    for comment in sorted(comments, key=lambda c: (c.path, c.start_index)):
        thread = replies.get(comment.id, [])
        card = {
            "v": 1,
            "comment": {
                "id": comment.id,
                "path": comment.path,
                "anchor_content": comment.anchor_content,
                "start_index": comment.start_index,
                "end_index": comment.end_index,
                "body": comment.body,
                "created_by": comment.created_by,
                "status": comment.status,
            },
            "replies": [
                {
                    "author_kind": reply.author_kind,
                    "created_by": reply.created_by,
                    "created_at": reply.created_at,
                    "body": reply.body,
                }
                for reply in thread
            ],
            "omitted": max(comment.reply_count - len(thread), 0),
            "instruction": _reply_instruction(comment.id),
        }
        # Keep quoted attachment markers out of the chat's mention rewriting.
        encoded = json.dumps(card, ensure_ascii=False, indent=2).replace(
            "[Attached", "\\u005bAttached"
        )
        cards.append(f"{COMMENT_THREAD_FENCE}\n{encoded}\n```")
    return "\n\n".join(cards)


# ── Request models ─────────────────────────────────────────────────────────────


class CommentPage(BaseModel):
    """A bounded comment page; filtered pages can be empty and still have a cursor."""

    comments: list[Comment]
    next_cursor: str | None


class ReplyCursor(BaseModel):
    """Exclusive keyset position, in epoch microseconds and reply ID."""

    created_at: int
    id: str


class CommentReplyPage(BaseModel):
    """Reply page in the requested order."""

    replies: list[CommentReply]
    next_cursor: ReplyCursor | None


class AddCommentReplyRequest(BaseModel):
    """A reply's plaintext body, validated by the store's byte bounds."""

    body: str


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
    :param mark_addressed: Whether sending marks each comment addressed.
    :param format: ``"text"`` for grouped bullets, or ``"cards"`` for one
        ``omnigent-comment-thread`` fenced JSON block per comment.
    """

    comment_ids: list[str]
    instruction: str | None = None
    # False leaves each comment's status unchanged, e.g. to keep it open.
    mark_addressed: bool = True
    # "cards" fences each comment thread as JSON for rich rendering.
    format: Literal["text", "cards"] = "text"


def comment_replies_enabled(request: Request) -> bool:
    """Whether this deployment enables comment threads (``OMNIGENT_FEATURES``)."""
    return request.app.state.feature_flags.enabled(Feature.COMMENT_REPLIES)


def _require_comment_replies(request: Request) -> None:
    if not comment_replies_enabled(request):
        raise OmnigentError(
            "Comment replies are not enabled on this server", code=ErrorCode.NOT_FOUND
        )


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
    read endpoints require ``LEVEL_READ``, mutating endpoints require
    ``LEVEL_EDIT``.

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

    async def _require_comment_author(
        user_id: str | None, comment_id: str, session_id: str
    ) -> None:
        """Enforce that the caller authored the comment they are mutating.

        Used to gate the author-only operations — editing a comment's
        ``body`` and deleting a comment — on top of the session-level
        ``LEVEL_EDIT`` gate, which callers MUST run first. A session
        collaborator with edit access can still mark *anyone's* comment
        addressed (a shared review-workflow action), but cannot rewrite or
        delete another user's comment.

        Comments with no recorded author (``created_by is None`` — legacy
        comments created before per-user attribution, or single-user mode)
        remain editable/deletable by any editor, since there is no author to
        protect. This helper is only invoked when permission enforcement is
        active (``permission_store`` set), so single-user mode never reaches
        it regardless.

        The synchronous store read is dispatched to a worker thread to keep
        the event loop unblocked, matching :func:`require_access`.

        :param user_id: The authenticated caller, e.g. ``"bob@example.com"``.
        :param comment_id: The comment being mutated, e.g. ``"a1b2c3d4-..."``.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :raises OmnigentError: 404 if the comment is not found in this
            session; 403 if the caller is not the comment's author.
        """
        comment = await asyncio.to_thread(store.get, comment_id, session_id)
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

        Requires ``LEVEL_EDIT`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param body: Comment payload including path, body text, and the
            two range fields (start_index, end_index).
        :returns: The created comment as a serialized dict.
        :raises OmnigentError: 401/403/404 if the user lacks edit permission.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        comment = store.add(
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
            # author-only server gate (``_require_comment_author``) and the
            # client's Edit/Delete affordances key off ``created_by is None``.
            created_by=attribution_user(user_id),
        )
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
        comments = store.list_for_conversation(session_id, path=path)
        return [asdict(c) for c in comments if c.anchor_metadata is None]

    @router.patch("/sessions/{session_id}/comments/{comment_id}")
    async def update_comment(
        request: Request,
        session_id: str,
        comment_id: str,
        body: UpdateCommentRequest,
    ) -> dict[str, Any]:
        """Update a comment's status and/or body text.

        Requires ``LEVEL_EDIT`` on the session in multi-user mode.
        Editing the ``body`` additionally requires the caller to be the
        comment's author: rewriting another user's comment is forbidden,
        while changing only the ``status`` (e.g. marking it ``"addressed"``)
        stays open to any editor as a shared review-workflow action.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param comment_id: The comment to update, e.g. ``"a1b2c3d4-..."``.
        :param body: Fields to update; ``None`` fields are left unchanged.
        :returns: The updated serialized comment.
        :raises OmnigentError: 401/403/404 if the user lacks edit permission,
             403 if a body edit is attempted on another user's comment,
            or 404 if the comment is not found.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        if permission_store is not None:
            # Rewriting comment text is author-only; a status-only change is a
            # shared review-workflow action that any editor (and the agent's
            # update_comment tool) may perform.
            if body.body is not None:
                await _require_comment_author(user_id, comment_id, session_id)
        # Validate the status only after existence/ownership checks, so a
        # request targeting a comment the caller can't see still returns 404
        # (not a 400 that would leak the comment's existence). The check keeps
        # an unknown status out of the store, where the enum codec would raise
        # into an opaque 500; the column is a closed enum (draft/addressed).
        if body.status is not None and body.status not in COMMENT_STATUS:
            if store.get(comment_id, session_id) is None:
                raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
            raise OmnigentError(
                f"invalid status {body.status!r}; must be one of {sorted(COMMENT_STATUS)}",
                code=ErrorCode.INVALID_INPUT,
            )
        comment = store.update_comment(comment_id, session_id, status=body.status, body=body.body)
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

        Requires ``LEVEL_EDIT`` on the session in multi-user mode, and
        additionally that the caller is the comment's author — one
        collaborator may not delete another user's comment.

        :param request: The incoming request, used to extract the user identity.
        :param session_id: The owning session, e.g. ``"conv_abc123"``.
        :param comment_id: The comment to delete, e.g. ``"a1b2c3d4-..."``.
        :returns: ``{"deleted": true}``.
        :raises OmnigentError: 401/403/404 if the user lacks edit permission,
            403 if the caller is not the comment's author, or 404 if the
            comment is not found or does not belong to this session.
        """
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        if permission_store is not None:
            await _require_comment_author(user_id, comment_id, session_id)
        deleted = await asyncio.to_thread(store.delete, comment_id, session_id)
        if deleted is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return {"deleted": True}

    async def _require_parent(comment_id: str, session_id: str) -> None:
        """Keep unknown and cross-session thread lookups indistinguishable."""
        if await asyncio.to_thread(store.get, comment_id, session_id) is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)

    @router.get("/sessions/{session_id}/comments/{comment_id}/replies")
    async def list_comment_replies(
        request: Request,
        session_id: str,
        comment_id: str,
        after_created_at: int | None = Query(None, ge=0),
        after_id: str | None = Query(None, pattern=r"^[0-9a-f]{32}$"),
        limit: int = Query(50, ge=1, le=100),
        order: Literal["asc", "desc"] = Query("asc"),
    ) -> CommentReplyPage:
        """Read a thread page (oldest-first by default) with LEVEL_READ access."""
        _require_comment_replies(request)
        await _require_session_access(get_user_id(request, auth_provider), session_id, LEVEL_READ)
        await _require_parent(comment_id, session_id)
        try:
            replies, cursor = await asyncio.to_thread(
                store.list_replies,
                comment_id,
                session_id,
                limit=limit,
                after_created_at=after_created_at,
                after_id=after_id,
                order=order,
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return CommentReplyPage(
            replies=replies,
            next_cursor=ReplyCursor(created_at=cursor[0], id=cursor[1]) if cursor else None,
        )

    async def _append_reply(
        user_id: str | None,
        session_id: str,
        comment_id: str,
        body: AddCommentReplyRequest,
        *,
        agent: bool = False,
    ) -> CommentReply:
        """Append after the caller has authorized its writer transport."""
        try:
            reply = await asyncio.to_thread(
                store.add_reply,
                comment_id,
                session_id,
                body.body,
                author_kind="agent" if agent else "user",
                created_by=None if agent else attribution_user(user_id),
            )
        except CommentReplyLimitError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if reply is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return reply

    @router.post("/sessions/{session_id}/comments/{comment_id}/replies")
    async def add_comment_reply(
        request: Request,
        session_id: str,
        comment_id: str,
        body: AddCommentReplyRequest,
    ) -> CommentReply:
        """Append a user reply with LEVEL_EDIT access; a full thread returns 409."""
        _require_comment_replies(request)
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        return await _append_reply(user_id, session_id, comment_id, body)

    @router.post("/sessions/{session_id}/comments/{comment_id}/replies/agent")
    async def add_agent_comment_reply(
        request: Request,
        session_id: str,
        comment_id: str,
        body: AddCommentReplyRequest,
    ) -> CommentReply:
        """Runner tool transport: require a verified runner bound to this session.

        Runner callbacks carry their human owner's credentials and a tunnel token
        whose bound runner must be the source session's runner.
        Any editor may delete these unattributed replies, matching comments.
        """
        _require_comment_replies(request)
        if conversation_store is None:
            raise OmnigentError("Agent replies require a source session", code=ErrorCode.FORBIDDEN)
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        source = await asyncio.to_thread(
            require_agent_origin,
            request,
            action="Agent replies",
            owner=user_id or "local",
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            require_runner_binding=True,
        )
        if source != (normalize_uuid(session_id) or session_id):
            raise OmnigentError(
                "Agents may reply only in their source session", code=ErrorCode.FORBIDDEN
            )
        return await _append_reply(user_id, session_id, comment_id, body, agent=True)

    @router.delete("/sessions/{session_id}/comments/{comment_id}/replies/{reply_id}")
    async def delete_comment_reply(
        request: Request,
        session_id: str,
        comment_id: str,
        reply_id: str,
    ) -> dict[str, bool]:
        """Delete one's reply with LEVEL_EDIT; unattributed replies allow any editor.

        This mirrors comment deletion, including agent replies with created_by=None.
        """
        _require_comment_replies(request)
        user_id = get_user_id(request, auth_provider)
        await _require_session_access(user_id, session_id, LEVEL_EDIT)
        await _require_parent(comment_id, session_id)
        reply = await asyncio.to_thread(store.get_reply, comment_id, session_id, reply_id)
        if reply is None:
            raise OmnigentError("Reply not found", code=ErrorCode.NOT_FOUND)
        if (
            permission_store is not None
            and reply.created_by is not None
            and reply.created_by != user_id
        ):
            raise OmnigentError(
                "Only the reply author can delete this reply", code=ErrorCode.FORBIDDEN
            )
        if not await asyncio.to_thread(store.delete_reply, comment_id, session_id, reply_id):
            raise OmnigentError("Reply not found", code=ErrorCode.NOT_FOUND)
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
        # Without threads, send keeps its original contract: text, marked addressed.
        replies_on = comment_replies_enabled(request)
        mark_addressed = body.mark_addressed or not replies_on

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
            if mark_addressed:
                for comment in fetched:
                    store.update_comment(comment.id, session_id, status="addressed")
            return fetched

        to_send = await asyncio.to_thread(_fetch_and_mark)

        threads = await asyncio.to_thread(
            lambda: {
                comment.id: store.recent_replies(
                    comment.id, session_id, limit=AGENT_COMMENT_REPLY_WINDOW
                )
                for comment in to_send
                if replies_on and comment.reply_count > 0
            }
        )
        formatted = (
            _format_cards(to_send, threads)
            if replies_on and body.format == "cards"
            else _format_message(to_send, threads)
        )
        return {
            "formatted_message": formatted,
            "sent_comment_ids": [c.id for c in to_send],
        }

    return router
