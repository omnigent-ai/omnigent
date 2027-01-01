"""Automations whose runs start from a copy of a session.

``POST /v1/scheduled-tasks`` with ``source_session_id`` copies the named session
and records the copy, under the session's own title, as the task's
``source_session_id``. Every run then starts a new session whose history is a
copy of that copy, and sends the task's instructions, or a fixed opener when it
has none.

Both copies rebuild the native harness transcript from the copied Omnigent
items. Neither keeps the fork directive that clones another session's on-disk
transcript (``FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY``): a run can launch days
after Create, on the original session's machine, and that directive would
resume the original's current transcript instead of the snapshot.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from omnigent.entities import NON_CONTENT_ITEM_TYPES, Conversation, ScheduledTask
from omnigent.factory.managed_tasks import (
    ConnectionProvider,
    WatcherTarget,
    target_provider,
    watcher_target,
)
from omnigent.factory.slack_trigger import (
    MANAGER_FORWARD_NOTE,
    MANAGER_SENDER_FACTS_NOTE,
    TEAM_SLACK_READ_NOTE,
)
from omnigent.stores.conversation_store import (
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
    ProjectFence,
)

# Sent when an automation that starts from a session has no instructions of its own.
SOURCE_RUN_OPENER = "Perform the task from this conversation again."

# Never copied from a source session into its copy or a run.
_NEVER_COPIED_LABEL_KEYS = frozenset(
    {
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
        SCHEDULED_TASK_SOURCE_LABEL_KEY,
    }
)


class SourceHistoryUnsupportedError(ValueError):
    """The agent's harness cannot start a session from a copied history."""


class SourceCopyIncompleteError(RuntimeError):
    """A session's files did not all copy; the caller deletes the partial :attr:`copy`."""

    def __init__(self, copy: Conversation) -> None:
        super().__init__("could not copy every file of the session")
        self.copy = copy


# The replaced-manager checkpoint a manager run's prompt names; set per run by the fire path.
MANAGER_CHECKPOINT: ContextVar[str | None] = ContextVar("manager_checkpoint", default=None)
# The (target, task id) whose checkpoint this run named; cleared once its prompt is accepted.
MANAGER_CHECKPOINT_CLAIM: ContextVar[tuple[WatcherTarget, str] | None] = ContextVar(
    "manager_checkpoint_claim", default=None
)
# A replaced sandbox manager's saved record, already fenced; set per run by the fire path.
MANAGER_RECOVERY: ContextVar[str | None] = ContextVar("manager_recovery", default=None)
# A rule watcher's note from its rule, which every run carries; set per run by the fire path.
MANAGER_RULE_NOTE: ContextVar[str | None] = ContextVar("manager_rule_note", default=None)


def run_prompt_text(task: ScheduledTask) -> str:
    """The message a run sends, before the unattended-run note.

    :param task: The task being fired.
    :returns: The task's prompt. A task with a source session sends its
        instructions as typed, e.g. ``"Do it"``, or :data:`SOURCE_RUN_OPENER`
        when it has none. A Factory Slack manager's run also carries the sender
        facts and forwards notes, which its saved prompt doesn't hold. A team
        project's manager gets the bot read tool's note in place of sender facts.
        A rule watcher's run carries its rule's note instead.
    """
    text = task.prompt
    if task.source_session_id is not None:
        text = task.prompt.strip() or SOURCE_RUN_OPENER
    target = watcher_target(task.prompt)
    if target is None:
        return text
    checkpoint = MANAGER_CHECKPOINT.get()
    if checkpoint is not None:
        text = f"{text.rstrip()}\n\n{_checkpoint_note(target_provider(target), checkpoint)}"
    recovery = MANAGER_RECOVERY.get()
    if recovery is not None:
        text = f"{text.rstrip()}\n\n{recovery}"
    if target.kind != "slack_binding":
        rule_note = MANAGER_RULE_NOTE.get()
        return text if rule_note is None else f"{text.rstrip()}\n\n{rule_note}"
    sender = MANAGER_SENDER_FACTS_NOTE if task.owner_team is None else TEAM_SLACK_READ_NOTE
    return f"{text.rstrip()}\n\n{sender}\n\n{MANAGER_FORWARD_NOTE}"


