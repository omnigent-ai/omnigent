"""Tests for ``POST /v1/sessions/{source_id}/fork``.

Exercises the fork endpoint's validation logic (404 for missing
session, 400 for no agent binding) and the happy-path response
shape using minimal real-type stubs — no MagicMock.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from omnigent.db.utils import builtin_agent_id
from omnigent.entities import (
    Agent,
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    PagedList,
    StoredFile,
)
from omnigent.errors import SESSION_AGENT_BUNDLE_MISSING_MESSAGE, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    AuthProvider,
    UnifiedAuthProvider,
)
from omnigent.server.managed_hosts import (
    MANAGED_REPO_LABEL_KEY,
    REQUESTED_HOST_ID_LABEL_KEY,
    ManagedLaunchTracker,
    parse_sandbox_config,
    resolve_managed_agent_label,
)
from omnigent.server.routes import _session_create_validation as create_validation
from omnigent.server.routes._sessions.orchestration import FORK_SOURCE_SUBAGENTS_RUNNING_CODE
from omnigent.server.routes.sessions import create_sessions_router, routes_core
from omnigent.server.scheduled import session_triggers
from omnigent.server.startup_inputs import SENT_AT_LABEL
from omnigent.stores.conversation_store import (
    _FORK_ONLY_DROPPED_LABEL_KEYS,
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.helpers import build_agent_bundle, create_test_agent

# ── Minimal store stubs ──────────────────────────────────────────


class _AgentStore:
    """Agent store stub that supports get and create for fork tests.

    Pre-populated with agents keyed by ID. ``create`` records the
    call and stores the new agent so the route's clone-then-fork
    sequence succeeds.

    :param agents: Pre-populated map of agent_id → Agent.
    """

    def __init__(self, agents: dict[str, Agent] | None = None) -> None:
        """
        Initialize the stub.

        :param agents: Map from agent ID to Agent entity.
        """
        self._agents: dict[str, Agent] = dict(agents or {})
        self.create_calls: list[dict[str, Any]] = []

    def get(self, agent_id: str) -> Agent | None:
        """
        Return the agent or None.

        :param agent_id: Agent ID to look up.
        :returns: The Agent if found, else None.
        """
        return self._agents.get(agent_id)

    def create(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        description: str | None = None,
    ) -> Agent:
        """
        Record the create call and store the new agent.

        :param agent_id: New agent ID, e.g. ``"104c4932179e16161e9ed9298fd5a3e2"``.
        :param name: Agent name.
        :param bundle_location: Bundle location string.
        :param description: Optional description.
        :returns: The newly created Agent.
        """
        self.create_calls.append(
            {
                "agent_id": agent_id,
                "name": name,
                "bundle_location": bundle_location,
                "description": description,
            }
        )
        agent = Agent(
            id=agent_id,
            created_at=1,
            name=name,
            bundle_location=bundle_location,
            version=1,
            description=description,
        )
        self._agents[agent_id] = agent
        return agent


class _ConversationStore:
    """In-memory conversation store stub for route-level tests.

    Provides the subset of the :class:`ConversationStore` interface
    that the fork route calls. Using a real class (not MagicMock)
    so that unexpected attribute access fails loud.

    :param conversations: Pre-populated map of id → Conversation.
    :param items_by_conv: Pre-populated map of conv_id → item list.
    """

    def __init__(
        self,
        conversations: dict[str, Conversation],
        items_by_conv: dict[str, list[ConversationItem]] | None = None,
    ) -> None:
        """
        Initialize the stub.

        :param conversations: Map from conversation ID to Conversation.
        :param items_by_conv: Map from conversation ID to items.
        """
        self._convs = conversations
        self._items = items_by_conv or {}
        self.fork_calls: list[dict[str, Any]] = []
        self.label_writes: list[tuple[str, dict[str, str]]] = []
        self.append_calls: list[tuple[str, list[NewConversationItem]]] = []
        # When set, the source's children go idle while the fork copies the
        # history, like a sub-agent finishing in that window.
        self.finish_children_during_fork = False
        # When set, this child appears while the fork copies the history, like
        # a sub-agent dispatched in that window.
        self.spawn_child_during_fork: Conversation | None = None
        # Store faults for the best-effort notice path. The second flag arms
        # ``fail_child_reads`` once the copy has run, failing only the re-list.
        self.fail_child_reads = False
        self.fail_child_reads_after_fork = False
        self.fail_appends = False
        self.fail_delete_label = False
        self.delete_label_calls: list[tuple[str, str]] = []

    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
    ) -> None:
        """
        Upsert labels on a conversation, recording the call.

        The managed launch re-stamps its repository here, so applying the
        write (not just recording it) is what lets a test read the fork's
        settled labels.

        :param conversation_id: Conversation the labels land on.
        :param updates: Label keys to upsert.
        :param updated_at: Ignored by the stub.
        """
        del updated_at
        self.label_writes.append((conversation_id, dict(updates)))
        conv = self._convs.get(conversation_id)
        if conv is not None:
            conv.labels.update(updates)

    def list_child_conversation_ids_page(
        self,
        parent_conversation_id: str,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 128,
    ) -> list[tuple[str, int]]:
        """
        Return one parent's children as ``(id, created_at)``, newest first, like the real store.

        :param parent_conversation_id: Parent whose children are listed.
        :param after: Unused by the fork route; must be ``None``.
        :param limit: Most children to return.
        :returns: Up to *limit* ``(id, created_at)`` pairs.
        :raises RuntimeError: When ``fail_child_reads`` is set.
        """
        assert after is None, "the fork route reads a single page"
        if self.fail_child_reads:
            raise RuntimeError("child listing unavailable")
        rows = [
            conv
            for conv in self._convs.values()
            if conv.parent_conversation_id == parent_conversation_id
        ]
        rows.sort(key=lambda conv: (conv.created_at, conv.id), reverse=True)
        return [(conv.id, conv.created_at) for conv in rows[:limit]]

    def get_conversations(
        self, conversation_ids: list[str], *, label_keys: tuple[str, ...] | None = None
    ) -> dict[str, Conversation]:
        """
        Return the stored conversations among *conversation_ids*, keyed by id.

        :param conversation_ids: Ids to look up.
        :param label_keys: Ignored by the stub.
        :returns: The found conversations by id.
        """
        del label_keys
        return {cid: self._convs[cid] for cid in conversation_ids if cid in self._convs}

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        """
        Return the conversation or None.

        :param conversation_id: Conversation ID to look up.
        :returns: The Conversation if found, else None.
        """
        return self._convs.get(conversation_id)

    def fork_conversation(
        self,
        source_conversation_id: str,
        *,
        title: str | None = None,
        agent_id: str | None = None,
        cloned_agent_name: str | None = None,
        cloned_agent_bundle_location: str | None = None,
        cloned_agent_description: str | None = None,
        copy_model_settings: bool = True,
        copy_terminal_launch_args: bool = True,
        override_model_override: str | None = None,
        override_model_override_set: bool = False,
        override_reasoning_effort: str | None = None,
        override_reasoning_effort_set: bool = False,
        override_terminal_launch_args: list[str] | None = None,
        override_terminal_launch_args_set: bool = False,
        dropped_label_keys: frozenset[str] = frozenset(),
        extra_labels: dict[str, str] | None = None,
        carry_history_into_native: bool = False,
        resume_source_native_session: bool = True,
        presentation_labels: dict[str, str] | None = None,
        up_to_response_id: str | None = None,
        before_item_id: str | None = None,
        copy_items: bool = True,
        continue_source: bool = False,
        project_id: str | None = None,
        file_id_map: dict[str, str] | None = None,
        created_by: str | None = None,
        conversation_id: str | None = None,
        side_chat_parent_id: str | None = None,
        forked_by_owner: bool | None = None,
    ) -> Conversation:
        """
        Record the fork call and return a fixed new conversation.

        :param source_conversation_id: Source ID, e.g. ``"e9f8f58523cec9a57d3bdf93be543e8c"``.
        :param title: Optional title for the fork.
        :param agent_id: Agent ID override. When ``None``, inherits
            the source's ``agent_id``.
        :param cloned_agent_name: Name for the fork's cloned agent row
            (route supplies ``"<name> (fork <id>)"`` when cloning).
        :param cloned_agent_bundle_location: Bundle the fork clones into
            a session-scoped agent row created atomically in the store.
        :param cloned_agent_description: Optional clone description.
        :param copy_model_settings: Whether the source's model settings
            carry over (route passes ``False`` on a cross-family switch).
        :param copy_terminal_launch_args: Whether the source's launch args
            carry over (route passes ``False`` on any agent switch — launch
            flags are CLI-specific and would break a different target CLI).
        :param carry_history_into_native: Whether to mark the fork for
            native transcript rebuild (route passes ``True`` for any
            native target, regardless of family).
        :param resume_source_native_session: Whether the source's native
            session id may be stamped for the runner's clone path (route
            passes ``False`` on a cross-family switch — the source's
            native transcript is the wrong format for the target).
        :param presentation_labels: Web UI mode labels for the switched-to
            target (``{}`` to drop them for an SDK target, ``{ui, wrapper}``
            for a native target), or ``None`` on a same-agent fork.
        :param up_to_response_id: Truncation point, e.g. ``"resp_a"``.
            Mirrors the real store: ``None`` copies everything; a value
            matching no item's ``response_id`` raises ValueError.
        :param before_item_id: Continuation cutoff; recorded only (the
            fork route never sets it).
        :param copy_items: ``False`` for a continuation that keeps no
            history; recorded only.
        :param continue_source: Whether the fork continues its source on the
            same placement; recorded only.
        :param conversation_id: Id chosen by the caller; recorded only.
        :param project_id: First-class project the fork is filed into
            (route passes the source's project only when the forker
            owns it), or ``None`` for unfiled.
        :param file_id_map: Source file id → fork-owned file id for the
            file resources the route copies into the fork (empty when
            the source has none, or when no file store is configured).
        :param forked_by_owner: Mac Chrome provenance the route decided;
            ignored.
        :returns: A new Conversation with a deterministic ID.
        :raises LookupError: If source is not in our map.
        :raises ValueError: If *up_to_response_id* matches no item.
        """
        self.fork_calls.append(
            {
                "source": source_conversation_id,
                "title": title,
                "agent_id": agent_id,
                "cloned_agent_name": cloned_agent_name,
                "cloned_agent_bundle_location": cloned_agent_bundle_location,
                "cloned_agent_description": cloned_agent_description,
                "copy_model_settings": copy_model_settings,
                "copy_terminal_launch_args": copy_terminal_launch_args,
                "override_model_override": override_model_override,
                "override_model_override_set": override_model_override_set,
                "override_reasoning_effort": override_reasoning_effort,
                "override_reasoning_effort_set": override_reasoning_effort_set,
                "override_terminal_launch_args": override_terminal_launch_args,
                "override_terminal_launch_args_set": override_terminal_launch_args_set,
                "dropped_label_keys": dropped_label_keys,
                "extra_labels": extra_labels,
                "carry_history_into_native": carry_history_into_native,
                "resume_source_native_session": resume_source_native_session,
                "presentation_labels": presentation_labels,
                "up_to_response_id": up_to_response_id,
                "before_item_id": before_item_id,
                "copy_items": copy_items,
                "continue_source": continue_source,
                "conversation_id": conversation_id,
                "project_id": project_id,
                "file_id_map": file_id_map,
                "created_by": created_by,
                "side_chat_parent_id": side_chat_parent_id,
            }
        )
        src = self._convs.get(source_conversation_id)
        if src is None:
            raise LookupError(f"not found: {source_conversation_id}")
        if self.finish_children_during_fork:
            for conv in self._convs.values():
                if conv.parent_conversation_id == source_conversation_id:
                    conv.live_status = "idle"
        if self.spawn_child_during_fork is not None:
            self._convs[self.spawn_child_during_fork.id] = self.spawn_child_during_fork
        if self.fail_child_reads_after_fork:
            self.fail_child_reads = True
        if up_to_response_id is not None and not any(
            item.response_id == up_to_response_id
            for item in self._items.get(source_conversation_id, [])
        ):
            raise ValueError(
                f"response not found in conversation "
                f"{source_conversation_id!r}: {up_to_response_id!r}"
            )
        effective_agent_id = agent_id if agent_id is not None else src.agent_id
        # Also store items under the fork ID so list_items returns
        # the copied items (mirrors real store behavior, including the
        # up-to-and-including-last-item-of-the-response truncation).
        fork_id = "c538360473d41c84c1eee13918fbeca0"
        source_items = list(self._items.get(source_conversation_id, []))
        if up_to_response_id is not None:
            cutoff_index = max(
                index
                for index, item in enumerate(source_items)
                if item.response_id == up_to_response_id
            )
            source_items = source_items[: cutoff_index + 1]
        self._items[fork_id] = source_items
        # Mirror the real store's label handling for the three rules the route
        # depends on: source labels are copied EXCEPT the store's own fork-only
        # denylist and the keys the route asked to drop, then extra_labels are
        # stamped on top (so a deliberate opt-in beats the drop). Without this
        # the stub returned a label-less fork, so no test could see a source
        # label riding onto the clone. presentation_labels is deliberately NOT
        # modelled — the route's own assertions read it off the recorded call
        # above.
        fork_labels = {
            key: value
            for key, value in src.labels.items()
            if key not in (_FORK_ONLY_DROPPED_LABEL_KEYS | dropped_label_keys)
            and not key.startswith(f"{MANAGED_REPO_LABEL_KEY}.")
        }
        fork_labels.update(extra_labels or {})
        fork = Conversation(
            id=fork_id,
            created_at=100,
            updated_at=100,
            root_conversation_id=fork_id,
            title=title or f"Fork of {src.title}",
            agent_id=effective_agent_id,
            labels=fork_labels,
            project_id=project_id,
            side_chat_parent_id=side_chat_parent_id,
        )
        self._convs[fork_id] = fork
        return fork

    def list_items(
        self,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
    ) -> PagedList[ConversationItem]:
        """
        Return items for the given conversation.

        :param conversation_id: Conversation to list items for.
        :param limit: Max items.
        :param after: Cursor.
        :param before: Cursor.
        :param order: Sort order.
        :param type: Item type filter.
        :returns: A PagedList of items.
        """
        items = list(self._items.get(conversation_id, []))
        # Honor order + limit like the real store, so route tests can pin
        # which page of the copied history a response carries.
        if order == "desc":
            items.reverse()
        if after is not None:
            items = items[next(i for i, item in enumerate(items) if item.id == after) + 1 :]
        has_more = len(items) > limit
        items = items[:limit]
        return PagedList(
            data=items,
            first_id=items[0].id if items else None,
            last_id=items[-1].id if items else None,
            has_more=has_more,
        )

    def list_conversations(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = "default",
        parent_conversation_id: str | None = None,
        order: str = "desc",
        sort_by: str = "created_at",
        **filters: Any,
    ) -> PagedList[Conversation]:
        """
        Return conversations filtered by kind and parent, like the real store.

        Only the filters the fork route uses (``kind`` and
        ``parent_conversation_id``) are modelled; other keyword filters are
        accepted and ignored.

        :param limit: Max conversations per page.
        :param after: Cursor conversation id.
        :param before: Cursor (unused by the stub).
        :param kind: Conversation kind to keep, or ``None`` for all.
        :param parent_conversation_id: Parent to keep children of.
        :param order: Sort direction on ``created_at``.
        :param sort_by: Sort column (the stub always sorts by ``created_at``).
        :param filters: Remaining store filters, ignored.
        :returns: A PagedList of matching conversations.
        """
        del before, sort_by, filters
        rows = [
            conv
            for conv in self._convs.values()
            if (kind is None or conv.kind == kind)
            and (
                parent_conversation_id is None
                or conv.parent_conversation_id == parent_conversation_id
            )
        ]
        rows.sort(key=lambda conv: conv.created_at, reverse=order == "desc")
        if self.fail_child_reads:
            raise RuntimeError("child listing unavailable")
        if after is not None:
            cursor = next((i for i, conv in enumerate(rows) if conv.id == after), None)
            rows = [] if cursor is None else rows[cursor + 1 :]
        has_more = len(rows) > limit
        rows = rows[:limit]
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=has_more,
        )

    def append(
        self,
        conversation_id: str,
        items: list[NewConversationItem],
    ) -> list[ConversationItem]:
        """
        Persist items onto a conversation, recording the call.

        :param conversation_id: Conversation the items land on.
        :param items: Items to persist.
        :returns: The persisted items with stub-assigned ids.
        """
        self.append_calls.append((conversation_id, list(items)))
        if self.fail_appends:
            raise RuntimeError("append unavailable")
        existing = self._items.setdefault(conversation_id, [])
        persisted = [
            ConversationItem(
                id=f"appended_{conversation_id}_{len(existing) + offset}",
                type=new_item.type,
                status="completed",
                response_id=new_item.response_id,
                created_at=200,
                data=new_item.data,
                created_by=new_item.created_by,
            )
            for offset, new_item in enumerate(items)
        ]
        existing.extend(persisted)
        return persisted

    def delete_label(self, conversation_id: str, key: str) -> None:
        """
        Remove one label from a stored conversation, as the real store does.

        :param conversation_id: Conversation whose label is removed.
        :param key: Label key to drop; a missing key is a no-op.
        :raises RuntimeError: When ``fail_delete_label`` is set.
        """
        self.delete_label_calls.append((conversation_id, key))
        if self.fail_delete_label:
            raise RuntimeError("label delete unavailable")
        conversation = self._convs.get(conversation_id)
        if conversation is not None and key in conversation.labels:
            labels = {name: value for name, value in conversation.labels.items() if name != key}
            self._convs[conversation_id] = dataclasses.replace(conversation, labels=labels)


class _FileStore:
    """In-memory file store stub scoped like the real one.

    :param files: Pre-populated map of file_id → StoredFile.
    """

    def __init__(self, files: dict[str, StoredFile] | None = None) -> None:
        """
        Initialize the stub.

        :param files: Map from file ID to StoredFile entity.
        """
        self.files: dict[str, StoredFile] = dict(files or {})

    def list(
        self,
        session_id: str,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
        include_unscoped: bool = False,
    ) -> PagedList[StoredFile]:
        """
        Return the session's files (single page — stub keeps few).

        :param session_id: Owning session whose files to list.
        :param limit: Max files.
        :param after: Cursor (unused by the stub).
        :param before: Cursor (unused by the stub).
        :param order: Sort order (unused by the stub).
        :param include_unscoped: Unused by the stub.
        :returns: A PagedList of the session's files.
        """
        del before, include_unscoped
        data = [f for f in self.files.values() if f.session_id == session_id]
        if order == "desc":
            data.reverse()
        if after is not None:
            data = data[next(i for i, file in enumerate(data) if file.id == after) + 1 :]
        has_more = len(data) > limit
        data = data[:limit]
        return PagedList(
            data=data,
            first_id=data[0].id if data else None,
            last_id=data[-1].id if data else None,
            has_more=has_more,
        )

    def create(
        self,
        filename: str,
        bytes: int,
        content_type: str | None = None,
        session_id: str | None = None,
        file_id: str | None = None,
        blob_key: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> StoredFile:
        """
        Record a new file row, honoring a caller-chosen id and blob_key.

        :param filename: Original filename.
        :param bytes: File size in bytes.
        :param content_type: MIME type.
        :param session_id: Owning session id.
        :param file_id: Caller-chosen id, or ``None`` to derive one.
        :param blob_key: Artifact-store key for the bytes (a fork copy
            shares the source's blob); defaults to the row's own id.
        :param source_metadata: Opaque upload metadata carried onto the copy.
        :returns: The newly created StoredFile.
        """
        new_id = file_id or f"gen{len(self.files):029d}"
        stored = StoredFile(
            id=new_id,
            created_at=1,
            filename=filename,
            bytes=bytes,
            content_type=content_type,
            session_id=session_id,
            blob_key=blob_key if blob_key is not None else new_id,
            source_metadata=source_metadata,
        )
        self.files[new_id] = stored
        return stored


class _ArtifactStore:
    """In-memory artifact (blob) store stub.

    :param blobs: Pre-populated map of file_id → content bytes.
    """

    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        """
        Initialize the stub.

        :param blobs: Map from file ID to blob bytes.
        """
        self.blobs: dict[str, bytes] = dict(blobs or {})
        self.exists_calls = 0

    def exists(self, artifact_id: str) -> bool:
        """
        Whether a blob exists (counts calls so tests can assert no probing).

        :param artifact_id: Blob key (the file id).
        :returns: True when the blob is present.
        """
        self.exists_calls += 1
        return artifact_id in self.blobs

    def get(self, artifact_id: str) -> bytes:
        """
        Return blob bytes.

        :param artifact_id: Blob key (the file id).
        :returns: The blob's bytes.
        """
        return self.blobs[artifact_id]

    def put(self, artifact_id: str, content: bytes) -> None:
        """
        Store blob bytes.

        :param artifact_id: Blob key (the file id).
        :param content: The bytes to store.
        """
        self.blobs[artifact_id] = content

    def delete(self, artifact_id: str) -> None:
        """
        Delete a blob if present.

        :param artifact_id: Blob key (the file id).
        """
        self.blobs.pop(artifact_id, None)


# ── Helpers ──────────────────────────────────────────────────────


_SOURCE_ID = "e9f8f58523cec9a57d3bdf93be543e8c"


def _make_conversation(
    conv_id: str = _SOURCE_ID,
    agent_id: str | None = "087b7cb7ac30abf4debfaa578d052ec6",
    title: str = "Source Chat",
    kind: str = "default",
    labels: dict[str, str] | None = None,
    parent_conversation_id: str | None = None,
    live_status: str | None = None,
    created_at: int = 1,
) -> Conversation:
    """
    Build a minimal Conversation entity for testing.

    :param conv_id: Conversation id.
    :param agent_id: Agent id or None.
    :param title: Title string.
    :param kind: Conversation kind, e.g. ``"default"`` or
        ``"sub_agent"``.
    :param labels: Session labels, e.g. the sandbox repository a managed
        source recorded. Empty when omitted.
    :param parent_conversation_id: Parent of a ``"sub_agent"`` row, or
        ``None`` for a top-level session.
    :param live_status: Persisted relay status, e.g. ``"running"`` for a
        child whose turn is in flight; ``None`` when never reported.
    :param created_at: Creation epoch seconds, ordered against item
        timestamps by the truncated-fork tests.
    :returns: A Conversation.
    """
    return Conversation(
        id=conv_id,
        created_at=created_at,
        updated_at=created_at,
        root_conversation_id=parent_conversation_id or conv_id,
        agent_id=agent_id,
        title=title,
        kind=kind,
        parent_conversation_id=parent_conversation_id,
        live_status=live_status,
        labels=dict(labels or {}),
    )


def _make_item(
    item_id: str, text: str, response_id: str = "resp_001", created_at: int = 1
) -> ConversationItem:
    """
    Build a minimal ConversationItem for testing.

    :param item_id: Item id.
    :param text: Message text content.
    :param response_id: Response the item belongs to, e.g. ``"resp_001"``.
    :param created_at: Creation epoch seconds.
    :returns: A ConversationItem.
    """
    return ConversationItem(
        id=item_id,
        type="message",
        status="completed",
        response_id=response_id,
        created_at=created_at,
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
        ),
    )


def _build_app(
    store: _ConversationStore,
    agent_store: _AgentStore | None = None,
    auth_provider: AuthProvider | None = None,
    file_store: _FileStore | None = None,
    artifact_store: _ArtifactStore | None = None,
    project_store: ProjectStore | None = None,
) -> FastAPI:
    """
    Build a FastAPI app with the sessions router and error handler.

    Mirrors the error-handler registration in ``create_app()`` so
    that ``OmnigentError`` is translated into the correct HTTP
    status rather than surfacing as an unhandled 500.

    :param store: The conversation store stub.
    :param agent_store: The agent store stub. Defaults to a
        pre-populated stub with ``087b7cb7ac30abf4debfaa578d052ec6``.
    :param auth_provider: Auth provider supplying the caller identity, or
        ``None`` (the default) for an auth-disabled app.
    :param file_store: File store stub for fork file-copy tests, or
        ``None`` (the default) to leave file routes unconfigured.
    :param artifact_store: Artifact store stub paired with *file_store*.
    :returns: A configured FastAPI app ready for TestClient.
    """
    if agent_store is None:
        agent_store = _AgentStore(
            agents={
                "087b7cb7ac30abf4debfaa578d052ec6": Agent(
                    id="087b7cb7ac30abf4debfaa578d052ec6",
                    created_at=1,
                    name="test-agent",
                    bundle_location="087b7cb7ac30abf4debfaa578d052ec6/fakehash",
                    version=1,
                ),
            }
        )
    router = create_sessions_router(
        conversation_store=store,  # type: ignore[arg-type]
        agent_store=agent_store,  # type: ignore[arg-type]
        auth_provider=auth_provider,
        file_store=file_store,  # type: ignore[arg-type]
        artifact_store=artifact_store,  # type: ignore[arg-type]
        project_store=project_store,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """Translate OmnigentError to an HTTP error response."""
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(router, prefix="/v1")
    return app


# ── Tests ────────────────────────────────────────────────────────


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("source_runner", [None, "runner_shared"])
def test_side_chat_records_its_source_without_a_persisted_workspace(
    nested: bool, source_runner: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[tuple[str, str]] = []
    monkeypatch.setattr(
        session_triggers,
        "notify",
        lambda event_type, session_id, **_: created.append((event_type, session_id)),
    )
    source = _make_conversation(
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: "original"} if nested else {}
    )
    source.runner_id = source_runner
    store = _ConversationStore({source.id: source})
    client = TestClient(_build_app(store))

    response = client.post(f"/v1/sessions/{source.id}/fork", json={"side_chat": True})

    assert response.status_code == 201, response.text
    labels = response.json()["labels"]
    assert labels[SIDE_CHAT_LABEL_KEY] == "1"
    assert labels[SIDE_CHAT_SOURCE_LABEL_KEY] == source.id
    assert response.json()["side_chat_parent_id"] == source.id
    assert FORK_SOURCE_LABEL_KEY not in labels
    assert response.json()["kind"] == "default"
    assert response.json()["host_id"] is None
    assert response.json()["parent_session_id"] is None
    # Hidden from the sidebar, but still a new session for the owner's automations.
    assert created == [("session.created", response.json()["id"])]


def test_normal_fork_does_not_copy_side_chat_routing_source() -> None:
    source = _make_conversation(
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: "original",
            SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY: "resp_001",
        }
    )
    store = _ConversationStore({source.id: source})
    client = TestClient(_build_app(store))

    response = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert response.status_code == 201, response.text
    assert SIDE_CHAT_SOURCE_LABEL_KEY not in response.json()["labels"]
    assert SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY not in response.json()["labels"]
    assert store.fork_calls[-1]["side_chat_parent_id"] is None
    assert response.json()["side_chat_parent_id"] is None


def _turn(
    item_id: str, text: str, response_id: str, *, assistant: bool = False
) -> ConversationItem:
    """A persisted message; a user turn has a ``turn_`` id, an assistant reply a ``resp_`` one."""
    return ConversationItem(
        id=item_id,
        type="message",
        status="completed",
        response_id=response_id,
        created_at=1,
        data=MessageData(
            role="assistant" if assistant else "user",
            agent="assistant" if assistant else None,
            content=[{"type": "output_text" if assistant else "input_text", "text": text}],
        ),
    )


def _side_chat_source_store() -> _ConversationStore:
    """A source with two answered turns: replies ``resp_001`` and ``resp_002``."""
    source = _make_conversation()
    items = [
        _turn("9980c8a9248139f14f4165e5d53088aa", "Q1", "turn_001"),
        _turn("0fd4e86b2daa009cd9929641dbd7dab6", "A1", "resp_001", assistant=True),
        _turn("8b30166735242c192258d4974f662a5f", "Q2", "turn_002"),
        _turn("5d1d3b4e0a7c4c6c9a2f7a3b7e0c1d11", "A2", "resp_002", assistant=True),
    ]
    return _ConversationStore({source.id: source}, {source.id: items})


def test_side_chat_from_a_response_is_truncated_and_anchored_to_it() -> None:
    store = _side_chat_source_store()
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    client = TestClient(_build_app(store))

    response = client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"side_chat": True, "up_to_response_id": "resp_001"},
    )

    assert response.status_code == 201, response.text
    labels = response.json()["labels"]
    assert labels[SIDE_CHAT_LABEL_KEY] == "1"
    assert labels[SIDE_CHAT_SOURCE_LABEL_KEY] == source_id
    assert labels[SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY] == "resp_001"
    assert store.fork_calls[-1]["up_to_response_id"] == "resp_001"
    assert [item["response_id"] for item in response.json()["items"]] == ["turn_001", "resp_001"]


@pytest.mark.asyncio
async def test_side_chat_without_a_response_has_no_anchor(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """Only a named response anchors a side chat; otherwise the whole history is copied."""
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="side-chat-no-default-anchor")
    parent = store.create_conversation(agent_id=agent["id"])
    for response_id, role in (("turn_1", "user"), ("resp_1", "assistant"), ("turn_2", "user")):
        store.append(
            parent.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role=role,
                        agent="assistant" if role == "assistant" else None,
                        content=[
                            {
                                "type": "output_text" if role == "assistant" else "input_text",
                                "text": response_id,
                            }
                        ],
                    ),
                    status="completed",
                )
            ],
        )

    response = await client.post(f"/v1/sessions/{parent.id}/fork", json={"side_chat": True})

    assert response.status_code == 201, response.text
    started = response.json()
    assert SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY not in started["labels"]
    copied = [item["response_id"] for item in started["items"]]
    assert "turn_2" in copied and "resp_1" in copied


@pytest.mark.asyncio
async def test_side_chat_listing_carries_each_anchor_for_the_owner_alone(
    auth_client: httpx.AsyncClient, client: httpx.AsyncClient, db_uri: str
) -> None:
    """Anchors ride the owner-only side-chat list; a viewer of a shared parent gets no entries."""
    owner, reader, public = "owner@example.com", "reader@example.com", RESERVED_USER_PUBLIC
    headers = {user: {"X-Forwarded-Email": user} for user in (owner, reader)}
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agent = await create_test_agent(client, name="side-chat-anchors")
    parent = store.create_conversation(agent_id=agent["id"])
    for user in (owner, reader, public):
        permissions.ensure_user(user)
    permissions.grant(owner, parent.id, LEVEL_OWNER)
    permissions.grant(reader, parent.id, LEVEL_READ)
    permissions.grant(public, parent.id, LEVEL_READ)
    for response_id in ("resp_first", "resp_second"):
        store.append(
            parent.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="assistant",
                        agent="assistant",
                        content=[{"type": "output_text", "text": response_id}],
                    ),
                    status="completed",
                )
            ],
        )

    async def side_chat(body: dict[str, Any]) -> str:
        response = await auth_client.post(
            f"/v1/sessions/{parent.id}/fork",
            json={"side_chat": True, **body},
            headers=headers[owner],
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]

    earlier = await side_chat({"up_to_response_id": "resp_first"})
    latest = await side_chat({})
    # A side chat stored before the anchor existed, or started without a response, has no label.
    legacy = store.create_conversation(
        agent_id=agent["id"],
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: parent.id},
        side_chat_parent_id=parent.id,
    )

    listed = await auth_client.get(f"/v1/sessions/{parent.id}/side_chats", headers=headers[owner])
    assert listed.status_code == 200, listed.text
    anchors = {row["id"]: row["source_response_id"] for row in listed.json()["data"]}
    assert anchors == {earlier: "resp_first", latest: None, legacy.id: None}
    for viewer in (headers[reader], {}):
        hidden = await auth_client.get(f"/v1/sessions/{parent.id}/side_chats", headers=viewer)
        assert hidden.status_code == 200, hidden.text
        assert hidden.json()["data"] == []


async def _side_chat_ids(client: httpx.AsyncClient, parent_id: str, **kwargs: Any) -> set[str]:
    """Every side chat listed for *parent_id*, one per page."""
    listed: set[str] = set()
    after = None
    while True:
        params = {"limit": 1, **({"after": after} if after else {})}
        response = await client.get(
            f"/v1/sessions/{parent_id}/side_chats", params=params, **kwargs
        )
        assert response.status_code == 200, response.text
        page = response.json()
        # Pagination only ever names the side chats this page returned.
        assert {page["first_id"], page["last_id"]} <= {row["id"] for row in page["data"]} | {None}
        listed.update(row["id"] for row in page["data"])
        if not page["has_more"]:
            return listed
        after = page["last_id"]


@pytest.mark.asyncio
async def test_side_chats_are_listed_for_their_parent_on_every_device(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A parent's side chats, generic and Codex, are listed page by page."""
    agent = await create_test_agent(client)
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(agent_id=agent["id"])
    other_parent = store.create_conversation(agent_id=agent["id"])

    async def fork(source_id: str, body: dict[str, Any]) -> dict:
        response = await client.post(f"/v1/sessions/{source_id}/fork", json=body)
        assert response.status_code == 201, response.text
        return response.json()

    async def codex_child(data: dict[str, str]) -> str:
        response = await client.post(
            f"/v1/sessions/{parent.id}/events",
            json={"type": "external_codex_subagent_start", "data": data},
        )
        assert response.status_code == 202, response.text
        return response.json()["child_session_id"]

    # Created through a dashed spelling of the parent's id; listed through either.
    dashed_parent = str(uuid.UUID(hex=parent.id))
    side_chat = await fork(dashed_parent, {"side_chat": True})
    another_side_chat = await fork(parent.id, {"side_chat": True})
    other_side_chat = await fork(other_parent.id, {"side_chat": True})
    plain_fork = await fork(parent.id, {})
    codex_side_chat = await codex_child(
        {"thread_id": "thread_side", "agent_nickname": "Side chat"}
    )
    await codex_child({"thread_id": "thread_worker", "agent_nickname": "Worker"})
    # A Codex side chat that ended stays listed, so its transcript stays readable.
    store.set_labels(codex_side_chat, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})

    expected = {side_chat["id"], another_side_chat["id"], codex_side_chat}
    assert await _side_chat_ids(client, parent.id) == expected
    snapshot = await client.get(f"/v1/sessions/{side_chat['id']}")
    assert snapshot.json()["side_chat_parent_id"] == parent.id
    assert await _side_chat_ids(client, dashed_parent) == expected
    sidebar = await client.get("/v1/sessions")
    assert sidebar.status_code == 200, sidebar.text
    sidebar_ids = {row["id"] for row in sidebar.json()["data"]}
    assert plain_fork["id"] in sidebar_ids
    assert not sidebar_ids & {side_chat["id"], another_side_chat["id"], other_side_chat["id"]}


