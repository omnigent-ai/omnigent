"""Review comments on a Factory project's files, kept in the core ``comments`` table.

A project's file comments are keyed on its files scope, the reserved id its files are
stored under, and each one's ``path`` is the file's id. Core comment routes look the
scope up as a session and find none, so only Factory's routes and tools serve these.
Reads go through the scope's primary-key prefix in bounded pages, keeping the file's
comments, so a page may hold none while ``next_cursor`` goes on.

Every call first finds the file among the project's current files, so a deleted file's
comments can't be read or changed; they go with the project, in bounded batches.
Reading needs Viewer, and commenting or resolving needs Editor. Only a comment's author
rewrites it; its author or a Manager deletes it. An agent's comments are signed with its
identity, and an agent may comment, reply, resolve and reopen but never rewrite or delete.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from omnigent.db.enum_codecs import COMMENT_STATUS
from omnigent.db.utils import get_or_create_engine, now_epoch_us
from omnigent.entities import Comment, StoredFile
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import files, redaction
from omnigent.factory.access import FactoryCaller
from omnigent.factory.ticket_store import parse_id
from omnigent.factory.tickets import COMMENT_MAX_CHARS, _text, require_level
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.comment_store import MAX_COMMENT_PAGE_SIZE
from omnigent.stores.comment_store.sqlalchemy_store import (
    SqlAlchemyCommentStore,
    add_comment_in_session,
    update_comment_in_session,
)

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.comment_store import CommentStore

COMMENT_PAGE_DEFAULT = 50
ANCHOR_MAX_CHARS = 2_000
#: The largest character offset the comments table's columns hold.
OFFSET_MAX = 2**31 - 1
#: Comments each transaction of a project delete removes.
COMMENT_DELETE_BATCH = MAX_COMMENT_PAGE_SIZE
#: The longest ``created_by`` the comments table keeps.
_AUTHOR_MAX_CHARS = 128
_AGENT_SUFFIX = " (agent)"


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _not_found() -> OmnigentError:
    return OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)


def _store(factory: FactoryRuntime) -> CommentStore:
    if factory.comment_store is None:
        raise _invalid("This server doesn't keep file comments")
    return factory.comment_store


def _require_transaction_store(factory: FactoryRuntime) -> None:
    store = _store(factory)
    if not isinstance(store, SqlAlchemyCommentStore) or store._engine is not get_or_create_engine(
        factory._storage_location
    ):
        raise OmnigentError(
            "This server cannot coordinate file comments with project deletion",
            code=ErrorCode.CONFLICT,
        )


def comment_view(comment: Comment) -> dict[str, Any]:
    """A file comment in the session comments' wire format."""
    return asdict(comment)


def _comment_on(
    factory: FactoryRuntime, caller: FactoryCaller, stored: StoredFile, comment_id: str
) -> Comment:
    """The comment *comment_id* on *stored*, or ``NOT_FOUND``."""
    parsed = parse_id(comment_id)
    comment = _store(factory).get(parsed, files.files_scope(caller.project.id)) if parsed else None
    if comment is None or comment.path != stored.id:
        raise _not_found()
    return comment


def _author(factory: FactoryRuntime, caller: FactoryCaller) -> str | None:
    """Who a new comment is from: the person, or the agent's identity marked as an agent."""
    if caller.source_session_id is None:
        return caller.user_id
    project_id = caller.project.id
    identity_id = factory.session_identity(caller.source_session_id, project_id)
    identity = factory.identities.get_identity(project_id, identity_id) if identity_id else None
    name = identity.name if identity is not None else "Agent"
    return name[: _AUTHOR_MAX_CHARS - len(_AGENT_SUFFIX)] + _AGENT_SUFFIX


def list_comments(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    file_id: str,
    *,
    after: str | None = None,
    limit: int = COMMENT_PAGE_DEFAULT,
) -> dict[str, Any]:
    """One page of a file's comments, in id order: follow ``next_cursor`` to read them all."""
    stored = files.stored_file(factory, caller, file_id)
    cursor = parse_id(after) if after else None
    if after and cursor is None:
        raise _invalid("malformed cursor")
    page, next_cursor = _store(factory).list_page(
        files.files_scope(caller.project.id),
        limit=max(1, min(limit, MAX_COMMENT_PAGE_SIZE)),
        after_id=cursor,
    )
    return {
        "data": [comment_view(comment) for comment in page if comment.path == stored.id],
        "next_cursor": next_cursor,
    }


def add_comment(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    file_id: str,
    *,
    body: str,
    start_index: int,
    end_index: int,
    anchor_content: str | None = None,
) -> dict[str, Any]:
    """Comment on a range of a file's text (Editor)."""
    require_level(caller, LEVEL_EDIT)
    if not 0 <= start_index <= end_index <= OFFSET_MAX:
        raise _invalid(
            f"The range must lie within 0 to {OFFSET_MAX:,} and not end before it starts"
        )
    if anchor_content is not None and len(anchor_content) > ANCHOR_MAX_CHARS:
        raise _invalid(f"The quoted text can be at most {ANCHOR_MAX_CHARS} characters")
    stored = files.stored_file(factory, caller, file_id)
    return _add(factory, caller, stored, body, start_index, end_index, anchor_content)