def _checkpoint_note(provider: ConnectionProvider, checkpoint: str) -> str:
    tag = f"omnigent-{provider.source}-checkpoint"
    # A Slack manager forwards messages; a rule's watcher forwards the items it lists.
    forwarded = "messages" if provider.kind == "slack_binding" else "items"
    return (
        f"<{tag}>\n"
        f"The manager this one replaces checked {provider.name} through CHECKED_THROUGH: "
        f"{checkpoint}. Do not forward {forwarded} at or before it, unless your own record is "
        f"later.\n</{tag}>"
    )


def source_copy_title(source_title: str | None, name: str) -> str:
    """Use the source title, falling back to the automation name."""
    return source_title or name


def carries_native_history(harness: str | None) -> bool:
    """Whether the selected harness needs the native carry-history marker.

    :returns: ``True`` for native harnesses that rebuild or replay a copied
        history, ``False`` for SDK agents, which replay the Omnigent
        transcript themselves.
    :raises SourceHistoryUnsupportedError: For a native harness that cannot
        carry a copied history at all.
    """
    from omnigent.harness_aliases import is_native_harness
    from omnigent.server.routes._sessions.common import (
        _CURSOR_FORK_HISTORY_HARNESSES,
        _FORK_HISTORY_NATIVE_HARNESSES,
    )

    if harness in _FORK_HISTORY_NATIVE_HARNESSES or harness in _CURSOR_FORK_HISTORY_HARNESSES:
        return True
    if is_native_harness(harness):
        raise SourceHistoryUnsupportedError(
            "This agent can't start a session from a copy of another session's history"
        )
    return False


def last_finished_response_id(
    conversation_store: Any, conversation_id: str, *, running: bool = False
) -> str | None:
    """The response of the newest finished assistant reply in a session.

    A response is finished when its last content item is a completed assistant
    message; progress text before a tool call is a completed message too. A
    copy taken through it leaves out a turn that is still in progress.

    :param conversation_store: The conversation store.
    :param conversation_id: The session to read, e.g. ``"conv_abc123"``.
    :param running: Whether the session's turn is running, so its newest
        response is still in progress whatever its last item.
    :returns: A response id, e.g. ``"resp_abc123"``, or ``None`` when the
        session has no finished reply yet.
    """
    seen: set[str] = set()
    after: str | None = None
    for _ in range(50):
        page = conversation_store.list_items(conversation_id, limit=100, after=after, order="desc")
        for item in page.data:
            if item.type in NON_CONTENT_ITEM_TYPES or item.response_id in seen:
                continue
            newest = not seen
            seen.add(item.response_id)
            # Newest first, so this is the response's last content item.
            if running and newest:
                continue
            if (
                item.type == "message"
                and item.status == "completed"
                and getattr(item.data, "role", None) == "assistant"
            ):
                return item.response_id
        if not page.has_more or not page.data:
            return None
        after = page.last_id
    return None