@pytest.mark.asyncio
async def test_only_the_owner_starts_and_lists_side_chats(
    auth_client: httpx.AsyncClient,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editors, readers and admins of a shared parent can't start side chats or see the owner's."""
    owner, editor, reader = "owner@example.com", "editor@example.com", "reader@example.com"
    admin = "admin@example.com"
    headers = {user: {"X-Forwarded-Email": user} for user in (owner, editor, reader, admin)}
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agent = await create_test_agent(client, name="side-chat-privacy")
    parent = store.create_conversation(agent_id=agent["id"], harness_override="codex-native")
    for user in (owner, editor, reader, RESERVED_USER_PUBLIC):
        permissions.ensure_user(user)
    permissions.ensure_user(admin, is_admin=True)
    permissions.grant(owner, parent.id, LEVEL_OWNER)
    permissions.grant(editor, parent.id, LEVEL_EDIT)
    permissions.grant(reader, parent.id, LEVEL_READ)
    permissions.grant(RESERVED_USER_PUBLIC, parent.id, LEVEL_READ)

    async def fork(user: str, body: dict[str, Any]) -> httpx.Response:
        return await auth_client.post(
            f"/v1/sessions/{parent.id}/fork", json=body, headers=headers[user]
        )

    for user in (editor, reader, admin):
        refused = await fork(user, {"side_chat": True})
        assert refused.status_code == 403, refused.text
    # A Codex /side typed in the web composer starts a side chat too.
    side_command = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "/side why?"}]},
        },
        headers=headers[editor],
    )
    assert side_command.status_code == 403, side_command.text
    # A plain text block counts as /side too.
    smuggled = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "text", "text": "/side why?"}]},
        },
        headers=headers[editor],
    )
    assert smuggled.status_code == 403, smuggled.text
    # Older executors interpret a lone text attachment as /side too.
    attached = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "filename": "note.txt",
                        "file_data": "data:text/plain;base64,L3NpZGUgd2h5Pw==",
                    }
                ],
            },
        },
        headers=headers[editor],
    )
    assert attached.status_code == 403, attached.text
    malformed = json.loads(attached.request.content)
    malformed["data"]["content"].insert(0, {"type": "input_text", "text": True})
    refused = await auth_client.post(
        f"/v1/sessions/{parent.id}/events", json=malformed, headers=headers[editor]
    )
    assert refused.status_code == 403, refused.text
    assert await _side_chat_ids(auth_client, parent.id, headers=headers[owner]) == set()

    # Reject before forwarding, including when the owner's runner is older.
    for attachment in (
        {"type": "input_file", "file_id": "unresolved-file"},
        {"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="},
    ):
        refused = await auth_client.post(
            f"/v1/sessions/{parent.id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "/side explain this"}, attachment],
                },
            },
            headers=headers[owner],
        )
        assert refused.status_code == 400, refused.text
        assert "attachments" in refused.json()["error"]["message"]
    uploaded = await auth_client.post(
        f"/v1/sessions/{parent.id}/resources/files",
        files={"file": ("note.txt", b"/side why?", "text/plain")},
        headers=headers[editor],
    )
    assert uploaded.status_code == 201, uploaded.text

    def unexpected_attachment_read(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("ordinary messages must not read attachments during the side-chat check")

    with monkeypatch.context() as patch:
        patch.setattr(
            "omnigent.server.routes.sessions.routes_events._resolve_message_content",
            unexpected_attachment_read,
        )
        for content in (
            [
                {"type": "input_text", "text": "Read this file"},
                {"type": "input_file", "file_id": uploaded.json()["id"]},
            ],
            [{"type": "input_image", "file_id": uploaded.json()["id"]}],
        ):
            ordinary = await auth_client.post(
                f"/v1/sessions/{parent.id}/events",
                json={"type": "message", "data": {"role": "user", "content": content}},
                headers=headers[editor],
            )
            assert ordinary.status_code == 202, ordinary.text
    for block_type in ("input_file", "input_image"):
        referenced = await auth_client.post(
            f"/v1/sessions/{parent.id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": block_type, "file_id": uploaded.json()["id"]}],
                },
            },
            headers=headers[editor],
        )
        assert referenced.status_code == (403 if block_type == "input_file" else 202), (
            referenced.text
        )
    # Ordinary text attachments remain messages for collaborators.
    ordinary = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "filename": "note.txt",
                        "file_data": "data:text/plain;base64,aGVsbG8=",
                    }
                ],
            },
        },
        headers=headers[editor],
    )
    assert ordinary.status_code == 202, ordinary.text
    # Ordinary forks still need only read access.
    assert (await fork(reader, {})).status_code == 201
    started = await fork(owner, {"side_chat": True})
    assert started.status_code == 201, started.text
    registered = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread_side", "agent_nickname": "Side chat"},
        },
        headers=headers[owner],
    )
    assert registered.status_code == 202, registered.text
    # An editor cannot register a side chat directly either.
    forged = await auth_client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread_forged", "agent_nickname": "Side chat"},
        },
        headers=headers[editor],
    )
    assert forged.status_code == 403, forged.text

    async def snapshot(user: str) -> dict[str, Any]:
        response = await auth_client.get(f"/v1/sessions/{parent.id}", headers=headers[user])
        assert response.status_code == 200, response.text
        return response.json()

    # The PR panel reads this as the session-owner signal too, so it must stay is_session_owner.
    assert (await snapshot(owner))["side_chat_allowed"] is True
    # An admin sees owner level but, without the owner grant, no side chats.
    assert (await snapshot(admin))["permission_level"] == LEVEL_OWNER
    for user in (editor, reader, admin):
        assert (await snapshot(user))["side_chat_allowed"] is False

    assert await _side_chat_ids(auth_client, parent.id, headers=headers[owner]) == {
        started.json()["id"],
        registered.json()["child_session_id"],
    }
    for user in (editor, reader, admin):
        assert await _side_chat_ids(auth_client, parent.id, headers=headers[user]) == set()
    # A signed-out viewer of the public parent gets none either.
    assert await _side_chat_ids(auth_client, parent.id) == set()

    # A Codex sub-agent the editor started, with its own owner grant, still
    # belongs to the parent's owner, and so does a side chat opened from it.
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent.id,
        agent_id=agent["id"],
        harness_override="codex-native",
    )
    permissions.grant(editor, child.id, LEVEL_OWNER)
    nested = await auth_client.post(
        f"/v1/sessions/{child.id}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread_nested", "agent_nickname": "Side chat"},
        },
        headers=headers[owner],
    )
    assert nested.status_code == 202, nested.text
    assert await _side_chat_ids(auth_client, child.id, headers=headers[owner]) == {
        nested.json()["child_session_id"]
    }
    assert await _side_chat_ids(auth_client, child.id, headers=headers[editor]) == set()

    # The session's own runner registers its side chats, whoever it signs in as.
    token = "side-chat-runner-token"
    bound = store.create_conversation(
        agent_id=agent["id"],
        harness_override="codex-native",
        runner_id=token_bound_runner_id(token),
    )
    permissions.grant(owner, bound.id, LEVEL_OWNER)
    permissions.grant(editor, bound.id, LEVEL_EDIT)
    from_runner = await auth_client.post(
        f"/v1/sessions/{bound.id}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread_runner", "agent_nickname": "Side chat"},
        },
        headers={**headers[editor], RUNNER_TUNNEL_TOKEN_HEADER: token},
    )
    assert from_runner.status_code == 202, from_runner.text
    assert await _side_chat_ids(auth_client, bound.id, headers=headers[owner]) == {
        from_runner.json()["child_session_id"]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source_workspace", [None, "/workspace"])
async def test_runnerless_side_chat_preserves_source_workspace_requirement(
    client: httpx.AsyncClient, db_uri: str, source_workspace: str | None
) -> None:
    agent = await create_test_agent(client)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(agent_id=agent["id"], workspace=source_workspace)

    response = await client.post(f"/v1/sessions/{source.id}/fork", json={"side_chat": True})

    assert response.status_code == 201, response.text
    child_id = response.json()["id"]
    needs_workspace = source_workspace is not None
    labels = response.json()["labels"]
    assert labels[SIDE_CHAT_LABEL_KEY] == "1"
    assert labels[SIDE_CHAT_SOURCE_LABEL_KEY] == source.id
    assert labels.get(FORK_SOURCE_LABEL_KEY) == (source.id if needs_workspace else None)
    connectivity = store.get_session_connectivity([child_id])[child_id]
    assert connectivity.runner_id is None
    assert connectivity.host_id is None
    assert connectivity.needs_workspace is needs_workspace

    snapshot = await client.get(f"/v1/sessions/{child_id}")
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["runner_online"] is not needs_workspace
    health = await client.get("/health", params={"session_ids": child_id})
    assert health.status_code == 200, health.text
    assert health.json()["sessions"][child_id]["runner_online"] is not needs_workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("project_state", ["none", "missing", "owned", "missing-human"])
async def test_fork_session_happy_path(
    monkeypatch: pytest.MonkeyPatch, project_state: str, db_uri: str
) -> None:
    """POST /sessions/{id}/fork returns 201 and binds the fork to the
    source's own agent row (no copy within one user).

    Verifies that the route clones the source agent, calls
    fork_conversation with the cloned agent_id, applies runner
    affinity, and returns the correct response shape. A wrong
    response shape or missing agent clone breaks clients that
    reconfigure the forked agent independently.
    """
    conv = _make_conversation()
    items = [
        _make_item("9980c8a9248139f14f4165e5d53088aa", "Hello"),
        _make_item("0fd4e86b2daa009cd9929641dbd7dab6", "World"),
    ]
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={"e9f8f58523cec9a57d3bdf93be543e8c": items},
    )
    agent_store = _AgentStore(
        agents={
            "087b7cb7ac30abf4debfaa578d052ec6": Agent(
                id="087b7cb7ac30abf4debfaa578d052ec6",
                created_at=1,
                name="test-agent",
                bundle_location="087b7cb7ac30abf4debfaa578d052ec6/fakehash",
                version=1,
                description="A test agent",
            ),
        }
    )
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omnigent.server.feature_flags import resolve_feature_flags

    scope_project = "e" * 32 if project_state in {"missing", "owned"} else None
    if project_state == "missing-human":
        conv.project_id = "e" * 32
    projects = SqlAlchemyProjectStore(db_uri) if project_state == "owned" else None
    if projects is not None:
        projects.create("e" * 32, "Owned project", None)
    app = _build_app(conv_store, agent_store=agent_store, project_store=projects)
    if scope_project:
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        app.state.agent_session_scope = SimpleNamespace(
            project_for_create=Mock(return_value=scope_project)
        )
    client = TestClient(app)
    original_resolver = create_validation.resolve_project_session_create
    chokepoint_calls = 0

    async def _recording_resolver(**kwargs: Any) -> Any:
        nonlocal chokepoint_calls
        chokepoint_calls += 1
        return await original_resolver(**kwargs)

    monkeypatch.setattr(create_validation, "resolve_project_session_create", _recording_resolver)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"title": "My Fork"},
        headers={RUNNER_TUNNEL_TOKEN_HEADER: "local-token"} if scope_project else {},
    )

    if project_state == "missing":
        assert resp.status_code == 404, resp.text
        assert not conv_store.fork_calls
        app.state.agent_session_scope.project_for_create.assert_called_once()
        return

    assert resp.status_code == 201, f"Expected 201 Created, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["id"] == "c538360473d41c84c1eee13918fbeca0"
    # The fork shares the source's agent row.
    assert body["agent_id"] == "087b7cb7ac30abf4debfaa578d052ec6"
    assert body["status"] == "idle", "Freshly forked session should be idle"
    # 2 items copied from the source — proves the store's items were
    # included in the response, not an empty list.
    assert len(body["items"]) == 2, f"Expected 2 items (matching source), got {len(body['items'])}"
    # Verify item content survived the copy — if the route returns empty
    # shells the client loses conversation history.
    item_texts = [
        part["text"]
        for item in body["items"]
        for part in item.get("data", {}).get("content", [])
        if part.get("type") == "input_text"
    ]
    assert item_texts == ["Hello", "World"], (
        f"Copied items should preserve content and order, got {item_texts}"
    )
    assert body["title"] == "My Fork"
    assert chokepoint_calls == 1
    assert body["project_id"] == (scope_project if project_state == "owned" else None)
    if scope_project:
        app.state.agent_session_scope.project_for_create.assert_called_once()

    assert len(agent_store.create_calls) == 0, "A fork must not create agent rows"

    # Exactly 1 store fork — more means the route called fork_conversation
    # multiple times; 0 means it never forked.
    assert len(conv_store.fork_calls) == 1
    fork_call = conv_store.fork_calls[0]
    assert fork_call["project_id"] == body["project_id"]
    assert fork_call["source"] == "e9f8f58523cec9a57d3bdf93be543e8c"
    assert fork_call["title"] == "My Fork"
    # No copy: the store is asked to bind the existing agent.
    assert fork_call["cloned_agent_bundle_location"] is None
    assert fork_call["agent_id"] == "087b7cb7ac30abf4debfaa578d052ec6"


@pytest.mark.asyncio
async def test_normal_fork_of_side_chat_drops_sidebar_hiding_label() -> None:
    """Promoting a side chat creates a normal session visible in the sidebar."""
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    conv = _make_conversation(labels={SIDE_CHAT_LABEL_KEY: "1"})
    conv_store = _ConversationStore(conversations={source_id: conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post(f"/v1/sessions/{source_id}/fork", json={})

    assert resp.status_code == 201, resp.text
    assert SIDE_CHAT_LABEL_KEY not in resp.json()["labels"]


@pytest.mark.asyncio
async def test_fork_session_shares_source_file_blob_without_copying_bytes() -> None:
    """A fork creates its own file rows but SHARES the source's blob.

    The store gets the old→new id map so copied items reference the fork's
    rows; each fork row's blob_key points at the source's blob, so no bytes
    are duplicated. Without a fork-owned row the fork's session-scoped file
    endpoints 404 for every attachment the copied items reference.
    """
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    src_file_id = "aa11bb22cc33dd44ee55ff6677889900"
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={source_id: conv},
        items_by_conv={source_id: [_make_item("9980c8a9248139f14f4165e5d53088aa", "Hello")]},
    )
    file_store = _FileStore(
        files={
            src_file_id: StoredFile(
                id=src_file_id,
                created_at=1,
                filename="photo.png",
                bytes=4,
                content_type="image/png",
                session_id=source_id,
                blob_key=src_file_id,
            ),
        }
    )
    artifact_store = _ArtifactStore(blobs={src_file_id: b"\x89PNG"})
    client = TestClient(
        _build_app(conv_store, file_store=file_store, artifact_store=artifact_store)
    )

    resp = client.post(f"/v1/sessions/{source_id}/fork", json={})

    assert resp.status_code == 201, resp.text
    fork_id = resp.json()["id"]

    # The store fork received the complete old→new mapping.
    file_id_map = conv_store.fork_calls[0]["file_id_map"]
    assert set(file_id_map) == {src_file_id}
    new_file_id = file_id_map[src_file_id]
    assert new_file_id != src_file_id

    # The fork row is its own (fork-scoped, fresh id) but points at the
    # SOURCE's blob — metadata preserved, no bytes duplicated.
    copied = file_store.files[new_file_id]
    assert copied.session_id == fork_id
    assert copied.filename == "photo.png"
    assert copied.bytes == 4
    assert copied.content_type == "image/png"
    assert copied.blob_key == src_file_id

    # No new blob was written: the artifact store still holds exactly the
    # one source blob, and both the source row and blob are untouched.
    assert set(artifact_store.blobs) == {src_file_id}
    assert artifact_store.blobs[src_file_id] == b"\x89PNG"
    assert file_store.files[src_file_id].session_id == source_id


@pytest.mark.asyncio
async def test_fork_copies_all_file_rows_without_probing_blobs() -> None:
    """The fork carries every source file row as pure metadata — no per-file
    artifact-store probe (an S3 HEAD / Volumes stat is real per-fork latency).

    A source file whose blob is already gone still gets a fork row; it 404s on
    read exactly as the source already does, so probing would only trade
    latency for the same outcome. Forking never fails on a deleted file.
    """
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    live_file_id = "aa11bb22cc33dd44ee55ff6677889900"
    gone_file_id = "bb22cc33dd44ee55ff66778899001122"
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={source_id: conv})
    file_store = _FileStore(
        files={
            live_file_id: StoredFile(
                id=live_file_id,
                created_at=1,
                filename="kept.png",
                bytes=4,
                content_type="image/png",
                session_id=source_id,
            ),
            gone_file_id: StoredFile(
                id=gone_file_id,
                created_at=1,
                filename="lost.png",
                bytes=4,
                content_type="image/png",
                session_id=source_id,
            ),
        }
    )
    # Only the live file has a blob; the fork must not probe either way.
    artifact_store = _ArtifactStore(blobs={live_file_id: b"\x89PNG"})
    client = TestClient(
        _build_app(conv_store, file_store=file_store, artifact_store=artifact_store)
    )

    resp = client.post(f"/v1/sessions/{source_id}/fork", json={})

    assert resp.status_code == 201, resp.text
    # Both source files are mapped and copied — no probe-driven skipping.
    file_id_map = conv_store.fork_calls[0]["file_id_map"]
    assert set(file_id_map) == {live_file_id, gone_file_id}
    fork_id = resp.json()["id"]
    fork_owned = sorted(f.filename for f in file_store.files.values() if f.session_id == fork_id)
    assert fork_owned == ["kept.png", "lost.png"]
    # The fork touched the artifact store zero times (no bytes moved, no HEADs).
    assert artifact_store.exists_calls == 0
    assert set(artifact_store.blobs) == {live_file_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("side_chat", [False, True])
@pytest.mark.parametrize(
    "approval_label", [None, PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY]
)
async def test_fork_session_run_config_overrides_pass_through(
    side_chat: bool, approval_label: str | None
) -> None:
    """The dialog's model / effort / launch-args picks reach the store as
    explicit overrides with their set-flags on.

    Omitting these fields must leave the store on the inherit path
    (``override_*_set=False``), so the flags gate on the request having sent
    each field — a regression here would either drop a user's pick or clobber
    an inherited value the user never touched.
    """
    conv = _make_conversation()
    if approval_label:
        conv.labels[approval_label] = "1"
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={
            "side_chat": side_chat,
            "model_override": "opus",
            "reasoning_effort": "high",
            "terminal_launch_args": ["--permission-mode", "auto"],
        },
    )

    if approval_label:
        assert resp.status_code == 400, resp.text
        assert conv_store.fork_calls == []
        return

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["override_model_override_set"] is True
    assert fork_call["override_model_override"] == "opus"
    assert fork_call["override_reasoning_effort_set"] is True
    assert fork_call["override_reasoning_effort"] == "high"
    assert fork_call["override_terminal_launch_args_set"] is True
    assert fork_call["override_terminal_launch_args"] == ["--permission-mode", "auto"]
    # Explicit launch args ⇒ drop the source's copied mode labels so a stale
    # permission-mode label can't shadow the freshly chosen mode.
    assert "omnigent.claude_native.permission_mode" in fork_call["dropped_label_keys"]
    # The pick itself becomes the fork's recorded mode.
    assert fork_call["extra_labels"]["omnigent.claude_native.permission_mode"] == "auto"


@pytest.mark.asyncio
async def test_fork_session_run_config_omitted_inherits() -> None:
    """A fork with no run-config fields leaves every override unset, so the
    store keeps today's inherit behavior (and drops no mode labels)."""
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["override_model_override_set"] is False
    assert fork_call["override_reasoning_effort_set"] is False
    assert fork_call["override_terminal_launch_args_set"] is False
    # Lifecycle attribution and the send time always drop; run-config labels still inherit.
    assert fork_call["dropped_label_keys"] == frozenset(
        {FACTORY_STARTED_BY_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY, SENT_AT_LABEL}
    )


@pytest.mark.asyncio
async def test_fork_session_run_config_clear_aliases() -> None:
    """A "default" model/effort (the picker's Default row) reaches the store as
    a cleared override — set-flag on, value None — resetting the fork to the
    bound agent's default rather than inheriting the source's."""
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"model_override": "default", "reasoning_effort": "default"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["override_model_override_set"] is True
    assert fork_call["override_model_override"] is None
    assert fork_call["override_reasoning_effort_set"] is True
    assert fork_call["override_reasoning_effort"] is None


@pytest.mark.asyncio
async def test_fork_session_400_invalid_model_override() -> None:
    """A shell-/flag-shaped model id is rejected before any fork happens."""
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"model_override": "--rm -rf"},
    )

    assert resp.status_code == 400, f"got {resp.status_code}: {resp.text}"
    assert conv_store.fork_calls == [], "No fork should happen on a bad model override"


