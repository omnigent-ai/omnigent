"""Who may steer a session's agent while it can drive its owner's Mac Chrome.

The desktop's Mac Chrome is signed in as the session's owner, so it serves only sessions
nobody else can post into. Two rules decide that, and both must hold:

- **Access:** no one but the owner can add input now. That means no editor, manager or
  public-edit grant, no project share, and no shared side-chat source, using the existing
  owner-private boundary with a bounded grant read.
- **Provenance:** no input from anyone else ever reached the session. A turn-starting input
  that isn't the owner's own marks the session for good (:data:`FOREIGN_INPUT_LABEL_KEY`),
  so Mac Chrome is off for it from then on, while the embedded browser keeps working. That
  covers a message or slash command posted by an admin or another person, a peer message
  from a session that isn't itself eligible, writable terminal input from anyone but the
  owner, and a session launched by one that isn't.

Marks are written only while ``chrome_browser`` is on, so the off path adds no reads or
writes. Input taken while it was off isn't remembered.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Protocol

from omnigent.chrome_browser_desktop_binding import FOREIGN_INPUT_LABEL_KEY
from omnigent.errors import OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, deployment_gate_enabled
from omnigent.server.routes._auth_helpers import is_session_owner
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import Conversation
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)


class _ServedBy(Protocol):
    """A request, WebSocket or server-side event context: anything with its app."""

    @property
    def app(self) -> Any: ...


# The owner-private check reads at most this many of a session's grants; a session with
# more counts as shared, so the read stays bounded and fails closed.
OWNER_PRIVATE_GRANT_PAGE = 50


def mac_chrome_on(connection: _ServedBy) -> bool:
    """Whether the Chrome browser, Mac Chrome included, is on for this request, failing closed.

    Not ``chrome_browser_agent_tools``: that holds agents back from the host's Chrome until
    it has an egress proxy, while the desktop enforces its URL policy on the Mac.
    """
    flags = getattr(connection.app.state, "feature_flags", FeatureFlags())
    return deployment_gate_enabled(lambda: flags.enabled(Feature.CHROME_BROWSER), "chrome_browser")


def foreign_input_marked(labels: Mapping[str, str] | None) -> bool:
    """Whether these labels record input from someone other than the session's owner."""
    return bool(labels) and FOREIGN_INPUT_LABEL_KEY in labels


def any_foreign_input(rows: Mapping[str, Conversation | None]) -> bool:
    """Whether any of these rows, read with the mark, records someone else's input."""
    return any(row is not None and foreign_input_marked(row.labels) for row in rows.values())


def session_takes_only_owner_input(
    session_id: str,
    owner: str | None,
    *,
    multi_user: bool,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    conversation_cache: dict[str, Conversation | None],
) -> bool:
    """
    Whether the session passes both rules for *owner*: only they can add input to it now,
    and no session its input comes through (it, its parents, a side chat's source) is
    marked for input from anyone else.

    The access rule is the existing owner-private boundary: no one else holds edit access
    (a grant, public edit or a project share) to its root, nor to the source of a side chat
    it belongs to. Grants are read one bounded page at a time, failing closed. The marks
    are read in the same walk, so they cost no extra query.

    :param multi_user: Whether the server has signed-in users (an auth provider).
    :param conversation_cache: Rows this request already read, with the ownership labels
        and the foreign-input mark; filled with the rows the walk reads.
    """
    if not multi_user or owner == RESERVED_USER_LOCAL:
        # One local user: only the owner can post. Its own session's mark still counts.
        session = conversation_cache.get(session_id)
        if session is None:
            session = conversation_store.get_conversation(
                session_id, label_keys=(FOREIGN_INPUT_LABEL_KEY,)
            )
        return session is None or not foreign_input_marked(session.labels)
    if owner is None or permission_store is None:
        return False
    try:
        require_owned_session(
            session_id,
            owner,
            conversation_store,
            permission_store,
            private=True,
            owner_private=True,
            allow_inactive=True,
            label_keys=(FOREIGN_INPUT_LABEL_KEY,),
            conversation_cache=conversation_cache,
            grant_page_limit=OWNER_PRIVATE_GRANT_PAGE,
        )
    except OmnigentError:
        return False
    return not any_foreign_input(conversation_cache)


def is_foreign_author(
    author: str | None,
    conversation: Conversation,
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether input written by *author* isn't the session owner's own (admins included)."""
    if auth_provider is None or author == RESERVED_USER_LOCAL:
        return False
    return not is_session_owner(
        author, conversation, auth_provider=auth_provider, permission_store=permission_store
    )


async def launched_session_labels(
    connection: _ServedBy,
    source: Conversation,
    owner: str | None,
    *,
    multi_user: bool,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> dict[str, str]:
    """The mark for a session *source*'s agent starts, when others can steer that agent.

    :returns: ``{FOREIGN_INPUT_LABEL_KEY: "1"}`` for a source that couldn't drive the owner's
        Mac Chrome itself, else ``{}``; always ``{}`` while ``chrome_browser`` is off.
    """
    if not mac_chrome_on(connection):
        return {}
    if await asyncio.to_thread(
        session_takes_only_owner_input,
        source.id,
        owner,
        multi_user=multi_user,
        conversation_store=conversation_store,
        permission_store=permission_store,
        conversation_cache={},
    ):
        return {}
    return {FOREIGN_INPUT_LABEL_KEY: "1"}


async def mark_foreign_input(
    conversation_store: ConversationStore, session_id: str, *, reason: str
) -> None:
    """Record for good that someone other than the owner reached the session's agent."""
    await asyncio.to_thread(
        conversation_store.set_labels, session_id, {FOREIGN_INPUT_LABEL_KEY: "1"}
    )
    _logger.info("Session %s took input from %s; Mac Chrome is off for it", session_id, reason)
