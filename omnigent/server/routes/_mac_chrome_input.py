"""Who may steer a session's agent while it can drive its owner's Mac Chrome.

The desktop's Mac Chrome is signed in as the session's owner, so it serves only sessions
nobody else can post into. Two rules decide that, and both must hold:

- **Access:** no one but the owner can add input now. That means no commenter, editor,
  manager or public-edit grant, no project share, and no shared side-chat source, using the
  existing owner-private boundary with a bounded grant read.
- **Provenance:** no input from anyone else ever reached the session's tree. Input that
  isn't the owner's own marks the session and its tree's root for good
  (:data:`FOREIGN_INPUT_LABEL_KEY`), since a child's results reach its parents, so Mac
  Chrome is off for the whole tree from then on, while the embedded browser keeps working.
  That covers any write to the session by someone with comment or edit access who isn't its
  owner, admins included, of any event type or route (:class:`ForeignSessionWriteMiddleware`);
  a runner-attributed author who isn't the owner, or a peer message from a session that
  isn't itself eligible; writable terminal input from anyone but the owner; a session
  launched by one that isn't; and a child created by one, or by someone else.

Mac Chrome also needs the tree's root to carry :data:`PROVENANCE_TRACKED_LABEL_KEY`, stamped
when a top-level session is created with ``chrome_browser`` on, so sessions from before the
flag was turned on never qualify. Marks follow that stamp, not the flag: a tracked tree
records others' input whatever ``chrome_browser`` reads for the writer (off, ramped per user,
or failing closed), so turning the flag off and on again leaves nothing unrecorded. An
untracked tree can never drive Mac Chrome, so it marks nothing.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Mapping
from typing import Any, Final, Protocol

import cachetools
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.chrome_browser_desktop_binding import (
    FOREIGN_INPUT_LABEL_KEY,
    PROVENANCE_TRACKED_LABEL_KEY,
)
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.permission import SessionPermission
from omnigent.errors import OmnigentError
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL, AuthProvider, level_satisfies
from omnigent.server.feature_flags import Feature, FeatureFlags, deployment_gate_enabled
from omnigent.server.permissions import authorized_write_hook
from omnigent.server.routes._auth_helpers import is_session_owner
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import Conversation
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)
# Stands in for a server's auth provider where only "users sign in" matters.
_SIGNED_IN: Final[Any] = object()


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


# The labels a provenance check reads on each row it walks.
PROVENANCE_LABEL_KEYS: Final[tuple[str, ...]] = (
    FOREIGN_INPUT_LABEL_KEY,
    PROVENANCE_TRACKED_LABEL_KEY,
)


def provenance_clean(
    session: Conversation,
    rows: Mapping[str, Conversation | None],
    conversation_store: ConversationStore,
) -> bool:
    """Whether no one else's input reached *session*: none of *rows* is marked, and its
    tree's root was created while marks were tracked.

    Blocking when the root isn't among *rows*: it reads the root's labels.

    :param rows: The session and the rows its input comes through, read with
        :data:`PROVENANCE_LABEL_KEYS`.
    """
    return not any_foreign_input(rows) and tree_tracked(session, conversation_store, rows)


def tree_tracked(
    session: Conversation,
    conversation_store: ConversationStore,
    rows: Mapping[str, Conversation | None] | None = None,
) -> bool:
    """Whether *session*'s tree's root carries the tracked stamp. Only such a tree can drive
    Mac Chrome, and others' input to it is marked whether or not ``chrome_browser`` is on.

    The stamp never changes after creation. Blocking when the root is neither *session* nor
    among *rows*: it reads the root's stamp.

    :param session: Read with all labels or with :data:`PROVENANCE_TRACKED_LABEL_KEY`.
    :param rows: Rows this request already read, the same way.
    """
    root_id = session.root_conversation_id
    root = session if root_id == session.id else (rows or {}).get(root_id)
    labels = (
        root.labels
        if root is not None
        else conversation_store.get_labels(root_id, (PROVENANCE_TRACKED_LABEL_KEY,))
    )
    return bool(labels) and PROVENANCE_TRACKED_LABEL_KEY in labels


def stamp_provenance_tracking(
    connection: _ServedBy, labels: dict[str, str], *, parent_session_id: str | None
) -> None:
    """Stamp a top-level session's creation labels as tracked while ``chrome_browser`` is
    on. Call after the client's labels are checked, so only the server sets it.
    """
    if parent_session_id is None and mac_chrome_on(connection):
        labels[PROVENANCE_TRACKED_LABEL_KEY] = "1"


def session_takes_only_owner_input(
    session_id: str,
    owner: str | None,
    *,
    multi_user: bool,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    conversation_cache: dict[str, Conversation | None],
    grant_cache: dict[str, SessionPermission | None] | None = None,
) -> bool:
    """
    Whether the session passes both rules for *owner*: only they can add input to it now,
    and no session its input comes through (it, its parents, a side chat's source) is
    marked for input from anyone else.

    The access rule is the existing owner-private boundary: no one else holds comment or
    edit access (a grant, public edit or a project share) to its root, nor to the source of
    a side chat it belongs to. Grants are read one bounded page at a time, failing closed.
    The marks are read in the same walk, so they cost no extra query.

    :param multi_user: Whether the server has signed-in users (an auth provider).
    :param conversation_cache: Rows this request already read, with the ownership labels
        and the provenance labels; filled with the rows the walk reads.
    :param grant_cache: *owner*'s grants this request already read, by session.
    """
    if not multi_user or owner == RESERVED_USER_LOCAL:
        # One local user: only the owner can post. Its own session's mark still counts.
        session = conversation_cache.get(session_id)
        if session is None:
            session = conversation_store.get_conversation(
                session_id, label_keys=PROVENANCE_LABEL_KEYS
            )
        return session is None or provenance_clean(
            session, {session.id: session}, conversation_store
        )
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
            label_keys=PROVENANCE_LABEL_KEYS,
            conversation_cache=conversation_cache,
            grant_page_limit=OWNER_PRIVATE_GRANT_PAGE,
            grant_cache=grant_cache,
        )
    except OmnigentError:
        return False
    session = conversation_cache.get(session_id)
    return session is not None and provenance_clean(
        session, conversation_cache, conversation_store
    )


def is_foreign_author(
    author: str | None,
    conversation: Conversation,
    *,
    multi_user: bool,
    permission_store: PermissionStore | None,
) -> bool:
    """Whether input written by *author* isn't the session owner's own (admins included)."""
    if not multi_user or author == RESERVED_USER_LOCAL or permission_store is None:
        return False
    return not is_session_owner(
        author, conversation, auth_provider=_SIGNED_IN, permission_store=permission_store
    )


async def launched_session_labels(
    source: Conversation,
    owner: str | None,
    *,
    multi_user: bool,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    source_reads: tuple[Mapping[str, Conversation | None], dict[str, SessionPermission | None]]
    | None = None,
) -> dict[str, str]:
    """The mark for a session *source*'s agent starts in a tracked tree, when others can
    steer that agent.

    :param source_reads: The rows (all labels) and *owner*'s grants this request's check of
        *source* already read, so they aren't read again.
    :returns: ``{FOREIGN_INPUT_LABEL_KEY: "1"}`` for a source that couldn't drive the owner's
        Mac Chrome itself, else ``{}``.
    """
    if await asyncio.to_thread(
        session_takes_only_owner_input,
        source.id,
        owner,
        multi_user=multi_user,
        conversation_store=conversation_store,
        permission_store=permission_store,
        # A copy: rows this walk reads carry only the labels it needs.
        conversation_cache=dict(source_reads[0]) if source_reads else {},
        grant_cache=source_reads[1] if source_reads else None,
    ):
        return {}
    return {FOREIGN_INPUT_LABEL_KEY: "1"}


async def foreign_child_labels(
    parent: Conversation,
    creator: str | None,
    launched: dict[str, str],
    *,
    multi_user: bool,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> dict[str, str]:
    """The mark for a child of *parent* in a tracked tree, marking that tree too when the
    child is foreign.

    Foreign: its launching agent is (*launched* says so), or someone other than the tree's
    owner creates it. Child creation isn't a write to the parent's own routes, so the
    session write middleware doesn't see it.
    """
    foreign = bool(launched) or await asyncio.to_thread(
        is_foreign_author,
        creator,
        parent,
        multi_user=multi_user,
        permission_store=permission_store,
    )
    if not foreign:
        return {}
    await mark_foreign_input(conversation_store, parent, reason="a child session")
    return {FOREIGN_INPUT_LABEL_KEY: "1"}


async def mark_foreign_input(
    conversation_store: ConversationStore,
    session: Conversation,
    *,
    reason: str,
    root_labels: Mapping[str, str] | None = None,
) -> None:
    """Record for good that someone other than the owner reached the session's agent.

    Marks the session and the root of its tree: what a child's agent took in reaches its
    parents through its results and history, so the whole tree loses Mac Chrome. The
    session's own mark keeps a fork of it marked too. A mark already there isn't rewritten.

    :param session: The session as the caller read it; its labels say whether it's marked
        when they were read with the mark.
    :param root_labels: The root's labels as the caller read them with the mark, if it did.
    """
    await asyncio.to_thread(
        mark_foreign_input_sync,
        conversation_store,
        session,
        reason=reason,
        root_labels=root_labels,
    )


def mark_foreign_input_sync(
    conversation_store: ConversationStore,
    session: Conversation,
    *,
    reason: str,
    root_labels: Mapping[str, str] | None = None,
) -> None:
    """Blocking :func:`mark_foreign_input`, for a caller already off the event loop."""
    targets: list[str] = []
    root = session.root_conversation_id
    if root != session.id:
        if root_labels is None:
            root_labels = conversation_store.get_labels(root, (FOREIGN_INPUT_LABEL_KEY,))
        if not foreign_input_marked(root_labels):
            targets.append(root)
    # The root first: a marked session then always has a marked root, so a later write
    # that finds the session marked has nothing left to do.
    if not foreign_input_marked(session.labels):
        targets.append(session.id)
    for target in targets:
        conversation_store.set_labels(target, {FOREIGN_INPUT_LABEL_KEY: "1"})
    if targets:
        _logger.info(
            "Session %s took input from %s; Mac Chrome is off for its tree", session.id, reason
        )


_SESSION_WRITE_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SESSION_PATH: Final[re.Pattern[str]] = re.compile(
    r"^/v1/sessions/(?P<session_id>[^/]+)(?P<rest>/.*)?$"
)
# Writes that reach neither the agent nor its history: marking a session read, the
# owner-only desktop binding, and claiming or promoting a browser action (its result is
# a write).
_NOT_INPUT_ROUTES: Final[frozenset[str]] = frozenset(
    {
        "/read-state",
        "/resources/chrome_browser/desktop",
        "/resources/chrome_browser/desktop/bind_if_unbound",
    }
)
_NOT_INPUT_ROUTE_PREFIXES: Final[tuple[str, ...]] = (
    "/browser/action_claim/",
    "/browser/action_promote/",
)


def _routed_path(scope: Scope) -> str:
    """The path routes match, without the prefix a parent app mounts this one under."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        return path[len(root_path) :] or "/"
    return path


def _feeds_the_session(rest: str) -> bool:
    return rest not in _NOT_INPUT_ROUTES and not rest.startswith(_NOT_INPUT_ROUTE_PREFIXES)


class ForeignSessionWriteMiddleware:
    """
    Mark a session when someone other than its owner writes to it.

    The one choke point for every session write route (events of any type and role,
    approvals, comments, uploads, settings, and so on). For a caller who isn't the root
    owner it arms :func:`~omnigent.server.permissions.authorized_write_hook` around the
    route: when the route's own authorization lets them act on the session at comment
    level or above, admins included, the session is marked right then, before the route stores
    the input, so its runner can't act on it first. The decision is the route's, from the
    same read, so a write it accepts is always marked and one it refuses never is: a reader
    can't take Mac Chrome away by trying. The owner's own writes, the runner's event posts
    among them, cost a cached comparison and no query. It runs whatever ``chrome_browser`` reads
    for the caller, since the target tree's stamp decides; a session in an untracked tree
    costs one read of its row (and its root's stamp) per replica, then none.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_provider: AuthProvider | None,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
    ) -> None:
        self._app = app
        self._auth_provider = auth_provider
        self._conversations = conversation_store
        self._permissions = permission_store
        # (session id, user) pairs whose writes are the owner's own; ownership doesn't move.
        # Session ids repeat across workspaces (imports), so entries are per workspace.
        self._owners: WorkspaceScopedCache[tuple[str, str], bool] = WorkspaceScopedCache(
            lambda: cachetools.LRUCache(maxsize=4096)
        )
        # Sessions known to be marked; a mark is never cleared, so later writes need no read.
        self._marked: WorkspaceScopedCache[str, bool] = WorkspaceScopedCache(
            lambda: cachetools.LRUCache(maxsize=4096)
        )
        # Sessions in untracked trees, which mark nothing; the stamp never changes.
        self._untracked: WorkspaceScopedCache[str, bool] = WorkspaceScopedCache(
            lambda: cachetools.LRUCache(maxsize=4096)
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        pending: _PendingForeignWrite | None = None
        if (
            scope["type"] == "http"
            and scope["method"] in _SESSION_WRITE_METHODS
            and self._auth_provider is not None
            and self._permissions is not None
            and (match := _SESSION_PATH.match(_routed_path(scope))) is not None
            and _feeds_the_session(match["rest"] or "")
        ):
            # Collection routes such as ``/v1/sessions/orchestrated`` name no session.
            session_id = parse_uuid(match["session_id"])
            if session_id is not None:
                pending = await self._non_owner_write(Request(scope), session_id)
        if pending is None:
            await self._app(scope, receive, send)
            return
        with authorized_write_hook(pending.authorized):
            await self._app(scope, receive, send)
        if pending.marked:
            self._marked[pending.session.id] = True

    async def _non_owner_write(
        self, request: Request, session_id: str
    ) -> _PendingForeignWrite | None:
        """The write to mark if its route authorizes it, or ``None`` when no route
        decision could call for a mark."""
        assert self._auth_provider is not None and self._permissions is not None
        try:
            user_id = self._auth_provider.get_user_id(request)
        except Exception:  # noqa: BLE001 -- the route answers a failed sign-in itself
            return None
        if user_id is None or user_id == RESERVED_USER_LOCAL:
            return None
        if (
            (session_id, user_id) in self._owners
            or session_id in self._marked
            or session_id in self._untracked
        ):
            return None
        session = await asyncio.to_thread(
            self._conversations.get_conversation,
            session_id,
            label_keys=PROVENANCE_LABEL_KEYS,
        )
        if session is None:
            return None
        # Marking writes the root before the session, so nothing is left to mark.
        if foreign_input_marked(session.labels):
            self._marked[session_id] = True
            return None
        root_id = session.root_conversation_id
        root_labels = (
            session.labels
            if root_id == session_id
            else await asyncio.to_thread(
                self._conversations.get_labels, root_id, PROVENANCE_LABEL_KEYS
            )
        )
        if not root_labels or PROVENANCE_TRACKED_LABEL_KEY not in root_labels:
            self._untracked[session_id] = True
            return None
        # The caller's own grant on the root, by primary key and uncached: an owner's
        # writes, the runner's event posts among them, are theirs, and ownership doesn't
        # change, so it's remembered.
        grant = await asyncio.to_thread(self._permissions.get, user_id, root_id)
        if grant is not None and level_satisfies(grant.level, LEVEL_OWNER):
            self._owners[(session_id, user_id)] = True
            return None
        return _PendingForeignWrite(self._conversations, session, user_id, root_labels=root_labels)


class _PendingForeignWrite:
    """A write by someone other than the owner, marked if its route authorizes it."""

    def __init__(
        self,
        conversation_store: ConversationStore,
        session: Conversation,
        user_id: str,
        *,
        root_labels: Mapping[str, str],
    ) -> None:
        self._conversations = conversation_store
        self.session = session
        self._user_id = user_id
        self._root_labels = root_labels
        self._lock = threading.Lock()
        self.marked = False

    def authorized(self, user_id: str | None, conversation_id: str, level: int) -> None:
        """Mark the session when the route lets this caller act on it at comment level or above.

        Called from the route's authorization, usually in its worker thread, before the
        route stores anything.
        """
        del level
        if user_id != self._user_id or parse_uuid(conversation_id) != self.session.id:
            return
        with self._lock:
            if self.marked:
                return
            mark_foreign_input_sync(
                self._conversations,
                self.session,
                reason=f"a write by {user_id}",
                root_labels=self._root_labels,
            )
            self.marked = True