@pytest.mark.asyncio
async def test_fork_session_up_to_response_id_passes_through_and_truncates() -> None:
    """``up_to_response_id`` reaches the store and the response is truncated.

    The route must forward the request field to
    ``fork_conversation`` verbatim — dropping it would silently fork
    the full history — and the returned session must contain only the
    items up to the selected response.
    """
    conv = _make_conversation()
    items = [
        _make_item("9980c8a9248139f14f4165e5d53088aa", "Q1", response_id="resp_001"),
        _make_item("0fd4e86b2daa009cd9929641dbd7dab6", "A1", response_id="resp_001"),
        _make_item("8b30166735242c192258d4974f662a5f", "Q2", response_id="resp_002"),
    ]
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={"e9f8f58523cec9a57d3bdf93be543e8c": items},
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"up_to_response_id": "resp_001"},
    )

    assert resp.status_code == 201, f"Expected 201 Created, got {resp.status_code}: {resp.text}"
    # The route forwarded the truncation point to the store — None here
    # means the request field was dropped and the fork copied everything.
    assert conv_store.fork_calls[0]["up_to_response_id"] == "resp_001"
    # An ordinary fork is no continuation: it keeps history and picks no id.
    assert {
        key: conv_store.fork_calls[0][key]
        for key in ("before_item_id", "copy_items", "continue_source", "conversation_id")
    } == {
        "before_item_id": None,
        "copy_items": True,
        "continue_source": False,
        "conversation_id": None,
    }
    body = resp.json()
    # Only resp_001's two items survive the truncation; msg_3 (resp_002)
    # appearing means the store ignored the cutoff.
    assert [item["response_id"] for item in body["items"]] == ["resp_001", "resp_001"], (
        f"Fork should contain only resp_001 items, got {body['items']!r}"
    )


