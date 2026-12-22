"""The walk from a session that shares a runner to the session bound to its host."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from typing import Protocol, TypeVar

from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

#: Default ancestor-read budget, including the root fallback.
ROUTING_MAX_ANCESTOR_READS = 16


class RoutingChainSession(Protocol):
    """Session fields the walk reads; :class:`~omnigent.entities.Conversation` provides them."""

    @property
    def id(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def host_id(self) -> str | None: ...

    @property
    def runner_id(self) -> str | None: ...

    @property
    def parent_conversation_id(self) -> str | None: ...

    @property
    def root_conversation_id(self) -> str | None: ...

    @property
    def labels(self) -> Mapping[str, str]: ...


SessionT = TypeVar("SessionT", bound=RoutingChainSession)


def walk_routing_chain(
    conv: SessionT, *, max_ancestor_reads: int = ROUTING_MAX_ANCESTOR_READS
) -> Generator[str, SessionT | None, SessionT | None]:
    """
    Find the session owning *conv*'s routing host, one ancestor read at a time.

    Sub-agents follow their parent, then their root; side chats follow their
    source while it shares their runner. Callers drive the walk so they can
    batch the reads of many walks.

    :param conv: Session whose runner is being routed.
    :param max_ancestor_reads: Read budget, including the root fallback.
    :returns: A generator that yields each ancestor id to read and must be
        sent that session, or ``None`` when it does not exist. It returns the
        nearest host-bound session, or ``None`` when no host is bound in the
        chain or the read budget is exhausted.
    """
    if conv.host_id is not None:
        return conv
    reads = 0
    visited = {conv.id}
    current = conv
    root_id = None
    while True:
        is_side_chat = current.kind == "default" and current.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
        if current.kind == "sub_agent":
            ancestor_id = current.parent_conversation_id
            root_id = current.root_conversation_id
        elif is_side_chat:
            ancestor_id = current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        else:
            break
        if ancestor_id is None or ancestor_id in visited:
            break
        if reads >= max_ancestor_reads:
            return None
        # Reserve the final read for a known root in deep sub-agent chains.
        if (
            reads + 1 == max_ancestor_reads
            and root_id not in (None, ancestor_id)
            and root_id not in visited
        ):
            break
        reads += 1
        visited.add(ancestor_id)
        ancestor = yield ancestor_id
        if ancestor is None:
            break
        if (
            is_side_chat
            and current.runner_id is not None
            and current.runner_id != ancestor.runner_id
        ):
            return None
        if ancestor.host_id is not None:
            return ancestor
        current = ancestor

    # Retain the root fallback when an intermediate parent is missing or cyclic.
    if root_id is not None and root_id not in visited:
        if reads >= max_ancestor_reads:
            return None
        root = yield root_id
        if root is not None:
            return root if root.host_id is not None else None
    return None