def copy_session(
    *,
    conversation_store: Any,
    file_store: Any | None,
    artifact_store: Any | None,
    source_id: str,
    title: str,
    agent_id: str,
    created_by: str | None,
    project_id: str | None,
    carry_history_into_native: bool,
    labels: dict[str, str] | None = None,
    dropped_label_keys: frozenset[str] = frozenset(),
    up_to_response_id: str | None = None,
    copy_model_settings: bool = True,
    copy_inference_snapshot: bool = True,
    copy_journal: bool = True,
    terminal_launch_args: list[str] | None = None,
    override_terminal_launch_args: bool = False,
    fence_project: ProjectFence = False,
) -> Conversation:
    """Copy a session's history, files and settings into a new top-level session.

    Blocking: call it off the event loop. The copy is unbound: callers bind a
    host and workspace, or leave it unbound (an automation's copy never runs).

    :param conversation_store: The conversation store.
    :param file_store: Store for the session's uploaded files, or ``None``.
    :param artifact_store: Artifact store the files' blobs live in, or ``None``.
        File rows are copied only when both stores are configured.
    :param source_id: The session to copy, e.g. ``"conv_abc123"``.
    :param title: Title of the copy.
    :param agent_id: Existing agent the copy runs.
    :param created_by: The owner the copy is created for.
    :param project_id: First-class project to file the copy into, or ``None``.
    :param carry_history_into_native: Mark the copy so a native harness
        rebuilds its transcript from the copied items.
    :param labels: Labels stamped on the copy after the drop rules.
    :param dropped_label_keys: Further source labels to leave off the copy.
    :param up_to_response_id: Copy only through this response, e.g.
        ``"resp_abc123"``. ``None`` copies everything.
    :param copy_model_settings: Keep the source's model and effort.
    :param copy_inference_snapshot: Keep the source's saved provider binding;
        a copy on another agent resolves its own instead.
    :param copy_journal: Copy the source's journal, under the fork rule.
        ``False`` starts the copy with none.
    :param terminal_launch_args: Launch args for the copy, used when
        *override_terminal_launch_args* is set.
    :param override_terminal_launch_args: Use *terminal_launch_args* instead
        of the source's launch args.
    :returns: The new session.
    :raises HTTPException: 415 or 413, before anything is copied, when the
        deployment's attachment policy refuses a file the session holds.
    :raises SourceCopyIncompleteError: When a file row could not be created.
    """
    from omnigent.db.utils import generate_file_id
    from omnigent.server.routes._sessions.common import (  # noqa: FlagLocalImports
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    )
    from omnigent.stores.conversation_store import ProjectFenceOptions

    fence_options: ProjectFenceOptions = {"fence_project": fence_project} if fence_project else {}
    file_id_map: dict[str, str] = {}
    source_files: list[Any] = []
    if file_store is not None and artifact_store is not None:
        files_after: str | None = None
        while True:
            files_page = file_store.list(source_id, limit=1000, after=files_after, order="asc")
            for stored_file in files_page.data:
                source_files.append(stored_file)
                file_id_map[stored_file.id] = generate_file_id()
            if not files_page.has_more or not files_page.data:
                break
            files_after = files_page.last_id
        _admit_copied_files(source_files, file_store)

    conv = conversation_store.fork_conversation(
        source_id,
        title=title,
        agent_id=agent_id,
        copy_model_settings=copy_model_settings,
        copy_inference_snapshot=copy_inference_snapshot,
        copy_journal=copy_journal,
        override_terminal_launch_args=terminal_launch_args,
        override_terminal_launch_args_set=override_terminal_launch_args,
        dropped_label_keys=(
            _NEVER_COPIED_LABEL_KEYS
            | dropped_label_keys
            | {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY}
        ),
        extra_labels=labels,
        carry_history_into_native=carry_history_into_native,
        resume_source_native_session=False,
        up_to_response_id=up_to_response_id,
        project_id=project_id,
        **fence_options,
        file_id_map=file_id_map,
        created_by=created_by,
    )
    # The copy's file rows point at the source's blobs, as a fork's do, so no
    # bytes move. A row that fails would leave history naming a missing file.
    if file_store is not None and artifact_store is not None:
        for stored_file in source_files:
            try:
                file_store.create(
                    filename=stored_file.filename,
                    bytes=stored_file.bytes,
                    content_type=stored_file.content_type,
                    session_id=conv.id,
                    file_id=file_id_map[stored_file.id],
                    blob_key=stored_file.blob_key or stored_file.id,
                    source_metadata=stored_file.source_metadata,
                )
            except Exception as exc:
                raise SourceCopyIncompleteError(conv) from exc
    return conv


def _admit_copied_files(source_files: list[Any], file_store: Any) -> None:
    """Apply the deployment's attachment policy to the files a copy takes, as a fork does."""
    from omnigent.inner.native_attachments import uses_filesystem_delivery
    from omnigent.server.routes._sessions.helpers import _enforce_filesystem_attachment_policy

    delivered_as_files = [
        stored
        for stored in source_files
        if uses_filesystem_delivery(stored.filename, stored.source_metadata)
    ]
    if delivered_as_files:
        _enforce_filesystem_attachment_policy(
            [stored.filename or "" for stored in delivered_as_files],
            session_id=None,
            file_store=file_store,
            sizes=[stored.bytes for stored in delivered_as_files],
        )


def run_copy_dropped_label_keys(
    source_labels: dict[str, str], *, agent_changed: bool
) -> frozenset[str]:
    """Labels of the automation's copy that a run leaves off.

    Drops placement, permission and presentation labels, plus MCP picks on an
    agent switch.

    :param source_labels: The copy's labels.
    :param agent_changed: Whether the run binds a different agent than the copy.
    :returns: The label keys to drop.
    """
    from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY
    from omnigent.mcp_selection import MCP_SELECTION_PREFIX
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )

    dropped = {
        FORK_SOURCE_LABEL_KEY,
        # A run launches with the task's permission mode; its runtime reports the mode.
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        UI_MODE_LABEL_KEY,
        WRAPPER_LABEL_KEY,
    }
    if agent_changed:
        dropped.update(key for key in source_labels if key.startswith(MCP_SELECTION_PREFIX))
    return frozenset(dropped)