@pytest.mark.asyncio
async def test_fork_response_is_bounded_to_newest_item_page() -> None:
    """The 201 body must not carry the whole copied transcript.

    The fork dialog blocks on this response and uses only the clone's id,
    so a body that ships every copied item makes the user's wait scale
    with history size (tens of MB for a long session). Like the
    GET-session snapshot, the route returns the newest item page in
    chronological order.
    """
    conv = _make_conversation()
    items = [
        _make_item(f"{index:032x}", f"turn {index}", response_id=f"resp_{index:03d}")
        for index in range(150)
    ]
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={"e9f8f58523cec9a57d3bdf93be543e8c": items},
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201 Created, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(body["items"]) == 100, (
        f"fork response must carry at most one item page (100), got "
        f"{len(body['items'])} of 150 copied items — a full-transcript body "
        f"makes the user-blocked fork response scale with source size"
    )
    texts = [
        part["text"]
        for item in body["items"]
        for part in item.get("data", {}).get("content", [])
        if part.get("type") == "input_text"
    ]
    assert texts[0] == "turn 50" and texts[-1] == "turn 149", (
        f"fork response should carry the NEWEST page in chronological order, "
        f"got first={texts[0]!r} last={texts[-1]!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("side_chat", [False, True])
async def test_fork_session_400_unknown_up_to_response_id(side_chat: bool) -> None:
    """An ``up_to_response_id`` matching no response returns 400.

    The store raises ValueError for an unknown response id (stale
    client state); the route must surface it as ``invalid_input``
    rather than a 500 or a silent full-history fork.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Q1")
            ]
        },
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"up_to_response_id": "resp_nope", "side_chat": side_chat},
    )

    assert resp.status_code == 400, (
        f"Expected 400 for unknown response id, got {resp.status_code}: {resp.text}"
    )
    error = resp.json().get("error", {})
    assert error.get("code") == "invalid_input", f"Expected 'invalid_input', got {error}"


@pytest.mark.asyncio
async def test_fork_session_404_missing_source() -> None:
    """POST /sessions/{id}/fork returns 404 when source doesn't exist.

    If the route silently creates an empty fork instead of 404, the
    client loses the original conversation's context.
    """
    store = _ConversationStore(conversations={})
    client = TestClient(_build_app(store))

    resp = client.post("/v1/sessions/5eca720dc2bc6cdc3a99028d7bd0f917/fork", json={})

    # The route should return 404, not 500 or 201.
    assert resp.status_code == 404, (
        f"Expected 404 for missing source, got {resp.status_code}: {resp.text}"
    )
    # Verify the error body contains a structured error so clients can
    # distinguish "not found" from generic failures.
    error = resp.json().get("error", {})
    assert error.get("code") == "not_found", f"Expected error code 'not_found', got {error}"


@pytest.mark.asyncio
async def test_fork_session_promotes_sub_agent() -> None:
    """POST /sessions/{id}/fork accepts a sub-agent source.

    Forking a sub-agent is how it is promoted to a top-level session:
    the store always builds the fork parentless, so the copy reaches the
    sidebar and outlives the parent. The route must not reject the
    source for being a child.
    """
    conv = _make_conversation(kind="sub_agent")
    store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, (
        f"Expected 201 promoting a sub-agent, got {resp.status_code}: {resp.text}"
    )
    assert len(store.fork_calls) == 1, f"Expected one fork call, got {store.fork_calls}"


@pytest.mark.asyncio
async def test_fork_session_sub_agent_replaces_presentation_labels() -> None:
    """Promoting a sub-agent recomputes the fork's UI-mode labels.

    A sub-agent carries a wrapper label marking it as somebody's child
    (no terminal of its own — the parent owns the tmux pane). Copying
    that onto a top-level fork would strand it in a child's UI mode, so
    the route supplies the labels for the harness the fork actually
    binds — here an SDK agent, i.e. plain chat (``{}``).
    """
    conv = _make_conversation(kind="sub_agent")
    store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    # None would mean "keep the source's labels" — the child's wrapper.
    assert store.fork_calls[0]["presentation_labels"] == {}, (
        "Promoting a sub-agent must replace its UI-mode labels, got "
        f"{store.fork_calls[0]['presentation_labels']!r}"
    )


def _make_child(conv_id: str, title: str, live_status: str, created_at: int = 1) -> Conversation:
    """
    Build a sub-agent child of the default source conversation.

    :param conv_id: Child conversation id.
    :param title: Sub-agent title, ``"{agent}:{session_name}"``.
    :param live_status: Relay status, e.g. ``"running"`` or ``"idle"``.
    :param created_at: Creation epoch seconds.
    :returns: A ``kind="sub_agent"`` Conversation parented to the source.
    """
    return _make_conversation(
        conv_id=conv_id,
        title=title,
        kind="sub_agent",
        parent_conversation_id=_SOURCE_ID,
        live_status=live_status,
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_fork_notes_sub_agents_still_running_under_the_source() -> None:
    """A fork of a session with in-flight sub-agents ends with a notice naming them.

    A fork never adopts the source's children, so their results and wake
    notices keep landing in the source's inbox while the fork's copied
    dispatch receipts still promise them here. The fork's history must
    therefore tell both readers which sub-agents stayed behind and where
    their results go: a hidden ``is_meta`` user message the agent replays,
    then a visible info notice. The notice must come last — a history that
    ends on a user message is resumed by the runner as an unanswered turn.
    """
    source = _make_conversation()
    running = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:long-task", "running")
    waiting = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f802", "reviewer:approval", "waiting")
    finished = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f803", "worker:done", "idle")
    store = _ConversationStore(
        conversations={conv.id: conv for conv in (source, running, waiting, finished)},
        items_by_conv={source.id: [_make_item("msg_a", "send the worker its task")]},
    )
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_id = resp.json()["id"]
    assert [conv_id for conv_id, _ in store.append_calls] == [fork_id], (
        f"Expected one append onto the fork, got {store.append_calls}"
    )
    copied, agent_note, notice = store._items[fork_id]
    assert copied.id == "msg_a", "the copied history must precede the notices"

    assert agent_note.type == "message" and isinstance(agent_note.data, MessageData)
    assert agent_note.data.role == "user" and agent_note.data.is_meta
    assert agent_note.created_by is None
    agent_text = agent_note.data.content[0]["text"]
    assert agent_text.startswith(
        "[System: forked while 2 sub-agents were still running — "
        "they stay with the original session]\n"
    ), agent_text

    assert notice.type == "error" and isinstance(notice.data, ErrorData)
    assert notice.data.level == "info"
    assert notice.data.code == FORK_SOURCE_SUBAGENTS_RUNNING_CODE
    assert notice.data.title == "2 sub-agents stayed with the original session"
    assert notice.data.remediation is not None and source.id in notice.data.remediation
    assert notice.response_id == agent_note.response_id

    for text in (agent_text, notice.data.cause or ""):
        for expected in (
            source.id,
            running.id,
            waiting.id,
            "worker:long-task",
            "reviewer:approval",
        ):
            assert expected in text, f"must mention {expected!r}: {text}"
        assert finished.id not in text and "worker:done" not in text, (
            f"a finished child must not be reported as running: {text}"
        )
    # The response snapshot already carries both, so the client that navigates
    # into the fork sees the notice without a refetch.
    snapshot_items = resp.json()["items"]
    assert snapshot_items[-2]["data"]["content"][0]["text"] == agent_text
    assert snapshot_items[-1]["data"]["code"] == FORK_SOURCE_SUBAGENTS_RUNNING_CODE
    assert snapshot_items[-1]["data"]["level"] == "info"


@pytest.mark.asyncio
async def test_fork_notes_a_sub_agent_that_finishes_during_the_copy() -> None:
    """The running set is read before the copy, so a child finishing meanwhile is still noted.

    Its result went to the source either way, and the fork's copied receipt
    still promises it here; reading the children after the copy would miss it.
    """
    source = _make_conversation()
    running = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:long-task", "running")
    store = _ConversationStore(
        conversations={source.id: source, running.id: running},
        items_by_conv={source.id: [_make_item("msg_a", "send the worker its task")]},
    )
    store.finish_children_during_fork = True
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    assert running.live_status == "idle", "the stub must have finished the child during the copy"
    _, _, notice = store._items[resp.json()["id"]]
    assert notice.type == "error" and isinstance(notice.data, ErrorData)
    assert running.id in (notice.data.cause or "")


@pytest.mark.asyncio
async def test_fork_notes_a_sub_agent_dispatched_during_the_copy() -> None:
    """The running set is read again after the copy, so a child appearing meanwhile is noted.

    The stub only adds the child row during the copy; the second read is what
    this pins, the receipt that such a child leaves in the copied history is
    not modelled here.
    """
    source = _make_conversation()
    before = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:first", "running")
    during = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f802", "worker:second", "running")
    store = _ConversationStore(
        conversations={source.id: source, before.id: before},
        items_by_conv={source.id: [_make_item("msg_a", "send the workers their tasks")]},
    )
    store.spawn_child_during_fork = during
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    _, agent_note, notice = store._items[resp.json()["id"]]
    assert isinstance(agent_note.data, MessageData) and isinstance(notice.data, ErrorData)
    assert notice.data.title == "2 sub-agents stayed with the original session"
    for text in (agent_note.data.content[0]["text"], notice.data.cause or ""):
        assert before.id in text and during.id in text, text
        assert text.index(before.id) < text.index(during.id), "children keep dispatch order"


@pytest.mark.asyncio
async def test_fork_omits_a_sub_agent_created_after_its_newest_copied_item() -> None:
    """A child dispatched after the copy finished is not named, even on a full fork.

    The fork holds no receipt for it, so the note would describe context the
    fork's agent never saw. The copied items keep the source's timestamps,
    so the newest copied item marks the fork point.
    """
    source = _make_conversation()
    before = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:first", "running", 5)
    later = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f802", "worker:late", "running", 50)
    store = _ConversationStore(
        conversations={source.id: source, before.id: before},
        items_by_conv={
            source.id: [_make_item("msg_a", "send the worker its task", created_at=10)]
        },
    )
    store.spawn_child_during_fork = later
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    _, agent_note, notice = store._items[resp.json()["id"]]
    assert isinstance(agent_note.data, MessageData) and isinstance(notice.data, ErrorData)
    assert notice.data.title == "1 sub-agent stayed with the original session"
    for text in (agent_note.data.content[0]["text"], notice.data.cause or ""):
        assert before.id in text and later.id not in text, text


@pytest.mark.asyncio
async def test_fork_keeps_the_pre_copy_sub_agents_when_the_re_list_fails() -> None:
    """A failed re-list after the copy still notes the children read before it."""
    source = _make_conversation()
    running = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:long-task", "running")
    store = _ConversationStore(
        conversations={source.id: source, running.id: running},
        items_by_conv={source.id: [_make_item("msg_a", "send the worker its task")]},
    )
    store.fail_child_reads_after_fork = True
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    _, _, notice = store._items[resp.json()["id"]]
    assert isinstance(notice.data, ErrorData) and running.id in (notice.data.cause or "")


@pytest.mark.asyncio
async def test_truncated_fork_notes_only_sub_agents_its_history_dispatched() -> None:
    """A fork cut before a dispatch does not hear about that child.

    Copied items keep the source's timestamps, so a child created after the
    newest copied item has no receipt in the fork and is left out; one
    created before it is still named.
    """
    source = _make_conversation()
    early = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:first", "running", 5)
    late = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f802", "worker:second", "running", 15)
    store = _ConversationStore(
        conversations={conv.id: conv for conv in (source, early, late)},
        items_by_conv={
            source.id: [
                _make_item("msg_a", "first dispatch", response_id="resp_a", created_at=10),
                _make_item("msg_b", "second dispatch", response_id="resp_b", created_at=20),
            ]
        },
    )
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={"up_to_response_id": "resp_a"})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    copied, agent_note, notice = store._items[resp.json()["id"]]
    assert copied.id == "msg_a"
    assert isinstance(agent_note.data, MessageData) and isinstance(notice.data, ErrorData)
    for text in (agent_note.data.content[0]["text"], notice.data.cause or ""):
        assert early.id in text and "worker:first" in text, text
        assert late.id not in text and "worker:second" not in text, text
    assert notice.data.title == "1 sub-agent stayed with the original session"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["fail_child_reads", "fail_appends"])
async def test_fork_survives_a_failed_sub_agent_notice(fault: str) -> None:
    """A store fault while noting sub-agents never fails or orphans the fork.

    The fork already exists by the time the notice is attempted, so the route
    logs the fault and still returns the created fork with its copied history.
    """
    source = _make_conversation()
    running = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:long-task", "running")
    store = _ConversationStore(
        conversations={source.id: source, running.id: running},
        items_by_conv={source.id: [_make_item("msg_a", "send the worker its task")]},
    )
    setattr(store, fault, True)
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    assert [item.id for item in store._items[resp.json()["id"]]] == ["msg_a"]
    assert [item["id"] for item in resp.json()["items"]] == ["msg_a"]


@pytest.mark.asyncio
async def test_fork_still_writes_the_sub_agent_notice_when_the_label_delete_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed clone-directive delete costs only the native rebuild, never the notice.

    The delete runs before the note so a failed append can't leave a native
    fork cloning a transcript without it; that ordering must not let a
    failed delete hide the notice from the user as well. The fork is a
    claude-native one carrying both fork directives, so the delete is tried.
    """
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    )

    source = _make_conversation()
    running = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f801", "worker:long-task", "running")
    store = _ConversationStore(
        conversations={source.id: source, running.id: running},
        items_by_conv={source.id: [_make_item("msg_a", "send the worker its task")]},
    )
    store.fail_delete_label = True
    fork_conversation = store.fork_conversation

    def native_fork(*args: Any, **kwargs: Any) -> Conversation:
        fork = fork_conversation(*args, **kwargs)
        directives = {
            FORK_CARRY_HISTORY_LABEL_KEY: "1",
            FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY: "native-source-session",
        }
        return dataclasses.replace(fork, labels={**fork.labels, **directives})

    monkeypatch.setattr(store, "fork_conversation", native_fork)
    monkeypatch.setattr(routes_core, "_agent_canonical_harness", lambda agent: "claude-native")
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_id = resp.json()["id"]
    assert store.delete_label_calls == [(fork_id, FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)]
    copied, agent_note, notice = store._items[fork_id]
    assert copied.id == "msg_a"
    assert agent_note.data.is_meta is True
    assert notice.data.title == "1 sub-agent stayed with the original session"


