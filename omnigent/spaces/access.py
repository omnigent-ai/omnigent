"""Who may do what with a space.

:class:`SpaceAccess` answers two questions for the space routes: a viewer's
permissions on one space, and which other people's spaces reach a viewer.
The default, :class:`PermissionStoreSpaceAccess`, gives the owner everything
and everyone else what their grants in the server's
:class:`~omnigent.stores.permission_store.PermissionStore` give them, the way
sessions and workflows are shared. A deployment with its own access model passes
another implementation to ``create_app(space_access=...)``.

"Can use as template" (:data:`TEMPLATE_ONLY`) is the only grant a space shared in template
mode takes. It reaches the space's ``code/`` alone: its published revisions, publication and
settings (mode, name, owner), never its metadata or ``data/``. The service reads a template by
its template ID (:meth:`SpaceStore.template_id`, the space's ID in the bundled store, the
``code/`` folder's on a store backed by folder permissions) and asks
:meth:`SpaceAccess.can_use_template`, so such a store maps the grant to read on that folder.

Nothing anyone keeps for themselves is in a space's files: each user's drafts, records of its
viewer collections and space session are in their own files
(:meth:`SpaceStore.user_files`), so no grant on a space reaches them and a store backed by
folder permissions grants nothing on those folders.
"""

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final, Literal

from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.session_sharing import LEVEL_SPACE_TEMPLATE, SPACE_GRANT_LEVELS_BY_MODE
from omnigent.stores.permission_store import MAX_SHARED_SPACES_PAGE_SIZE, PermissionStore
from omnigent.stores.space_store import Space, SpaceStore

SharedVia = Literal["user", "group"]
# The most shared spaces one page of a viewer's list holds.
MAX_SHARED_SPACES = MAX_SHARED_SPACES_PAGE_SIZE
# Pages of a space's grants the mode check reads.
_MODE_CHECK_PAGES = 4


@dataclass(frozen=True)
class SpacePermissions:
    """What a viewer may do with one space.

    :param read: Open it, read its records, comments and action ledger.
    :param write_data: Change its records and comments.
    :param publish: Upload and publish revisions, rename it, request actions and
        register a space session.
    :param manage: Delete it, change who it is shared with, and approve new
        capabilities on publish.
    :param use_template: Create a space of one's own from its published code (and its
        starter data), without opening it. Everyone who can read it can, and so can a
        "Can use as template" grantee, who can do nothing else with it.
    :param withheld: Set only with everything else false: the deployment's policy keeps the
        space from the viewer for now, or couldn't be read, though it may still be shared with
        them. They are refused like anyone without access, but their pin and "Shared with
        you" entry are kept, hidden, for when the policy allows it again.
    """

    read: bool = False
    write_data: bool = False
    publish: bool = False
    manage: bool = False
    use_template: bool = False
    withheld: bool = False

    def to_dict(self) -> dict[str, bool]:
        """What the viewer may do, for clients; not that a space is withheld."""
        return {
            "read": self.read,
            "write_data": self.write_data,
            "publish": self.publish,
            "manage": self.manage,
            "use_template": self.use_template,
        }


NO_ACCESS = SpacePermissions()
WITHHELD = SpacePermissions(withheld=True)
FULL_ACCESS = SpacePermissions(
    read=True, write_data=True, publish=True, manage=True, use_template=True
)
TEMPLATE_ONLY = SpacePermissions(use_template=True)


def permissions_for_level(level: int | None) -> SpacePermissions:
    """The permissions a grant level gives; owners get :data:`FULL_ACCESS`."""
    if level is None or level < LEVEL_SPACE_TEMPLATE:
        return NO_ACCESS
    if level >= LEVEL_MANAGE:
        return FULL_ACCESS
    if level >= LEVEL_EDIT:
        return SpacePermissions(read=True, write_data=True, publish=True, use_template=True)
    if level >= LEVEL_READ:
        return SpacePermissions(read=True, use_template=True)
    return TEMPLATE_ONLY


def workspace_registration(registration: str | None) -> str | None:
    """The registration spaces are owned under: the account's *registration* within the
    workspace the request is scoped to (:func:`~omnigent.db.db_models.workspace_scope`).

    One user ID can stand for different people in different workspaces of a multi-tenant
    server, and one space store can serve them all, so a space belongs to its owner only in
    the workspace it was made in. The single-workspace default keeps the bare registration.
    """
    workspace = current_workspace_id()
    if workspace == DEFAULT_WORKSPACE_ID:
        return registration
    return f"w{workspace}" if registration is None else f"w{workspace}:{registration}"


