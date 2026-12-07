"""Comment entity: a single per-review comment."""

from __future__ import annotations

import dataclasses
from typing import Literal

# Replies an agent sees per thread; shared by the server and DB-free runner code.
AGENT_COMMENT_REPLY_WINDOW = 20

COMMENT_ANCHOR_MAX_STORED_BYTES = 1_024
CommentReplyAuthorKind = Literal["user", "agent"]


@dataclasses.dataclass(frozen=True)
class PullRequestCommentAnchor:
    """Immutable PR coordinates for a session-only review comment."""

    pr_url: str
    side: str
    line: int
    start_line: int | None
    head_sha: str
    base_sha: str

    def __post_init__(self) -> None:
        """Validate coordinates and bound persisted metadata."""
        if self.side not in {"LEFT", "RIGHT"}:
            raise ValueError("side must be LEFT or RIGHT")
        if self.line < 1 or (
            self.start_line is not None and not 1 <= self.start_line <= self.line
        ):
            raise ValueError("review lines must be positive and ordered")
        if not self.pr_url or len(self.pr_url.encode()) > 4096:
            raise ValueError("pr_url must contain 1–4096 bytes")
        for revision in (self.head_sha, self.base_sha):
            if (
                not revision
                or len(revision) > 64
                or any(character not in "0123456789abcdef" for character in revision)
            ):
                raise ValueError("review revisions must be hexadecimal commit IDs")


@dataclasses.dataclass(frozen=True)
class CommentReplySummary:
    """Latest reply metadata for a collapsed comment, with no plaintext body."""

    author_kind: CommentReplyAuthorKind
    created_by: str | None
    created_at: int


@dataclasses.dataclass
class Comment:
    """A single review comment anchored to a text range in a file.

    :param id: UUID for this comment, e.g. ``"a1b2c3d4-..."``.
    :param conversation_id: The conversation this comment belongs to,
        e.g. ``"conv_abc123"``.
    :param path: File path relative to the workspace root,
        e.g. ``"src/App.tsx"``.
    :param start_index: 0-based absolute character offset (inclusive)
        within the file where the anchor range begins.
    :param end_index: 0-based absolute character offset (exclusive)
        within the file where the anchor range ends.
    :param body: The comment text.
    :param status: One of ``"draft"`` (open, not yet addressed)
        or ``"addressed"`` (fixed by the agent or user).
    :param created_at: Unix timestamp (seconds) when the comment was
        created.
    :param updated_at: Unix timestamp in **microseconds** when the
        comment was last mutated (body or status change); set at
        creation time for never-edited comments. Microsecond precision
        (vs ``created_at``'s seconds) so back-to-back mutations inside
        the same second still produce distinct, ordered values for the
        session comments fingerprint, while staying an exact integer
        in JavaScript (epoch-µs < ``Number.MAX_SAFE_INTEGER``).
    :param anchor_content: Plain-text snapshot of the selected range at
        comment creation time. Used to re-anchor the comment when the
        file is subsequently edited. ``None`` for legacy comments.
    :param created_by: Email of the user who created the comment,
        e.g. ``"alice@example.com"``. ``None`` for legacy comments created
        before per-user attribution was added, or in single-user mode.
    :param anchor_metadata: Immutable provider-specific coordinates used to
        locate the comment outside a workspace file. When set, character
        offsets do not locate the comment in the workspace file.
    """

    id: str
    conversation_id: str
    path: str
    start_index: int
    end_index: int
    body: str
    status: str  # "draft" | "addressed"
    created_at: int  # unix timestamp (seconds)
    updated_at: int  # unix timestamp (microseconds) of last body/status mutation
    anchor_content: str | None = None
    created_by: str | None = None
    anchor_metadata: PullRequestCommentAnchor | None = None
    reply_count: int = 0
    last_reply: CommentReplySummary | None = None


@dataclasses.dataclass
class CommentsFingerprint:
    """Change-detection summary of one conversation's comments.

    Consumed by the session-list surfaces (``GET /v1/sessions`` and
    ``WS /v1/sessions/updates``) so clients can detect that a session's
    comments changed without fetching them: an add or edit bumps
    ``last_updated_at``, a delete changes ``count``. Together the two
    fields change for every mutation kind.

    :param count: Total number of comments (any status) currently
        stored for the conversation.
    :param last_updated_at: Unix timestamp in microseconds of the most
        recently mutated comment (max ``updated_at`` across the
        conversation's comments).
    """

    count: int
    last_updated_at: int


@dataclasses.dataclass(frozen=True)
class CommentReply:
    """One user or agent message in a comment thread; created_at is epoch µs."""

    id: str
    comment_id: str
    conversation_id: str
    author_kind: CommentReplyAuthorKind
    body: str
    created_by: str | None
    created_at: int