@pytest.mark.asyncio
async def test_fork_adds_no_sub_agent_note_when_none_is_running() -> None:
    """Children that already finished leave the fork's copied history untouched."""
    source = _make_conversation()
    finished = _make_child("1a2b3c4d5e6f708192a3b4c5d6e7f803", "worker:done", "idle")
    never_reported = _make_conversation(
        conv_id="1a2b3c4d5e6f708192a3b4c5d6e7f804",
        title="worker:stale",
        kind="sub_agent",
        parent_conversation_id=source.id,
    )
    store = _ConversationStore(
        conversations={conv.id: conv for conv in (source, finished, never_reported)},
        items_by_conv={source.id: [_make_item("msg_a", "hello")]},
    )
    client = TestClient(_build_app(store))

    resp = client.post(f"/v1/sessions/{source.id}/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    assert store.append_calls == [], f"Expected no note, got {store.append_calls}"
    assert [item.id for item in store._items[resp.json()["id"]]] == ["msg_a"]


@pytest.mark.asyncio
async def test_fork_session_400_no_agent_binding() -> None:
    """POST /sessions/{id}/fork returns 400 when source has no agent_id.

    A conversation without an agent binding is not a session — the
    fork route must reject it so the client doesn't end up with an
    orphaned fork.
    """
    conv = _make_conversation(agent_id=None)
    store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    # 400 for invalid request (no agent binding).
    assert resp.status_code == 400, (
        f"Expected 400 for no agent binding, got {resp.status_code}: {resp.text}"
    )
    # Verify the error body explains the rejection reason so clients
    # can surface a meaningful message.
    error = resp.json().get("error", {})
    assert "agent" in error.get("message", "").lower(), (
        f"Error message should mention 'agent' binding, got: {error}"
    )


# ── Agent-switch on fork ─────────────────────────────────────────


class _StubLoadedSpec:
    """Minimal stand-in for ``LoadedAgent.spec`` exposing harness_kind.

    The route's ``_agent_provider_family`` / ``_agent_is_native`` only read
    ``spec.executor.harness_kind``; this real (not MagicMock) stub returns a
    controlled value so the family/native logic runs on a known harness.

    :param harness_kind: The harness id to expose, e.g. ``"claude-native"``.
    """

    def __init__(self, harness_kind: str) -> None:
        """:param harness_kind: Harness id, e.g. ``"claude_sdk"``."""

        class _Executor:
            def __init__(self, hk: str) -> None:
                self.harness_kind = hk

        self.executor = _Executor(harness_kind)


class _StubLoadedAgent:
    """Stand-in for ``AgentCache.load(...)`` result; carries ``.spec``."""

    def __init__(self, harness_kind: str) -> None:
        """:param harness_kind: Harness id to expose on the spec."""
        self.spec = _StubLoadedSpec(harness_kind)


class _StubAgentCache:
    """Agent cache stub mapping agent_id → harness_kind.

    :param harness_by_id: Map of agent_id → harness_kind to return from
        ``load``, e.g. ``{"087b7cb7ac30abf4debfaa578d052ec6": "claude_sdk"}``.
    """

    def __init__(self, harness_by_id: dict[str, str]) -> None:
        """:param harness_by_id: agent_id → harness_kind map."""
        self._harness = harness_by_id

    def load(
        self,
        agent_id: str,
        bundle_location: str,
        *,
        expand_env: bool = False,
    ) -> _StubLoadedAgent:
        """
        Return a loaded-agent stub for *agent_id*.

        :param agent_id: Agent id to resolve, e.g. ``"12c8c7631b209d1027416b4bf7604999"``.
        :param bundle_location: Ignored — the stub keys on agent_id.
        :param expand_env: Ignored — accepted to match the real
            ``AgentCache.load`` signature (this kwarg exists;
            callers pass ``expand_env=agent.session_id is None``). The
            stub returns a fixed harness regardless, but it must accept
            the kwarg or the call raises ``TypeError``, which
            ``_agent_is_native`` swallows and misreports the harness.
        :returns: A :class:`_StubLoadedAgent` with the mapped harness.
        :raises KeyError: If *agent_id* has no mapped harness (a test
            setup error — fail loud rather than silently treating the
            agent as unknown-family).
        """
        del bundle_location, expand_env
        return _StubLoadedAgent(self._harness[agent_id])


def _switch_agent_store() -> _AgentStore:
    """Build an agent store with a source agent and switchable targets.

    :returns: A store holding ``087b7cb7…`` (source), ``280d725b…``
        and ``44b4151dd6cdfed6ee19430832398e05`` (bindable built-ins), and
        ``a98bb825ebd41391c19637c58fe3c0b7`` (a session-scoped agent that is
        bindable once the caller can read the owning session).
    """
    return _AgentStore(
        agents={
            "087b7cb7ac30abf4debfaa578d052ec6": Agent(
                id="087b7cb7ac30abf4debfaa578d052ec6",
                created_at=1,
                name="source-agent",
                bundle_location="087b7cb7ac30abf4debfaa578d052ec6/hash",
                version=1,
            ),
            "280d725b404d2915f9e9d6cccce91303": Agent(
                id="280d725b404d2915f9e9d6cccce91303",
                created_at=1,
                name="claude-code",
                bundle_location="280d725b404d2915f9e9d6cccce91303/hash",
                version=1,
            ),
            "44b4151dd6cdfed6ee19430832398e05": Agent(
                id="44b4151dd6cdfed6ee19430832398e05",
                created_at=1,
                name="codex",
                bundle_location="44b4151dd6cdfed6ee19430832398e05/hash",
                version=1,
            ),
            "a98bb825ebd41391c19637c58fe3c0b7": Agent(
                id="a98bb825ebd41391c19637c58fe3c0b7",
                created_at=1,
                name="scoped",
                bundle_location="a98bb825ebd41391c19637c58fe3c0b7/hash",
                version=1,
                session_id="aef8aa8b6e9cf6eda406cb88cf33708c",
            ),
        }
    )


@pytest.mark.asyncio
async def test_fork_switch_binds_target_agent_bundle() -> None:
    """Switching agent clones the TARGET's bundle, not the source's.

    With ``agent_id`` set to a different built-in, the fork must clone
    that agent's bundle into the new session-scoped row. If the route
    cloned the source's bundle instead, the fork would run the wrong
    harness — defeating the switch.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hello")
            ]
        },
    )
    agent_store = _switch_agent_store()
    client = TestClient(_build_app(conv_store, agent_store=agent_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "44b4151dd6cdfed6ee19430832398e05"},
    )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    assert len(agent_store.create_calls) == 0
    fork_call = conv_store.fork_calls[0]
    # The fork binds the TARGET agent row itself; binding the source's would
    # launch the wrong harness.
    assert fork_call["agent_id"] == "44b4151dd6cdfed6ee19430832398e05"
    assert fork_call["cloned_agent_bundle_location"] is None


@pytest.mark.asyncio
async def test_fork_of_a_removed_agent_needs_another_agent() -> None:
    """A plain fork has nothing to run once the agent is removed; forking into
    another agent still works."""
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hello")
            ]
        },
    )
    agent_store = _switch_agent_store()
    del agent_store._agents["087b7cb7ac30abf4debfaa578d052ec6"]
    client = TestClient(_build_app(conv_store, agent_store=agent_store))

    plain = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})
    assert plain.status_code == 410, plain.text
    error = plain.json()["error"]
    assert error["code"] == "session_agent_missing"
    assert "Fork this session into another agent to continue" in error["message"]
    assert conv_store.fork_calls == []

    into_codex = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "44b4151dd6cdfed6ee19430832398e05"},
    )
    assert into_codex.status_code == 201, into_codex.text
    assert conv_store.fork_calls[0]["agent_id"] == "44b4151dd6cdfed6ee19430832398e05"


@pytest.mark.asyncio
async def test_fork_switch_drops_claude_permission_mode_label() -> None:
    """An agent switch drops the source's claude-native permission-mode label.

    That label is Claude-specific and rides alongside launch args, which a
    switching fork already drops. Carrying the label onto a switched fork would
    leave stale mode metadata that could hydrate a wrong mode in native-wrapper
    UI state, so the route lists it in ``dropped_label_keys`` whenever the agent
    changes — independent of whether the dialog sent explicit launch args.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hello")
            ]
        },
    )
    client = TestClient(_build_app(conv_store, agent_store=_switch_agent_store()))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "44b4151dd6cdfed6ee19430832398e05"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    dropped = conv_store.fork_calls[0]["dropped_label_keys"]
    assert "omnigent.claude_native.permission_mode" in dropped, (
        f"agent switch must drop the claude permission-mode label, got {dropped!r}"
    )