def _add(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    stored: StoredFile,
    body: str,
    start_index: int,
    end_index: int,
    anchor_content: str | None,
    *,
    scan_anchor: bool = True,
) -> dict[str, Any]:
    _require_transaction_store(factory)
    text = _text(body, "comment", COMMENT_MAX_CHARS)
    found: list[dict[str, Any]] = []
    if caller.source_session_id is not None:
        text = redaction.scan_text(text, "file_comment.body", found)[:COMMENT_MAX_CHARS]
        if scan_anchor and anchor_content is not None:
            anchor_content = redaction.scan_text(
                anchor_content, "file_comment.anchor_content", found
            )[:ANCHOR_MAX_CHARS]
    author = _author(factory, caller)
    comment_id, created_us = uuid.uuid4().hex, now_epoch_us()
    comment = factory.file_lifecycle.run_locked(
        caller.project.id,
        "add_project_file_comment",
        lambda session: add_comment_in_session(
            session,
            comment_id=comment_id,
            created_us=created_us,
            conversation_id=files.files_scope(caller.project.id),
            path=stored.id,
            body=text,
            start_index=start_index,
            end_index=end_index,
            anchor_content=anchor_content,
            created_by=author,
            serialized_anchor=None,
        ),
    )
    redaction.log_stored_redactions(caller.project.id, found)
    return comment_view(comment)


def reply(
    factory: FactoryRuntime, caller: FactoryCaller, file_id: str, comment_id: str, body: str
) -> dict[str, Any]:
    """Comment on the same text as comment *comment_id* (Editor)."""
    require_level(caller, LEVEL_EDIT)
    stored = files.stored_file(factory, caller, file_id)
    replied = _comment_on(factory, caller, stored, comment_id)
    return _add(
        factory,
        caller,
        stored,
        body,
        replied.start_index,
        replied.end_index,
        replied.anchor_content,
        scan_anchor=False,
    )


def _require_author(caller: FactoryCaller, comment: Comment, action: str) -> None:
    if comment.created_by is not None and comment.created_by != caller.user_id:
        raise OmnigentError(f"Only the comment's author can {action} it", code=ErrorCode.FORBIDDEN)


def update_comment(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    file_id: str,
    comment_id: str,
    *,
    status: str | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    """Resolve, reopen or (its author only) rewrite a file comment (Editor).

    :raises OmnigentError: ``FORBIDDEN`` for an agent's rewrite or another person's.
    """
    require_level(caller, LEVEL_EDIT)
    comment = _comment_on(factory, caller, files.stored_file(factory, caller, file_id), comment_id)
    if body is not None:
        if caller.source_session_id is not None:
            raise OmnigentError(
                "An agent can resolve or reopen a comment but not rewrite it; reply instead",
                code=ErrorCode.FORBIDDEN,
            )
        _require_author(caller, comment, "rewrite")
        body = _text(body, "comment", COMMENT_MAX_CHARS)
    if status is not None and status not in COMMENT_STATUS:
        raise _invalid(f"status must be one of {sorted(COMMENT_STATUS)}")
    _require_transaction_store(factory)
    updated_at = now_epoch_us() if status is not None or body is not None else None
    updated = factory.file_lifecycle.run_locked(
        caller.project.id,
        "update_project_file_comment",
        lambda session: update_comment_in_session(
            session,
            comment.id,
            files.files_scope(caller.project.id),
            status=status,
            body=body,
            updated_at=updated_at,
        ),
    )
    if updated is None:
        raise _not_found()
    return comment_view(updated)


def delete_comment(
    factory: FactoryRuntime, caller: FactoryCaller, file_id: str, comment_id: str
) -> None:
    """Delete a file comment: its author, or a Manager, in person.

    :raises OmnigentError: ``FORBIDDEN`` for an agent, or a person who is neither.
    """
    require_level(caller, LEVEL_EDIT)
    if caller.source_session_id is not None:
        raise OmnigentError(
            "Only a person can delete a comment; resolve it instead", code=ErrorCode.FORBIDDEN
        )
    comment = _comment_on(factory, caller, files.stored_file(factory, caller, file_id), comment_id)
    if caller.level < LEVEL_MANAGE:
        _require_author(caller, comment, "delete")
    if _store(factory).delete(comment.id, files.files_scope(caller.project.id)) is None:
        raise _not_found()


def delete_project_comments(
    comment_store: CommentStore, project_id: str, *, max_batches: int
) -> bool:
    """Delete a project's file comments in batches through the scope's primary key.

    :returns: ``False`` when comments remain after *max_batches*, so the caller must keep
        the project and try again; otherwise ``True``.
    """
    scope = files.files_scope(project_id)
    for _ in range(max_batches):
        deleted = comment_store.delete_conversation_batch(scope, limit=COMMENT_DELETE_BATCH)
        if deleted < COMMENT_DELETE_BATCH:
            return True
    return False