# Within :func:`one_registration_read`: each user's registration as read so far, or
# ``_UNREGISTERED`` for one read with none. A user absent from it has not been read.
_registration_reads: ContextVar[dict[str, object] | None] = ContextVar(
    "space_registration_reads", default=None
)
_UNREGISTERED: Final = object()


@contextlib.contextmanager
def one_registration_read() -> Iterator[None]:
    """Read each user's account registration from the store at most once in the block, so one
    admission's identity check and its access check share the answer (no registration
    included) instead of reading it twice. Each block starts afresh."""
    token = _registration_reads.set({})
    try:
        yield
    finally:
        _registration_reads.reset(token)


# Accounts one statement reads at most: a store may read each as a column of its own, and this
# stays well under every database's column limit (PostgreSQL's is 1,664).
REGISTRATIONS_PER_READ = 500


def _read_registrations(store: PermissionStore, user_ids: Sequence[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for start in range(0, len(user_ids), REGISTRATIONS_PER_READ):
        found.update(store.account_registrations(user_ids[start : start + REGISTRATIONS_PER_READ]))
    return found


def account_registrations(store: PermissionStore, user_ids: Sequence[str]) -> dict[str, str]:
    """:meth:`PermissionStore.account_registrations`, reading only users the enclosing
    :func:`one_registration_read` has not read yet, at most :data:`REGISTRATIONS_PER_READ` to a
    statement."""
    reads = _registration_reads.get()
    if reads is None:
        return _read_registrations(store, list(dict.fromkeys(user_ids)))
    unread = [user_id for user_id in dict.fromkeys(user_ids) if user_id not in reads]
    if unread:
        found = _read_registrations(store, unread)
        for user_id in unread:
            reads[user_id] = found.get(user_id, _UNREGISTERED)
    return {
        user_id: registration
        for user_id in user_ids
        if isinstance(registration := reads[user_id], str)
    }


def account_space_registration(store: PermissionStore | None, user_id: str) -> str | None:
    """The registration under which *user_id*'s spaces are owned in this workspace.

    A database read, unless an enclosing :func:`one_registration_read` already read one for
    the user (then only the gone check remains). Spaces belong to the account's registration,
    which a password change keeps.
    An account without one (activated from a sharing placeholder, or an SSO identity) is
    still itself and gets none. Whether the account is gone comes from the same read.

    :raises OmnigentError: ``UNAUTHORIZED`` when the account is gone (deleted, or its name
        registered again since): its writes would land where no cleanup looks, or under
        the new account.
    """
    if store is None:
        return workspace_registration(None)
    reads = _registration_reads.get()
    if reads is not None and isinstance(known := reads.get(user_id), str):
        return workspace_registration(known)
    if reads is not None and reads.get(user_id) is _UNREGISTERED:
        # The block's batch read found no registration: only whether the account is gone is left.
        raw = None
        gone = user_id in store.outlived_accounts([user_id]) or user_id in store.deleted_accounts(
            [user_id]
        )
    else:
        raw, gone = store.account_registration_state(user_id)
    if gone:
        raise OmnigentError("This account was deleted; sign in again", code=ErrorCode.UNAUTHORIZED)
    if reads is not None:
        reads[user_id] = raw if raw is not None else _UNREGISTERED
    return workspace_registration(raw)


def workspace_registrations(
    store: PermissionStore | None, user_ids: Sequence[str]
) -> dict[str, str | None]:
    """:func:`workspace_registration` for each of *user_ids*, from *store*'s accounts."""
    found = account_registrations(store, user_ids) if store is not None else {}
    return {user_id: workspace_registration(found.get(user_id)) for user_id in user_ids}


def owned_by(space: Space, user_id: str, registration: str | None) -> bool:
    """Whether *user_id*'s registration *registration* owns *space*.

    The registration (:meth:`PermissionStore.account_registrations`) tells a username
    registered again from the deleted account that held it before, so the new account never
    reaches the old one's spaces, even where a copy of them survived (another server's
    space directory), while a password change keeps them.
    """
    return space.owner_id == user_id and space.owner_registration == registration


@dataclass(frozen=True)
class SharedSpace:
    """Someone else's space a viewer can read, and how it reaches them."""

    space: Space
    shared_via: SharedVia


@dataclass(frozen=True)
class SharedPage:
    """One page of the spaces shared with a viewer.

    :param next_cursor: Where the next page starts, or ``None`` after the last. A page
        can be short, or empty, and still continue.
    """

    items: list[SharedSpace]
    next_cursor: str | None


class SpaceAccess(ABC):
    """A deployment's access rules for spaces. Blocking; called off the event loop."""

    def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
        """Whether a grant on the space is one share mode *mode* doesn't take (in
        :data:`SPACE_GRANT_LEVELS_BY_MODE`). A template is checked for one under the space's
        lifecycle lock right after its mode is saved, so an ordinary grant that landed while
        it was being created is found. The default keeps no grants."""
        del space_id, mode
        return False

    def can_use_template(
        self,
        viewer_id: str,
        template_id: str,
        owner_id: str,
        owner_registration: str | None = None,
    ) -> bool:
        """Whether *viewer_id* may use the space whose ``code/`` scope is *template_id* as a
        template, deciding from the template ID and the owner its settings name, never from
        the space's own metadata (a template grant reaches ``code/`` only).

        The service lets the owner through before asking, so the default, for a deployment
        that doesn't share spaces, refuses everyone else.

        :raises AccessWithheld: When a policy refuses it only for now, or couldn't be read: the
            viewer gets the same answer as for ``False``, but keeps the link they opened.
        """
        del viewer_id, template_id, owner_id, owner_registration
        return False

    def same_user(self, left: str, right: str) -> bool:
        """Whether usernames *left* and *right* name one user, for the service's checks of
        whether the viewer is the owner a space's settings name (a template's owner, and the
        repair of settings that name someone else). The default compares them exactly; a
        deployment whose usernames ignore case says so here."""
        return left == right

    @property
    def lists_shared(self) -> bool:
        """Whether :meth:`shared_with` can list the spaces shared with a viewer.

        A store that can't (one backed by folder permissions, where nothing indexes who a
        folder is shared with) returns ``False``: the viewer's "Shared with you" is then
        the spaces they have opened, each checked again for access.
        """
        return True

    @abstractmethod
    def permissions(self, viewer_id: str, space: Space) -> SpacePermissions:
        """What *viewer_id* may do with *space*; :data:`NO_ACCESS` hides it."""

    def permissions_many(
        self, viewer_id: str, spaces: Sequence[Space]
    ) -> dict[str, SpacePermissions]:
        """:meth:`permissions` for several spaces, keyed by ID.

        The default asks one at a time; an implementation can batch its lookups.
        """
        return {space.id: self.permissions(viewer_id, space) for space in spaces}

    @abstractmethod
    def shared_with(
        self, viewer_id: str, *, limit: int = MAX_SHARED_SPACES, cursor: str | None = None
    ) -> SharedPage:
        """One page of other people's spaces *viewer_id* can read or use as a template.

        Leaves out the viewer's own spaces and those they reach only through a
        role that reads everything, such as an administrator's.

        :param limit: The most spaces on the page, 1 to :data:`MAX_SHARED_SPACES`.
        :param cursor: The previous page's ``next_cursor``, or ``None`` to start.
        """

    def forget(self, space_id: str) -> None:  # noqa: B027 - optional hook
        """Drop any sharing state kept for a deleted space. The default keeps none."""


def _current(space: Space, registrations: dict[str, str | None]) -> bool:
    """Whether *space*'s owner registration is still its owner's: a username deleted and
    registered again leaves the old registration's spaces shared with no one."""
    return space.owner_registration == registrations.get(space.owner_id)


class PermissionStoreSpaceAccess(SpaceAccess):
    """Owner plus space grants in the :class:`PermissionStore` (see module docstring)."""

    def __init__(self, store: SpaceStore, permission_store: PermissionStore | None) -> None:
        """
        :param store: Resolves the spaces the grants name.
        :param permission_store: Keeps space grants; ``None``, or a store that
            does not support them, leaves every space private to its owner.
        """
        self._store = store
        self._permission_store = permission_store

    def _registrations(self, user_ids: Sequence[str]) -> dict[str, str | None]:
        return workspace_registrations(self._permission_store, user_ids)

    def _grants(self) -> PermissionStore | None:
        store = self._permission_store
        return store if store is not None and store.supports_space_grants else None

    @property
    def lists_shared(self) -> bool:
        """Grants in the permission store are listed by grantee, when it keeps any."""
        return self._grants() is not None

    def has_grants_outside_mode(self, space_id: str, mode: str) -> bool:
        """Reads at most :data:`_MODE_CHECK_PAGES` pages of the space's grants; more than that
        count as a mismatch."""
        grants = self._grants()
        if grants is None:
            return False
        allowed = SPACE_GRANT_LEVELS_BY_MODE[mode]
        cursor: str | None = None
        for _ in range(_MODE_CHECK_PAGES):
            page, cursor = grants.list_for_space(space_id, after_user_id=cursor)
            if any(grant.level not in allowed for grant in page):
                return True
            if cursor is None:
                return False
        return True

    def can_use_template(
        self,
        viewer_id: str,
        template_id: str,
        owner_id: str,
        owner_registration: str | None = None,
    ) -> bool:
        """The owner, or a grant at any level on the space the template ID names (in this
        store, the space's own ID)."""
        registrations = self._registrations([viewer_id, owner_id])
        if viewer_id == owner_id and registrations.get(viewer_id) == owner_registration:
            return True
        grants = self._grants()
        if grants is None or viewer_id == RESERVED_USER_LOCAL:
            return False
        if owner_id in grants.deleted_accounts([owner_id]):
            return False
        # Unconditional, as for ordinary access: a username registered again (None included)
        # never inherits the deleted account's template.
        if registrations.get(owner_id) != owner_registration:
            return False
        level = grants.resolve_space_access(grants.caller_principals(viewer_id), template_id)
        return level is not None and level >= LEVEL_SPACE_TEMPLATE

    def permissions(self, viewer_id: str, space: Space) -> SpacePermissions:
        return self.permissions_many(viewer_id, [space])[space.id]

    def permissions_many(
        self, viewer_id: str, spaces: Sequence[Space]
    ) -> dict[str, SpacePermissions]:
        registrations = self._registrations([viewer_id, *(space.owner_id for space in spaces)])
        mine = registrations.get(viewer_id)
        result = {space.id: FULL_ACCESS for space in spaces if owned_by(space, viewer_id, mine)}
        others = [space for space in spaces if space.id not in result]
        grants = self._grants()
        if not others or grants is None or viewer_id == RESERVED_USER_LOCAL:
            return {**result, **{space.id: NO_ACCESS for space in others}}
        # A deleted owner's spaces stop being shared at once.
        deleted = grants.deleted_accounts(sorted({space.owner_id for space in others}))
        principals = grants.caller_principals(viewer_id)
        for space in others:
            if space.owner_id in deleted or not _current(space, registrations):
                result[space.id] = NO_ACCESS
            else:
                level = grants.resolve_space_access(principals, space.id)
                result[space.id] = permissions_for_level(level)
        return result

    def shared_with(
        self, viewer_id: str, *, limit: int = MAX_SHARED_SPACES, cursor: str | None = None
    ) -> SharedPage:
        grants = self._grants()
        if grants is None or viewer_id == RESERVED_USER_LOCAL:
            return SharedPage([], None)
        principals = grants.caller_principals(viewer_id)
        # Skip, but do not delete, grants for spaces absent from this store; a page can come
        # back short and still continue.
        ids, next_cursor = grants.list_spaces_shared_with(
            principals, limit=limit, after_space_id=cursor
        )
        found = self._store.get_many(ids)
        owners = sorted({space.owner_id for space in found.values()})
        deleted = grants.deleted_accounts(owners) if owners else set()
        registrations = self._registrations(owners)
        shared: list[SharedSpace] = []
        for space_id in ids:
            space = found.get(space_id)
            if (
                space is None
                or space.owner_id == viewer_id
                or space.owner_id in deleted
                or not _current(space, registrations)
            ):
                continue
            direct = grants.resolve_space_access([viewer_id], space_id) is not None
            shared.append(SharedSpace(space, "user" if direct else "group"))
        return SharedPage(shared, next_cursor)

    def forget(self, space_id: str) -> None:
        grants = self._grants()
        if grants is not None:
            grants.delete_for_space(space_id)