@pytest.mark.asyncio
async def test_fork_same_agent_keeps_permission_mode_label() -> None:
    """A same-agent fork with no explicit launch args drops NO mode labels.

    The permission-mode label is Claude-specific but valid for a same-agent
    fork (same CLI), so it must carry over — the drop is gated on an agent
    switch or an explicit launch-args pick, neither of which applies here.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    # Only lifecycle attribution and the send time drop, keeping the permission-mode label.
    assert conv_store.fork_calls[0]["dropped_label_keys"] == frozenset(
        {FACTORY_STARTED_BY_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY, SENT_AT_LABEL}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval_label", [None, PROJECT_IDENTITY_LABEL_KEY, ROLE_APPROVAL_REQUIRED_LABEL_KEY]
)
async def test_fork_codex_bypass_stamps_label_on_codex_target(
    monkeypatch: pytest.MonkeyPatch,
    approval_label: str | None,
) -> None:
    """The bypass opt-in stamps the codex label via ``extra_labels``.

    The source's own bypass label is always dropped (instance-scoped), so this
    explicit, banner-gated request field is the ONLY path that arms bypass on a
    fork — and the store applies ``extra_labels`` AFTER the drop, so the opt-in
    wins. Gated on the target actually being codex-native.
    """
    conv = _make_conversation()
    if approval_label:
        conv.labels[approval_label] = "1"
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    # The codex target (44b4…) must report codex-native so the route stamps.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache(
            {
                "087b7cb7ac30abf4debfaa578d052ec6": "claude_sdk",
                "44b4151dd6cdfed6ee19430832398e05": "codex-native",
            }
        ),
    )
    client = TestClient(_build_app(conv_store, agent_store=_switch_agent_store()))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "44b4151dd6cdfed6ee19430832398e05", "codex_bypass_sandbox": True},
    )

    if approval_label:
        assert resp.status_code == 400, resp.text
        assert conv_store.fork_calls == []
        return

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    extra = conv_store.fork_calls[0]["extra_labels"]
    assert extra == {
        "omnigent.codex_native.bypass_sandbox": "1",
        "omnigent.client_surface": "web",
    }, f"bypass opt-in must stamp the codex bypass label, got {extra!r}"


@pytest.mark.asyncio
async def test_fork_codex_bypass_rejected_on_non_codex_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arming bypass for a non-codex target is a 400 (the label is inert there).

    Refusing rather than silently ignoring keeps the dangerous flag from being
    set on a fork it can't apply to — the request is a client bug.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache(
            {
                "087b7cb7ac30abf4debfaa578d052ec6": "claude_sdk",
                "280d725b404d2915f9e9d6cccce91303": "claude-native",
            }
        ),
    )
    client = TestClient(_build_app(conv_store, agent_store=_switch_agent_store()))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303", "codex_bypass_sandbox": True},
    )

    assert resp.status_code == 400, f"got {resp.status_code}: {resp.text}"
    assert conv_store.fork_calls == [], "no fork should happen on an invalid bypass opt-in"


@pytest.mark.asyncio
async def test_fork_switch_binds_session_scoped_target() -> None:
    """Without auth (one user), forking into a session-scoped agent shares its row."""
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hello")
            ]
        },
    )
    client = TestClient(_build_app(conv_store, agent_store=_switch_agent_store()))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "a98bb825ebd41391c19637c58fe3c0b7"},
    )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["agent_id"] == "a98bb825ebd41391c19637c58fe3c0b7"
    assert fork_call["cloned_agent_bundle_location"] is None


@pytest.mark.asyncio
async def test_fork_switch_404_unknown_target() -> None:
    """Switching to a non-existent agent id is rejected with 404."""
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store, agent_store=_switch_agent_store()))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "566230693b3591362a085cffdb224484"},
    )

    assert resp.status_code == 404, (
        f"Expected 404 for unknown target, got {resp.status_code}: {resp.text}"
    )
    assert conv_store.fork_calls == []


@pytest.mark.parametrize(
    "source_harness,target_harness,expect_copy_model,expect_carry,"
    "expect_resume_source,expect_presentation",
    [
        # SDK → native, same provider family: model settings carry AND the
        # fork is marked for native transcript rebuild (the headline case).
        # The clone becomes terminal-first (claude-code-native-ui).
        (
            "claude_sdk",
            "claude-native",
            True,
            True,
            True,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "claude-code-native-ui"},
        ),
        # cross-family into a native target: model id is meaningless across
        # providers → reset. History still carries — the runner rebuilds the
        # native transcript from the copied Omnigent items — but the source's
        # native session id must NOT be stamped (wrong transcript format for
        # the target; a doomed clone attempt would launch fresh instead).
        # Still terminal-first, but the codex wrapper.
        (
            "claude_sdk",
            "codex-native",
            False,
            True,
            False,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "codex-native-ui"},
        ),
        # cursor target carries history via a text preamble (its conversation
        # is server-backed, so the runner can't seed a local store for --resume),
        # so carry_history_into_native IS stamped — the runner branches on the
        # harness to choose preamble vs transcript rebuild.
        (
            "claude_sdk",
            "cursor-native",
            False,
            True,
            False,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "cursor-native-ui"},
        ),
        # pi-native CAN carry fork history: the runner rebuilds Pi's JSONL
        # session file from the copied Omnigent items. Cross-family from a
        # claude SDK source, so model settings reset and the source's native
        # session id is NOT stamped (Pi rebuilds from items, not a source
        # file) — same shape as the codex-native cross-family case.
        (
            "claude_sdk",
            "pi-native",
            False,
            True,
            False,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "pi-native-ui"},
        ),
        # qwen-native CAN carry fork history: the runner rebuilds qwen's on-disk
        # chat recording (+ runtime/meta sidecars) from the copied Omnigent items
        # (see write_qwen_session_recording). Cross-family here (claude SDK source
        # is anthropic, qwen is openai-family), so model settings reset and the
        # source's native session id is NOT stamped — same shape as the pi-native
        # cross-family case.
        (
            "claude_sdk",
            "qwen-native",
            False,
            True,
            False,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "qwen-native-ui"},
        ),
        # native → SDK, same family: model carries, but an SDK target
        # replays the transcript itself so no native-rebuild marker is set.
        # The clone drops terminal-first mode (chat) — the bug this fixes.
        ("claude-native", "claude_sdk", True, False, True, {}),
        # cross-family into native (openai source → anthropic native): reset
        # model settings, carry history via rebuild-from-items, skip the
        # source-session directive — same as the SDK cross-family case.
        # Terminal-first.
        (
            "openai-agents",
            "claude-native",
            False,
            True,
            False,
            {"omnigent.ui": "terminal", "omnigent.wrapper": "claude-code-native-ui"},
        ),
    ],
)
@pytest.mark.asyncio
async def test_fork_switch_model_and_carry_gating(
    monkeypatch: pytest.MonkeyPatch,
    source_harness: str,
    target_harness: str,
    expect_copy_model: bool,
    expect_carry: bool,
    expect_resume_source: bool,
    expect_presentation: dict[str, str],
) -> None:
    """The switch gates model copy + native carry + UI mode on the target.

    A model id is provider-bound, so ``copy_model_settings`` must be True
    only within a family. ``carry_history_into_native`` must be True for
    native targets that carry fork history (claude/codex/pi rebuild a
    transcript, cursor replays a text preamble), and SDK targets replay
    history themselves so they never set it. ``resume_source_native_session``
    must be False on a cross-family switch so the store skips the fork-source
    directive (the source's native transcript is the wrong format; a clone
    attempt would fail and launch fresh). ``presentation_labels`` must reflect the TARGET
    harness so the clone's UI mode is right — an SDK target drops
    terminal-first mode (``{}``), a native target sets it; copying the
    source's would leave an SDK clone of a native session with a stale
    interactive terminal.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    agent_store = _switch_agent_store()
    # Target every switch at ag_claude_native; the stub cache, not the
    # bundle, dictates the harness each agent reports.
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache(
            {
                "087b7cb7ac30abf4debfaa578d052ec6": source_harness,
                "280d725b404d2915f9e9d6cccce91303": target_harness,
            }
        ),
    )
    client = TestClient(_build_app(conv_store, agent_store=agent_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303"},
    )

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["copy_model_settings"] is expect_copy_model, (
        f"{source_harness}->{target_harness}: copy_model_settings should be "
        f"{expect_copy_model} (model id is provider-bound)."
    )
    assert fork_call["copy_terminal_launch_args"] is False, (
        f"{source_harness}->{target_harness}: an agent switch must NOT carry the "
        f"source's launch args (CLI-specific flags break a different target CLI)."
    )
    assert fork_call["carry_history_into_native"] is expect_carry, (
        f"{source_harness}->{target_harness}: carry_history_into_native should "
        f"be {expect_carry} (only native harnesses with replayable fork history)."
    )
    assert fork_call["resume_source_native_session"] is expect_resume_source, (
        f"{source_harness}->{target_harness}: resume_source_native_session should "
        f"be {expect_resume_source} (the source's native session id is only "
        f"resumable within the same provider family)."
    )
    assert fork_call["presentation_labels"] == expect_presentation, (
        f"{source_harness}->{target_harness}: presentation_labels should be "
        f"{expect_presentation} so the clone's UI mode matches the target "
        f"harness, got {fork_call['presentation_labels']!r}."
    )


@pytest.mark.asyncio
async def test_fork_no_switch_native_source_carries_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-agent fork of a native source still marks native carry.

    Without an ``agent_id`` the fork keeps the source's (native) agent, so
    the runner must still rebuild the native transcript — otherwise a plain
    clone of a Claude-Code session would resume with no history. Model
    settings always copy on a same-agent fork.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache({"087b7cb7ac30abf4debfaa578d052ec6": "claude-native"}),
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["copy_model_settings"] is True
    assert fork_call["copy_terminal_launch_args"] is True, (
        "A same-agent fork keeps the same CLI, so its launch args stay valid and must carry over."
    )
    assert fork_call["carry_history_into_native"] is True, (
        "A same-agent fork of a native source must mark native carry so the "
        "runner rebuilds the transcript instead of resuming blank."
    )
    # Not switching → keep the source's copied UI labels untouched.
    assert fork_call["presentation_labels"] is None, (
        "A same-agent fork must not recompute presentation labels (None); "
        "the copied source labels are already correct."
    )


@pytest.mark.parametrize(
    "harness,expect_carry",
    [
        # cursor carries history via a text preamble the runner replays on the
        # first message (its conversation is server-backed, so no local store to
        # seed for --resume) — so a same-agent fork DOES mark native carry.
        ("cursor-native", True),
        # pi rebuilds its JSONL session file from the copied Omnigent items
        # (it is in _FORK_HISTORY_NATIVE_HARNESSES), so a same-agent fork marks
        # native carry — parity with claude/codex.
        ("pi-native", True),
    ],
)
@pytest.mark.asyncio
async def test_fork_cursor_pi_native_carry_gating(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    expect_carry: bool,
) -> None:
    """A same-agent fork marks native carry for both cursor and pi.

    cursor carries fork history via a text preamble (its conversation is
    server-backed, so no local store to seed for --resume); pi rebuilds its
    JSONL session file from the copied Omnigent items. Both therefore mark
    ``carry_history_into_native``.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache({"087b7cb7ac30abf4debfaa578d052ec6": harness}),
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["carry_history_into_native"] is expect_carry, (
        f"A {harness} fork should set carry_history_into_native={expect_carry}."
    )


@pytest.mark.parametrize(
    "harness,expect_resume_source",
    [
        # cursor's conversation is server-backed: it can never clone the source.
        ("cursor-native", False),
        # opencode clones the source session natively when the source DB is
        # reachable, so the route keeps the source-session directive for it.
        ("opencode-native", True),
    ],
)
@pytest.mark.asyncio
async def test_fork_preamble_harness_source_directive(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    expect_resume_source: bool,
) -> None:
    """A same-agent opencode fork keeps the source native session directive."""
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache({"087b7cb7ac30abf4debfaa578d052ec6": harness}),
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["carry_history_into_native"] is True
    assert fork_call["resume_source_native_session"] is expect_resume_source, (
        f"A {harness} fork should pass resume_source_native_session={expect_resume_source}."
    )


@pytest.mark.parametrize(
    "harness,expect_carry",
    [
        # Reversed native spellings ("native-claude" / "native-codex") are
        # valid harness ids that canonicalize_harness passes through unchanged,
        # so the carry gate must recognize them just like their canonical
        # spellings — otherwise an identically-behaving agent silently loses
        # fork history. cursor carries (preamble); ``native-pi`` IS aliased to
        # ``pi-native`` (which is in the set), so it carries too (rebuild).
        ("native-claude", True),
        ("native-codex", True),
        ("native-cursor", True),
        ("native-pi", True),
    ],
)
@pytest.mark.asyncio
async def test_fork_reversed_native_spelling_carry_gating(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    expect_carry: bool,
) -> None:
    """The carry gate honors reversed native spellings like the canonical ones.

    ``canonicalize_harness`` aliases ``native-pi`` to ``pi-native``; the other
    reversed spellings pass through unchanged, so the predicate lists both
    forms explicitly. claude/codex/cursor/pi all carry fork history (claude /
    codex / pi via transcript rebuild, cursor via preamble).
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache({"087b7cb7ac30abf4debfaa578d052ec6": harness}),
    )
    client = TestClient(_build_app(conv_store))

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"Expected 201, got {resp.status_code}: {resp.text}"
    fork_call = conv_store.fork_calls[0]
    assert fork_call["carry_history_into_native"] is expect_carry, (
        f"A {harness} fork should set carry_history_into_native={expect_carry}: "
        "reversed native spellings must be treated like their canonical form."
    )


# ── Managed-sandbox fork ─────────────────────────────────────────


def _arm_managed_app(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, *, provider: str = "modal"
) -> list[dict[str, Any]]:
    """
    Wire the app for managed forks and capture the scheduled launches.

    Supplies the three ``app.state`` pieces the managed guard requires
    (sandbox deployment, host store, launch tracker) and replaces the
    background launch with a recorder, so a managed fork exercises the
    real route path without provisioning anything.

    :param app: The app under test.
    :param monkeypatch: Fixture used to swap the background launch.
    :param provider: Sandbox provider to configure. ``"modal"`` (default) is
        single-repo; pass ``"kubernetes"`` for a multi-repo provider.
    :returns: The list the recorder appends each launch's kwargs to.
    """
    app.state.sandbox_config = parse_sandbox_config(
        {"provider": provider, "server_url": "https://managed-test.example.com"}
    )
    # Never dereferenced: the recorder replaces the only consumer.
    app.state.host_store = object()
    app.state.managed_launches = ManagedLaunchTracker()
    launches: list[dict[str, Any]] = []

    async def _record(**kwargs: Any) -> None:
        """Record the launch the route scheduled instead of provisioning."""
        launches.append(kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", _record)
    return launches


@pytest.mark.asyncio
async def test_fork_managed_schedules_sandbox_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A managed fork schedules the same background sandbox launch a create does.

    The clone is the launch's subject, not the source: binding the source's
    id here would provision a second sandbox for the session the user is
    cloning FROM and leave the clone unbound.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "sandbox_provider": "modal"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert len(launches) == 1, "a managed fork must schedule exactly one sandbox launch"
    launch = launches[0]
    assert launch["session_id"] == body["id"]
    assert launch["provider"] == "modal"
    # No repository on either side, so the clone gets an empty sandbox.
    assert launch["repos"] == []
    assert conv_store.label_writes == []


class _HostIdentityStore:
    """Host store answering only the requested-host-id collision check."""

    def __init__(self, *, taken: bool) -> None:
        """
        :param taken: What ``host_identity_taken`` reports for every lookup.
        """
        self.taken = taken
        self.lookups: list[dict[str, str]] = []

    def host_identity_taken(self, *, host_id: str, user_id: str, name: str) -> bool:
        """Record the lookup and report the configured answer."""
        self.lookups.append({"host_id": host_id, "user_id": user_id, "name": name})
        return self.taken


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", [False, True])
async def test_fork_managed_launches_its_requested_host_id(
    monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    """A managed fork's ``host_id`` names its sandbox host, as on a managed create.

    The label lets the caller route the fork by that id before the host binds;
    a taken id 409s before the fork exists.
    """
    host_id = "0123456789abcdef0123456789abcdef"
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    app.state.host_store = host_store = _HostIdentityStore(taken=taken)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "host_id": host_id},
    )

    assert host_store.lookups == [
        {"host_id": host_id, "user_id": "local", "name": "managed-01234567"}
    ]
    if taken:
        assert resp.status_code == 409, f"got {resp.status_code}: {resp.text}"
        assert conv_store.fork_calls == []
        assert launches == []
        return
    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert launches[0]["host_id"] == host_id
    assert body["labels"][REQUESTED_HOST_ID_LABEL_KEY] == host_id
    # Born with the row (not patched onto the response): a list read racing the
    # fork can't return the row without the id the caller routes it by.
    assert conv_store.fork_calls[0]["extra_labels"] == {
        REQUESTED_HOST_ID_LABEL_KEY: host_id,
        "omnigent.client_surface": "web",
    }
    assert conv_store.label_writes == [(body["id"], {REQUESTED_HOST_ID_LABEL_KEY: host_id})]


@pytest.mark.asyncio
async def test_fork_managed_launch_classifies_like_a_fresh_builtin_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork into a built-in binds the built-in row itself, so its managed runner
    is classified exactly like a fresh session started from that built-in.

    The ``omnigent.ai/agent`` label (which an admission policy uses to inject a
    credential) goes only to a genuine built-in. Forks no longer copy the agent,
    and a built-in row is read-only, so labeling the fork grants nothing a fresh
    session from the same built-in would not.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    builtin = Agent(
        id=builtin_agent_id("code-reviewer"),
        created_at=1,
        name="code-reviewer",
        bundle_location="builtin/hash",
        version=1,
    )
    agent_store = _AgentStore(
        agents={
            "087b7cb7ac30abf4debfaa578d052ec6": Agent(
                id="087b7cb7ac30abf4debfaa578d052ec6",
                created_at=1,
                name="code-reviewer",
                bundle_location="087b7cb7ac30abf4debfaa578d052ec6/hash",
                version=1,
            ),
            builtin.id: builtin,
        }
    )
    app = _build_app(conv_store, agent_store=agent_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "agent_id": builtin.id},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    assert resp.json()["agent_id"] == builtin.id
    assert launches[0]["agent_id"] == builtin.id
    assert (
        resolve_managed_agent_label(
            _AgentStore(agents={builtin.id: builtin}),  # type: ignore[arg-type]
            builtin.id,
            session_id=resp.json()["id"],
        )
        == "code-reviewer"
    )


@pytest.mark.asyncio
async def test_fork_managed_registers_sandbox_to_forking_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fork's sandbox is owned by whoever forked, not by the source's owner.

    ``owner`` becomes the ``hosts`` row's ``user_id``, and that is the single
    identity ``GET /v1/hosts/{id}/credentials/{provider}`` resolves a vended
    credential from (see ``routes/host_credentials.py``, which reads
    ``resolve_launch_token(...).user_id``). Passing the source's owner here
    would hand the forker the source owner's GitHub token — a credential
    crossing from one user to another on a plain read-access fork.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store, auth_provider=UnifiedAuthProvider(source="header"))
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed"},
        headers={"X-Forwarded-Email": "forker@example.com"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    assert launches[0]["owner"] == "forker@example.com"


@pytest.mark.asyncio
async def test_fork_managed_inherits_source_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omitted workspace clones the repository the SOURCE recorded.

    Cloning a sandbox session should land in the same checkout; without the
    inherit the clone would come up in an empty sandbox and the copied
    transcript's file references would resolve to nothing.
    """
    conv = _make_conversation(
        labels={MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo#release-1.2"}
    )
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    repos = launches[0]["repos"]
    assert len(repos) == 1
    assert repos[0].url == "https://github.com/org/repo"
    assert repos[0].branch == "release-1.2"
    # Recorded on the FORK too (one label per repo, plus the bare compat key),
    # so its own sandbox relaunch re-clones it. The source here uses the legacy
    # single-value label, exercising the read fallback.
    assert conv_store.label_writes == [
        (
            resp.json()["id"],
            {
                f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/repo#release-1.2",
                MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo#release-1.2",
            },
        )
    ]


@pytest.mark.asyncio
async def test_fork_managed_inherits_all_source_repositories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A multi-repo source hands the fork EVERY repository it recorded.

    The source records one label per repo; the fork reads them all back and
    re-stamps its own per-repo labels — cloning a multi-repo sandbox session
    lands the fork with all of its checkouts, not just the first.
    """
    conv = _make_conversation(
        labels={
            f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
            f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
        }
    )
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    # Multi-repo provider — inheriting several repos is only allowed where the
    # provider supports it (a single-repo provider rejects it; see the guard test).
    launches = _arm_managed_app(app, monkeypatch, provider="kubernetes")
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    repos = launches[0]["repos"]
    assert [(r.url, r.branch) for r in repos] == [
        ("https://github.com/org/api", "main"),
        ("https://github.com/org/web", None),
    ]
    # The fork re-stamps its own per-repo labels (plus the bare compat key) for
    # relaunch.
    assert conv_store.label_writes == [
        (
            resp.json()["id"],
            {
                f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
                f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
                MANAGED_REPO_LABEL_KEY: "https://github.com/org/api#main https://github.com/org/web",
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_count", [1, 2])
async def test_fork_managed_explicit_workspaces_replace_source_repositories(
    monkeypatch: pytest.MonkeyPatch, selected_count: int
) -> None:
    """The fork launches every chosen ref and records that selection for relaunch."""
    conv = _make_conversation(
        labels={
            f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
            f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/old-web",
        }
    )
    conv_store = _ConversationStore(conversations={conv.id: conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(
        app, monkeypatch, provider="modal" if selected_count == 1 else "kubernetes"
    )
    client = TestClient(app)
    selected = [
        "https://github.com/org/api#fix-auth",
        "https://github.com/org/web#update-login",
    ][:selected_count]

    resp = client.post(
        f"/v1/sessions/{conv.id}/fork",
        json={"host_type": "managed", "workspaces": selected},
    )

    assert resp.status_code == 201, resp.text
    assert len(launches) == 1
    assert [(r.url, r.branch) for r in launches[0]["repos"]] == [
        ("https://github.com/org/api", "fix-auth"),
        ("https://github.com/org/web", "update-login"),
    ][:selected_count]
    fork = conv_store.get_conversation(resp.json()["id"])
    assert fork is not None
    assert fork.labels[f"{MANAGED_REPO_LABEL_KEY}.0"] == selected[0]
    if selected_count == 2:
        assert fork.labels[f"{MANAGED_REPO_LABEL_KEY}.1"] == selected[1]
    else:
        assert f"{MANAGED_REPO_LABEL_KEY}.1" not in fork.labels


@pytest.mark.asyncio
@pytest.mark.parametrize("workspaces", [[], None])
async def test_fork_managed_explicit_empty_workspaces_clear_source_repositories(
    monkeypatch: pytest.MonkeyPatch, workspaces: list[str] | None
) -> None:
    """Removing every repo produces an empty sandbox instead of inheriting the source."""
    conv = _make_conversation(
        labels={
            f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api",
            f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
        }
    )
    conv_store = _ConversationStore(conversations={conv.id: conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        f"/v1/sessions/{conv.id}/fork", json={"host_type": "managed", "workspaces": workspaces}
    )

    assert resp.status_code == 201, resp.text
    assert launches[0]["repos"] == []
    assert conv_store.label_writes == []
    fork = conv_store.get_conversation(resp.json()["id"])
    assert fork is not None
    assert not any(key.startswith(MANAGED_REPO_LABEL_KEY) for key in fork.labels)


@pytest.mark.asyncio
async def test_fork_managed_explicit_workspace_overrides_inherited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit workspace wins over the source's recorded repository.

    ``null`` is a real choice here (an empty sandbox), so the route must
    branch on the field being SENT, not on its value — otherwise a caller
    asking for an empty sandbox would silently get the source's repo.
    """
    conv = _make_conversation(labels={MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo"})
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    chosen = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "workspace": "https://github.com/org/other"},
    )
    emptied = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "workspace": None},
    )

    assert chosen.status_code == 201, f"got {chosen.status_code}: {chosen.text}"
    assert emptied.status_code == 201, f"got {emptied.status_code}: {emptied.text}"
    assert [r.url for r in launches[0]["repos"]] == ["https://github.com/org/other"]
    assert launches[1]["repos"] == [], "an explicit null workspace means an empty sandbox"


@pytest.mark.asyncio
async def test_fork_never_inherits_source_sandbox_repo_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork that cleared its repository does not keep the source's label.

    The label is per-session state a sandbox RELAUNCH re-clones from
    (``orchestration._maybe_relaunch_managed_sandbox``). The store copies
    source labels by default, so without the fork-only drop a fork that
    asked for an empty sandbox would boot empty and then have the source's
    repo re-cloned into it on the first relaunch — silently undoing the
    user's choice. An external fork of a sandbox source must not carry it
    either: the clone has no sandbox, and the stale label would seed the
    fork dialog's own repository prefill. The drop is unconditional in the
    store, so the route asks for nothing here; this covers the route's two
    entries into that path.
    """
    conv = _make_conversation(labels={MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo"})
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    emptied = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "workspace": None},
    )
    external = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert emptied.status_code == 201, f"got {emptied.status_code}: {emptied.text}"
    assert external.status_code == 201, f"got {external.status_code}: {external.text}"
    # Neither clone ends up carrying one, so no relaunch re-clones.
    for response in (emptied, external):
        fork = conv_store.get_conversation(response.json()["id"])
        assert fork is not None
        assert MANAGED_REPO_LABEL_KEY not in fork.labels
    assert conv_store.label_writes == [], "no workspace resolved, so nothing to re-stamp"


@pytest.mark.asyncio
async def test_fork_managed_restamps_resolved_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repository the fork DID resolve lands back on its own label.

    The drop above is unconditional, so the managed launch re-stamping the
    resolved repository is the only thing that keeps a fork's own sandbox
    relaunchable into the same checkout.
    """
    conv = _make_conversation(labels={MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo"})
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "workspace": "https://github.com/org/other#dev"},
    )

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    fork = conv_store.get_conversation(resp.json()["id"])
    assert fork is not None
    assert fork.labels[f"{MANAGED_REPO_LABEL_KEY}.0"] == "https://github.com/org/other#dev"


@pytest.mark.asyncio
async def test_fork_external_schedules_no_sandbox_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default (external) fork stays unbound — no sandbox is provisioned.

    A managed-capable server must not start spending on a sandbox for every
    clone; compute is opt-in.
    """
    conv = _make_conversation(labels={MANAGED_REPO_LABEL_KEY: "https://github.com/org/repo"})
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post("/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork", json={})

    assert resp.status_code == 201, f"got {resp.status_code}: {resp.text}"
    assert launches == [], "an external fork must not provision a sandbox"


@pytest.mark.asyncio
async def test_fork_managed_rejects_unconfigured_server() -> None:
    """A managed fork on a server with no ``sandbox:`` config fails the POST.

    Failing synchronously names the misconfiguration; deferring it to the
    background launch would leave a clone stuck at "provisioning" forever.
    """
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    client = TestClient(_build_app(conv_store))

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed"},
    )

    assert resp.status_code == 400, f"got {resp.status_code}: {resp.text}"
    assert "managed hosts are not configured" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_fork_managed_rejects_unoffered_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider this server doesn't offer fails the POST, naming what it has."""
    conv = _make_conversation()
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"host_type": "managed", "sandbox_provider": "daytona"},
    )

    assert resp.status_code == 400, f"got {resp.status_code}: {resp.text}"
    assert "is not configured on this server" in resp.json()["error"]["message"]
    assert launches == []


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_selection", [False, True])
async def test_fork_managed_rejects_multiple_repos_on_single_repo_provider(
    monkeypatch: pytest.MonkeyPatch, explicit_selection: bool
) -> None:
    """A multi-repo source forked onto a single-repo provider fails the POST with
    a clear 400 (modal is exec-model → single-repo), rather than a background
    clone failure. The web picker caps this per provider; this guards the API."""
    conv = _make_conversation(
        labels={
            f"{MANAGED_REPO_LABEL_KEY}.0": "https://github.com/org/api#main",
            f"{MANAGED_REPO_LABEL_KEY}.1": "https://github.com/org/web",
        }
    )
    conv_store = _ConversationStore(conversations={"e9f8f58523cec9a57d3bdf93be543e8c": conv})
    app = _build_app(conv_store)
    launches = _arm_managed_app(app, monkeypatch)  # provider "modal" (single-repo)
    client = TestClient(app)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={
            "host_type": "managed",
            **(
                {"workspaces": ["https://github.com/org/other-api", "https://github.com/org/web"]}
                if explicit_selection
                else {}
            ),
        },
    )

    assert resp.status_code == 400, f"got {resp.status_code}: {resp.text}"
    assert "clones only one repository" in resp.json()["error"]["message"]
    assert launches == [], "a rejected multi-repo fork must schedule no launch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "source_owner", "user_agent", "expect_copy"),
    [
        ("owner@example.com", "owner@example.com", True, False),
        ("forker@example.com", "owner@example.com", True, True),
        ("forker@example.com", None, True, True),
        ("forker@example.com", None, False, False),
    ],
    ids=[
        "own-agent-shared",
        "other-users-agent-copied",
        "ownerless-agent-copied",
        "server-agent-shared",
    ],
)
async def test_fork_copies_only_another_users_agent(
    caller: str, source_owner: str | None, user_agent: bool, expect_copy: bool
) -> None:
    """Forking your own session shares your agent row; forking another user's (or
    an ownerless) agent gives you your own copy, stored under a new blob key and
    owned by you, so the original's owner can never change code in your session.
    Server agents (no session, no owner) are always shared."""
    agent_id = "30f9aa4d441e344d3eb273f8cc13e4a5"
    location = f"{agent_id}/e70dc208"
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": _make_conversation(agent_id=agent_id)},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    agent_store = _AgentStore(
        agents={
            agent_id: Agent(
                id=agent_id,
                created_at=1,
                name="orion",
                bundle_location=location,
                version=1,
                description="coordinator",
                session_id="e9f8f58523cec9a57d3bdf93be543e8c" if user_agent else None,
                created_by=source_owner,
            ),
        }
    )
    bundle = build_agent_bundle("orion")
    artifacts = _ArtifactStore({location: bundle})
    client = TestClient(
        _build_app(
            conv_store,
            agent_store=agent_store,
            auth_provider=UnifiedAuthProvider(source="header"),
            artifact_store=artifacts,
        )
    )

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={},
        headers={"X-Forwarded-Email": caller},
    )

    assert resp.status_code == 201, resp.text
    call = conv_store.fork_calls[0]
    if not expect_copy:
        assert call["agent_id"] == agent_id
        assert call["cloned_agent_bundle_location"] is None
        return
    copy_id = call["agent_id"]
    assert copy_id != agent_id
    assert call["cloned_agent_name"] == "orion", "the copy keeps the source's name verbatim"
    assert call["cloned_agent_description"] == "coordinator"
    assert call["cloned_agent_bundle_location"].startswith(f"{copy_id}/"), (
        "the copy's bundle lives under its own id, so it lists as the forker's agent"
    )
    assert artifacts.blobs[call["cloned_agent_bundle_location"]] == bundle
    assert call["created_by"] == caller


def _cross_user_fork(
    artifact_store: _ArtifactStore | None,
    *,
    source_owner: str | None = "owner@example.com",
) -> tuple[TestClient, _ConversationStore]:
    """Build a fork client for a session agent with the given owner."""
    agent_id = "30f9aa4d441e344d3eb273f8cc13e4a5"
    conv_store = _ConversationStore(
        conversations={"e9f8f58523cec9a57d3bdf93be543e8c": _make_conversation(agent_id=agent_id)},
        items_by_conv={
            "e9f8f58523cec9a57d3bdf93be543e8c": [
                _make_item("9980c8a9248139f14f4165e5d53088aa", "Hi")
            ]
        },
    )
    agent_store = _AgentStore(
        agents={
            agent_id: Agent(
                id=agent_id,
                created_at=1,
                name="orion",
                bundle_location=f"{agent_id}/e70dc208",
                session_id="e9f8f58523cec9a57d3bdf93be543e8c",
                created_by=source_owner,
            ),
            "44b4151dd6cdfed6ee19430832398e05": Agent(
                id="44b4151dd6cdfed6ee19430832398e05",
                created_at=1,
                name="codex",
                bundle_location="44b4151dd6cdfed6ee19430832398e05/hash",
                version=1,
            ),
        }
    )
    app = _build_app(
        conv_store,
        agent_store=agent_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        artifact_store=artifact_store,
    )
    return TestClient(app, raise_server_exceptions=False), conv_store


@pytest.mark.asyncio
async def test_cross_user_fork_without_an_artifact_store_fails_before_forking() -> None:
    client, conv_store = _cross_user_fork(artifact_store=None)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={},
        headers={"X-Forwarded-Email": "forker@example.com"},
    )

    assert resp.status_code == 500, resp.text
    assert resp.json()["error"]["code"] == "internal_error"
    assert conv_store.fork_calls == []


@pytest.mark.asyncio
async def test_failed_cross_user_fork_removes_its_copied_bundle() -> None:
    """The copy's blob is written just before the fork; a failed fork deletes it."""
    original = "30f9aa4d441e344d3eb273f8cc13e4a5/e70dc208"
    artifacts = _ArtifactStore({original: build_agent_bundle("orion")})
    written: list[str] = []
    real_put = artifacts.put

    def recording_put(key: str, content: bytes) -> None:
        written.append(key)
        real_put(key, content)

    artifacts.put = recording_put  # type: ignore[method-assign]
    client, conv_store = _cross_user_fork(artifact_store=artifacts)

    def failing_fork(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database unavailable")

    conv_store.fork_conversation = failing_fork  # type: ignore[method-assign]
    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={},
        headers={"X-Forwarded-Email": "forker@example.com"},
    )

    assert resp.status_code == 500, resp.text
    assert len(written) == 1 and not written[0].startswith("30f9aa4d"), written
    assert set(artifacts.blobs) == {original}, "the unused copy must be deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "source_owner"),
    [
        ("owner@example.com", None),
        ("forker@example.com", "owner@example.com"),
    ],
    ids=["legacy-own-session-null-owner", "cross-user"],
)
async def test_fork_needing_a_copy_of_a_missing_bundle_is_refused_cleanly(
    caller: str, source_owner: str | None
) -> None:
    artifacts = _ArtifactStore(blobs={})
    client, conv_store = _cross_user_fork(artifact_store=artifacts, source_owner=source_owner)

    resp = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={},
        headers={"X-Forwarded-Email": caller},
    )

    assert resp.status_code == 410, resp.text
    error = resp.json()["error"]
    assert error["code"] == "session_agent_missing"
    assert error["message"] == SESSION_AGENT_BUNDLE_MISSING_MESSAGE
    assert conv_store.fork_calls == []
    assert artifacts.blobs == {}, "no copy may be written without a source"

    switched = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "44b4151dd6cdfed6ee19430832398e05"},
        headers={"X-Forwarded-Email": caller},
    )
    assert switched.status_code == 201, switched.text
    assert conv_store.fork_calls[0]["agent_id"] == "44b4151dd6cdfed6ee19430832398e05"
    assert artifacts.blobs == {}, "a server agent is bound, not copied"


def _attachment_fork_client(
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    target_harness: str,
) -> tuple[TestClient, _ConversationStore, _FileStore]:
    """Build a native source with an attachment in its second response."""
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    file_id = "aa11bb22cc33dd44ee55ff6677889900"
    first = _make_item("9980c8a9248139f14f4165e5d53088aa", "Before attachment", "resp_before")
    attached = _make_item("0fd4e86b2daa009cd9929641dbd7dab6", "Read this file", "resp_attached")
    assert isinstance(attached.data, MessageData)
    # Stored metadata, not the message's filename or block type, determines compatibility.
    attached.data.content.append(
        {"type": "input_image", "file_id": file_id, "filename": "ordinary.txt"}
    )
    conv_store = _ConversationStore(
        conversations={source_id: _make_conversation()},
        items_by_conv={source_id: [first, attached]},
    )
    file_store = _FileStore()
    file_store.create(
        filename,
        bytes=4,
        content_type="application/octet-stream",
        session_id=source_id,
        file_id=file_id,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.get_agent_cache",
        lambda: _StubAgentCache(
            {
                "087b7cb7ac30abf4debfaa578d052ec6": "claude-native",
                "280d725b404d2915f9e9d6cccce91303": target_harness,
            }
        ),
    )
    client = TestClient(
        _build_app(
            conv_store,
            agent_store=_switch_agent_store(),
            file_store=file_store,
            artifact_store=_ArtifactStore(blobs={file_id: b"test"}),
        )
    )
    return client, conv_store, file_store


@pytest.mark.parametrize("filename", ["sample.zip", "sample.docx", "sample.sqlite"])
@pytest.mark.parametrize(
    "target_harness,expected_status",
    [
        ("openai-agents", 400),
        ("claude-sdk", 400),
        ("pi-native", 400),
        ("cursor-native", 400),
        ("claude-native", 201),
        ("codex-native", 201),
    ],
)
def test_fork_checks_attachment_history_before_creating_session(
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    target_harness: str,
    expected_status: int,
) -> None:
    """Unsupported targets cannot silently lose files copied into their history."""
    client, conv_store, file_store = _attachment_fork_client(monkeypatch, filename, target_harness)
    response = client.post(
        "/v1/sessions/e9f8f58523cec9a57d3bdf93be543e8c/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303"},
    )
    assert response.status_code == expected_status, response.text
    if expected_status == 400:
        assert filename in response.json()["error"]["message"]
        assert "Claude Code or Codex" in response.json()["error"]["message"]
        assert not conv_store.fork_calls
        assert len(file_store.files) == 1
    else:
        assert len(conv_store.fork_calls) == 1
        assert len(file_store.files) == 2


@pytest.mark.parametrize(
    "filename,cutoff,referenced,expected_status",
    [
        ("sample.zip", "resp_before", True, 201),
        ("sample.zip", "resp_attached", True, 400),
        ("sample.png", "resp_attached", True, 201),
        ("sample.txt", "resp_attached", True, 201),
        ("sample.zip", None, False, 201),
    ],
)
def test_fork_attachment_check_honors_retained_history(
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    cutoff: str | None,
    referenced: bool,
    expected_status: int,
) -> None:
    """Only retained file references constrain the fork target; image/text remain portable."""
    client, conv_store, _ = _attachment_fork_client(monkeypatch, filename, "openai-agents")
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    if not referenced:
        conv_store._items[source_id] = conv_store._items[source_id][:1]
    response = client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303", "up_to_response_id": cutoff},
    )
    assert response.status_code == expected_status, response.text


@pytest.mark.parametrize(
    "target_harness,policy,expected_status",
    [
        ("openai-agents", {}, 400),
        ("claude-native", {"filesystem_attachment_denied_extensions": ["zip"]}, 415),
    ],
)
def test_fork_attachment_checks_paginate_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
    target_harness: str,
    policy: dict[str, Any],
    expected_status: int,
) -> None:
    """Harness compatibility and policy admission check beyond the first page."""
    client, conv_store, file_store = _attachment_fork_client(
        monkeypatch, "sample.zip", target_harness
    )
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    for index in range(1001):
        conv_store._items[source_id].append(
            _make_item(f"{index:032x}", "Later message", "resp_later")
        )
    original_files = file_store.files
    file_store.files = {
        f"{index:032x}": StoredFile(
            id=f"{index:032x}",
            created_at=1,
            filename="ordinary.txt",
            bytes=1,
            session_id=source_id,
        )
        for index in range(1001)
    }
    file_store.files.update(original_files)
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: policy)
    response = client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303"},
    )
    assert response.status_code == expected_status, response.text
    if expected_status == 400:
        assert "sample.zip" in response.json()["error"]["message"]
    else:
        assert "not accepted" in response.json()["detail"]
    assert not conv_store.fork_calls
    assert len(conv_store._convs) == 1
    assert len(file_store.files) == 1002


@pytest.mark.parametrize("cutoff", [None, "resp_before"])
@pytest.mark.parametrize(
    "policy,expected_status,message",
    [
        ({"filesystem_attachment_denied_extensions": ["zip"]}, 415, "not accepted"),
        ({"filesystem_attachment_max_bytes": 3}, 413, "limited to"),
        ({"filesystem_attachment_max_files": 1}, 413, "limit 1"),
        ({"filesystem_attachment_max_total_bytes": 7}, 413, "would exceed"),
        (
            {
                "filesystem_attachment_max_bytes": 4,
                "filesystem_attachment_max_files": 2,
                "filesystem_attachment_max_total_bytes": 8,
            },
            201,
            "",
        ),
    ],
)
def test_fork_enforces_current_policy_before_creating_destination(
    monkeypatch: pytest.MonkeyPatch,
    cutoff: str | None,
    policy: dict[str, Any],
    expected_status: int,
    message: str,
) -> None:
    """All copied files count, including unsent uploads and files beyond the cutoff."""
    client, conv_store, file_store = _attachment_fork_client(
        monkeypatch, "sample.zip", "codex-native"
    )
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    for index, (filename, size) in enumerate(
        [("unsent.docx", 4), ("ordinary.txt", 100), ("image.png", 100)]
    ):
        file_store.create(filename, bytes=size, session_id=source_id, file_id=f"{index:032x}")
    original_files = dict(file_store.files)
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: policy)

    response = client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303", "up_to_response_id": cutoff},
    )

    assert response.status_code == expected_status, response.text
    if expected_status == 201:
        assert len(conv_store.fork_calls) == 1
        fork_id = response.json()["id"]
        assert len([f for f in file_store.files.values() if f.session_id == fork_id]) == 4
    else:
        assert message in response.json()["detail"]
        assert not conv_store.fork_calls
        assert len(conv_store._convs) == 1
        assert file_store.files == original_files


@pytest.mark.parametrize(
    "policy,expected_status",
    [
        ({"filesystem_attachment_max_files": 1}, 413),
        ({"filesystem_attachment_max_total_bytes": 7}, 413),
        ({"filesystem_attachment_max_files": 2, "filesystem_attachment_max_total_bytes": 8}, 201),
    ],
    ids=["file-count", "total-bytes", "within-limits"],
)
def test_fork_counts_files_recorded_for_filesystem_delivery(
    monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any], expected_status: int
) -> None:
    """A type outside the default extensions counts when its upload was recorded for disk."""
    client, conv_store, file_store = _attachment_fork_client(
        monkeypatch, "sample.zip", "codex-native"
    )
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    recorded = {"delivery": "filesystem"}
    file_store.create(
        "trace.gz", bytes=4, session_id=source_id, file_id="0" * 32, source_metadata=recorded
    )
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: policy)

    response = client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"agent_id": "280d725b404d2915f9e9d6cccce91303"},
    )

    assert response.status_code == expected_status, response.text
    if expected_status == 201:
        fork_id = response.json()["id"]
        copied = [f for f in file_store.files.values() if f.session_id == fork_id]
        assert [f.source_metadata for f in copied if f.filename == "trace.gz"] == [recorded]
    else:
        assert not conv_store.fork_calls


@pytest.mark.asyncio
async def test_continuation_fork_refuses_more_files_than_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A continuation copies a bounded number of files, refusing the rest before any fork exists.

    The item cap alone leaves a session with few items and arbitrarily many files
    unbounded; an ordinary fork keeps copying every file.
    """
    from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
    from omnigent.server.routes.sessions import routes_core

    monkeypatch.setattr(routes_core, "FORK_CONTINUATION_MAX_FILES", 1)
    source_id = "e9f8f58523cec9a57d3bdf93be543e8c"
    files = {
        file_id: StoredFile(
            id=file_id,
            created_at=1,
            filename=f"{file_id}.png",
            bytes=4,
            content_type="image/png",
            session_id=source_id,
        )
        for file_id in ("aa11bb22cc33dd44ee55ff6677889900", "bb22cc33dd44ee55ff66778899001122")
    }
    conv_store = _ConversationStore(conversations={source_id: _make_conversation()})
    app = _build_app(
        conv_store, file_store=_FileStore(files=files), artifact_store=_ArtifactStore(blobs={})
    )
    app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "terminal_rewind_continuation"}
    )
    client = TestClient(app)

    refused = client.post(
        f"/v1/sessions/{source_id}/fork", json={"continuation": True, "empty": False}
    )

    assert refused.status_code == 400, refused.text
    assert "too many to copy" in refused.text
    assert conv_store.fork_calls == []
    assert client.post(f"/v1/sessions/{source_id}/fork", json={}).status_code == 201
