"""Permission store — manages session-level access grants.

Each grant is a ``(user_id, conversation_id, level)`` triple where
level is an integer: 1=read, 2=edit, 3=manage, 4=owner, 5=comment (ranked
between read and edit; see :func:`omnigent.server.auth.level_rank`). The ``"__public__"``
sentinel user ID represents public link access, capped by the live server policy.

Scheduled tasks (automations) have grants of the same shape, keyed by
``scheduled_task_id``. Stores opt in through
:attr:`PermissionStore.supports_scheduled_task_grants`. Saved workflows have them
too, keyed by ``workflow_id``, behind :attr:`PermissionStore.supports_workflow_grants`,
and so do spaces, keyed by ``space_id``, behind
:attr:`PermissionStore.supports_space_grants`.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TypeVar

from omnigent.entities import (
    Account,
    Project,
    ResolvedAccess,
    ScheduledTaskPermission,
    SessionPermission,
    SpacePermission,
    WorkflowPermission,
)
from omnigent.errors import ErrorCode, OmnigentError

# Largest page a grants list returns; the session permissions route allows the same.
MAX_GRANTS_PAGE_SIZE = 1000
# Largest page of automations shared with a caller; each is loaded and serialized.
MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE = 100
# Largest page of workflows shared with a caller; each is loaded and serialized.
MAX_SHARED_WORKFLOWS_PAGE_SIZE = 100
# Largest page of space IDs shared with a caller.
MAX_SHARED_SPACES_PAGE_SIZE = 100
# Widest grantee ID: the width of users.id and of the grant tables' user_id.
MAX_GRANTEE_ID_CHARS = 128

_Grant = TypeVar("_Grant")


def read_all_grants(
    list_page: Callable[..., tuple[list[_Grant], str | None]], resource_id: str
) -> list[_Grant]:
    """Read every page of a resource's grants, in the list's order.

    :param list_page: A paged grants list, e.g. ``store.list_for_session``.
    :param resource_id: The session or scheduled task to list.
    :returns: Every grant. An error on any page propagates, so no caller acts on a
        partial list.
    """
    grants, cursor = list_page(resource_id, limit=MAX_GRANTS_PAGE_SIZE)
    while cursor is not None:
        page, cursor = list_page(resource_id, limit=MAX_GRANTS_PAGE_SIZE, after_user_id=cursor)
        grants.extend(page)
    return grants


def require_grantee_id_fits(user_id: str) -> None:
    """Raise ``INVALID_INPUT`` for a grantee ID wider than :data:`MAX_GRANTEE_ID_CHARS`."""
    if len(user_id) > MAX_GRANTEE_ID_CHARS:
        raise OmnigentError(
            f"A grantee ID may be at most {MAX_GRANTEE_ID_CHARS} characters.",
            code=ErrorCode.INVALID_INPUT,
        )


def scheduled_task_sharing_unsupported() -> OmnigentError:
    """The error for sharing an automation where the server cannot store its grants."""
    return OmnigentError(
        "Sharing automations is not supported by this server.",
        code=ErrorCode.FORBIDDEN,
    )


def workflow_sharing_unsupported() -> OmnigentError:
    """The error for sharing a workflow where the server cannot store its grants."""
    return OmnigentError(
        "Sharing workflows is not supported by this server.",
        code=ErrorCode.FORBIDDEN,
    )


def space_sharing_unsupported() -> OmnigentError:
    """The error for sharing a space where the server cannot store its grants."""
    return OmnigentError(
        "Sharing spaces is not supported by this server.",
        code=ErrorCode.FORBIDDEN,
    )


class PermissionStore(ABC):
    """Abstract base for session permission persistence.

    Manages grants between users and sessions. All access control
    for sessions routes through this store — there are no ownership
    columns on the conversations table.
    """

    def __init__(self, storage_location: str) -> None:
        """Initialize the permission store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        self.storage_location = storage_location

    @abstractmethod
    def grant(
        self,
        user_id: str,
        conversation_id: str,
        level: int,
        *,
        ensure_minimum: bool = False,
    ) -> SessionPermission:
        """Upsert a permission grant.

        By default, an existing grant's level is overwritten (can
        upgrade or downgrade). The caller is
        responsible for authorization checks (only managers may
        grant).

        :param user_id: The grantee, e.g. ``"alice@example.com"``
            or ``"__public__"`` for public access.
        :param conversation_id: The session to grant access to,
            e.g. ``"conv_abc123"``.
        :param level: Numeric permission level (1=read, 2=edit,
            3=manage).
        :param ensure_minimum: Atomically retain the higher of the existing
            and requested levels instead of replacing the existing level.
        :returns: The resulting :class:`SessionPermission`.
        """
        ...

    def grant_if_absent(self, user_id: str, conversation_id: str, level: int) -> bool:
        """Grant *level* only when *user_id* holds no grant on the session itself.

        Unlike :meth:`grant`, never changes an existing grant, so adding someone can't
        lower access they were given meanwhile. As for :meth:`grant`, the caller
        authorizes the request and calls :meth:`ensure_user` first. This default reads,
        then grants, so a grant committed in between can still be overwritten; stores
        with a conditional write override it so a stored level never changes.

        :param user_id: The grantee, e.g. ``"alice@example.com"``.
        :param conversation_id: The session to grant access to.
        :param level: Numeric permission level for a new grant.
        :returns: ``True`` if a grant was written, ``False`` if one already existed.
        """
        if self.get_direct(user_id, conversation_id) is not None:
            return False
        self.grant(user_id, conversation_id, level)
        return True

    @abstractmethod
    def revoke(self, user_id: str, conversation_id: str) -> bool:
        """Remove a permission grant.

        No-op if the grant does not exist (returns ``False``).

        :param user_id: The grantee to revoke, e.g.
            ``"alice@example.com"``.
        :param conversation_id: The session to revoke access from,
            e.g. ``"conv_abc123"``.
        :returns: ``True`` if a row was deleted, ``False`` if no
            matching grant existed.
        """
        ...

    def revoke_if_level(self, user_id: str, conversation_id: str, level: int) -> bool:
        """Remove a grant only while it is still at exactly *level*.

        Unlike :meth:`revoke`, leaves a grant changed since the caller wrote it, such as
        an upgrade made meanwhile. This default reads, then revokes, so it isn't atomic:
        a change committed in between can still be removed. Stores with a conditional
        delete override it.

        :param user_id: The grantee, e.g. ``"alice@example.com"``.
        :param conversation_id: The session to revoke access from.
        :param level: The level the grant must still hold.
        :returns: ``True`` if a grant was removed, ``False`` if none was at *level*.
        """
        held = self.get_direct(user_id, conversation_id)
        if held is None or held.level != level:
            return False
        return self.revoke(user_id, conversation_id)

    @abstractmethod
    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        """Look up a single permission grant.

        :param user_id: The grantee, e.g. ``"alice@example.com"``.
        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :returns: The :class:`SessionPermission` if found, otherwise
            ``None``.
        """
        ...

    def get_direct(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        """Look up the grant *user_id* holds on the session itself.

        Excludes access through groups, folders or admin rights. The default returns
        :meth:`get`; stores whose :meth:`get` reports effective access override this.

        :param user_id: The grantee, e.g. ``"alice@example.com"``.
        :param conversation_id: The session, e.g. ``"conv_abc123"``.
        :returns: The :class:`SessionPermission` if found, otherwise ``None``.
        """
        return self.get(user_id, conversation_id)

    @abstractmethod
    def reassign_user_grants(self, from_user_id: str, to_user_id: str) -> int:
        """Move one user's grants to another user.

        Existing destination grants win when both users have access to the
        same session, and the duplicate source grant is removed.

        :param from_user_id: Source grantee whose grants move.
        :param to_user_id: Destination grantee that receives them.
        :returns: Number of grants moved to *to_user_id*.
        """
        ...

    @abstractmethod
    def list_for_session(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[SessionPermission], str | None]:
        """Return grants on a session with cursor pagination.

        :param conversation_id: The session to query.
        :param limit: Max grants to return (default 100).
        :param after_user_id: Exclusive cursor — return grants with
            user_id > this value.
        :returns: Tuple of (grants, next_cursor). next_cursor is the
            user_id to pass as after_user_id on the next call, or None
            if no more results.
        """
        ...

    def list_direct_for_session(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[SessionPermission], str | None]:
        """Return the grants set on a session itself, paged as :meth:`list_for_session`.

        Excludes access through groups, folders or admin rights. The default returns
        :meth:`list_for_session`; stores whose list reports effective access override this.

        :param conversation_id: The session to query.
        :param limit: Max grants to return.
        :param after_user_id: Exclusive cursor — return grants with
            user_id > this value.
        :returns: Tuple of (grants, next_cursor), as :meth:`list_for_session` returns.
        """
        return self.list_for_session(conversation_id, limit=limit, after_user_id=after_user_id)

    @abstractmethod
    def list_for_sessions(
        self,
        conversation_ids: list[str],
        *,
        user_id: str | None = None,
        after_user_ids: Mapping[str, str] | None = None,
    ) -> dict[str, list[SessionPermission]]:
        """Return all grants for multiple sessions in one batched query.

        Issues a single ``WHERE conversation_id IN (…)`` query and
        returns all grants unless ``user_id`` restricts it to one caller.
        Without that filter, it includes all users, including
        the ``"__public__"`` sentinel. Callers filter in memory
        for the specific user or owner they care about.

        :param after_user_ids: Per-session exclusive user-id bounds from ordered
            grant prefixes. Other sessions are unrestricted; callers merge
            their prefixes with the returned grants.

        :param conversation_ids: List of conversation IDs to fetch,
            e.g. ``["conv_abc123", "conv_def456"]``.  An empty list
            returns an empty dict without touching the database.
        :returns: A dict mapping each conversation ID from
            *conversation_ids* to its list of :class:`SessionPermission`
            objects.  Conversations with no grants map to an empty list.
        """
        ...

    @abstractmethod
    def list_for_user(self, user_id: str, *, limit: int = 1000) -> list[SessionPermission]:
        """Return all grants for a user.

        :param user_id: The user to query, e.g.
            ``"alice@example.com"``.
        :param limit: Maximum number of grants to return (default 1000).
        :returns: List of :class:`SessionPermission` objects.
        """
        ...

    @abstractmethod
    def ensure_user(self, user_id: str, *, is_admin: bool = False) -> None:
        """Upsert a user row (insert if not exists).

        Called on every authenticated request to ensure the user
        exists before any permission operations reference them.

        :param user_id: The user identifier, e.g.
            ``"alice@example.com"`` or ``"local"``.
        :param is_admin: Set to ``True`` for the ``"local"`` user
            in single-user mode.
        """
        ...

    @abstractmethod
    def get_user(self, user_id: str) -> Account | None:
        """Read the target account and generation before an operation on another user."""
        ...

    def validate_account_authority(self, user_id: str | None) -> None:
        """Reject a revoked captured account before returning a retained operation."""
        raise NotImplementedError("This store cannot validate captured account authority")

    def deleted_accounts(self, user_ids: Sequence[str]) -> set[str]:  # noqa: ARG002
        """Return those of *user_ids* that name a deleted account, read in one batch.

        Callers refuse what a deleted owner shared while the account's cleanup is
        still removing it. An identity with no account row, such as one an SSO proxy
        supplies, is never deleted. The default knows of no deleted accounts.

        :param user_ids: User IDs, e.g. the owners of a page of shared workflows.
        :returns: The deleted ones.
        """
        return set()

    def outlived_accounts(self, user_ids: Sequence[str]) -> set[str]:  # noqa: ARG002
        """Which of *user_ids* this request authenticated as an account that is gone:
        deleted, or replaced by another registration of the name (its account generation
        differs from the one the request captured). An identity with no generation captured
        (an SSO-supplied one) or no account row never outlived it. The default knows of none.

        :returns: The outlived ones.
        """
        return set()

    def account_registrations(self, user_ids: Sequence[str]) -> dict[str, str]:  # noqa: ARG002
        """Name the current registration of each live account among *user_ids*, in one batch.

        A registration (:func:`omnigent.db.account_authority.account_registration`) outlives
        password changes and ends with the account, so a username registered again gets a
        new one. Spaces belong to a registration. IDs with no live account row, or a row
        without a registration (an SSO-supplied identity), are left out. The default knows
        of none, so every owner is the same ``None`` registration.

        :param user_ids: User IDs, e.g. a viewer and the owners of a page of spaces.
        :returns: e.g. ``{"alice": "r1767225600"}``.
        """
        return {}

    def account_registration_state(self, user_id: str) -> tuple[str | None, bool]:
        """One account's registration, and whether the account is gone, from one lookup.

        The registration is what :meth:`account_registrations` names for it. It is gone
        when it has no registration and :meth:`deleted_accounts` or :meth:`outlived_accounts`
        names it. The default composes those three batch reads; a store that can answer
        from one row overrides it.

        :returns: ``(registration, gone)``, e.g. ``("r1767225600", False)``.
        """
        registration = self.account_registrations([user_id]).get(user_id)
        gone = registration is None and (
            user_id in self.outlived_accounts([user_id])
            or user_id in self.deleted_accounts([user_id])
        )
        return registration, gone

    @abstractmethod
    def user_exists(self, user_id: str) -> bool:
        """Check whether a user row exists, without creating it.

        :param user_id: The user identifier, e.g. ``"alice"``.
        :returns: ``True`` if a row exists for the user.
        """
        ...

    @abstractmethod
    def list_users(self, *, limit: int = 1000) -> list[Account]:
        """Return every real user row, for the admin user list.

        Excludes the reserved sentinels (``"__public__"`` and
        ``"local"``) that aren't real actors, mirroring
        :meth:`SqlAlchemyAccountStore.list_users` so the OIDC/header
        admin surface can reuse the accounts-mode ``Account`` shape.
        The ``password_hash`` is never included (see :class:`Account`).

        Result is unordered; callers sort for display.

        :param limit: Maximum number of user rows to return (default 1000).
        :returns: List of :class:`Account` rows.
        """
        ...

    @abstractmethod
    def is_admin(self, user_id: str) -> bool:
        """Check whether a user has the admin flag set.

        :param user_id: The user to check, e.g. ``"local"``.
        :returns: ``True`` if the user exists and ``is_admin``
            is set, ``False`` otherwise.
        """
        ...

    def can_list_default_policies(self, user_id: str | None) -> bool:  # noqa: ARG002 — default allows everyone
        """Whether *user_id* may LIST server-wide default ("global") policies.

        Backs the read-only ``GET /v1/policies`` list route's gate. Defaults to
        allowing everyone — the single-tenant self-hosted assumption that
        listing default policies is unrestricted. Override for multi-tenant
        backends that restrict who may see global policies.

        :param user_id: The authenticated user, or ``None`` if unauthenticated.
        :returns: ``True`` if the user may list default policies.
        """
        return True

    @abstractmethod
    def set_admin(self, user_id: str, is_admin: bool) -> None:
        """Set the admin flag on an existing user row.

        Unlike :meth:`ensure_user` (which inserts-or-does-nothing and
        therefore can't change an existing row's flag), this is the
        explicit promotion/demotion path. Used by the file-backed
        admin-list promotion at login (see
        :mod:`omnigent.server.admin_list`), which only ever passes
        ``True``. No-op if the user row does not exist — callers
        promote only after the login path has ensured the row.

        :param user_id: The user to update, e.g.
            ``"alice@example.com"``.
        :param is_admin: The flag value to set.
        """
        ...

    @abstractmethod
    def check_access(
        self,
        user_id: str | None,
        conversation_id: str,
        required_level: int,
        *,
        project_id: str | None = None,
    ) -> bool:
        """Check whether *user_id* has a grant at *required_level* or above.

        Checks the user's direct grant and the ``__public__`` sentinel
        grant, subject to the live public ceiling. Does NOT handle admin bypass or sub-agent parent
        delegation — callers are responsible for those.

        :param user_id: The authenticated user, or ``None`` if unauthenticated.
        :param conversation_id: The session to check.
        :param required_level: Minimum numeric level needed.
        :param project_id: The loaded root session's project, when checking session access.
            Apply :meth:`filter_session_access` before accepting its stored grants.
        :returns: ``True`` if a sufficient grant exists, ``False`` otherwise.
        """
        ...

    def check_access_with_snapshot(
        self, user_id: str | None, root_id: str, required_level: int, *, project_id: str | None
    ) -> tuple[bool, Callable[[], ResolvedAccess]]:
        """:meth:`check_access` on a root, and a getter of the grants its live project leaves."""
        # Called as stores that predate its keywords take it; the getter reads the grants again.
        options = {"project_id": project_id} if project_id else {}

        def snapshot() -> ResolvedAccess:
            access = self.resolve_access(user_id, root_id)
            return self.filter_session_access(
                user_id, root_id, access, project_id=project_id, factory_project=True
            )

        return self.check_access(user_id, root_id, required_level, **options), snapshot

    def factory_projects(self, project_ids: list[str]) -> dict[str, Project]:
        """The projects among *project_ids* the live Factory policy governs; none read when off."""
        from omnigent.server.session_sharing import factory_projects

        return factory_projects(self.storage_location, project_ids)

    def session_policy_project(self, project_id: str) -> Project | None:
        """The project row this access check already read, whatever its flags; no store read."""
        from omnigent.server.session_sharing import read_session_policy_project

        return read_session_policy_project(self.storage_location, project_id)

    def filter_session_access(
        self,
        user_id: str | None,
        conversation_id: str,
        access: ResolvedAccess,
        *,
        project_id: str | None,
        factory_project: bool | None = None,
    ) -> ResolvedAccess:
        """Keep ownership and inherited access, ignoring session shares in Factory projects.

        The default SQL policy drops non-owner and public session grants. A store
        providing folder inheritance must override this to retain that inherited
        level. No grant rows are deleted. Only a granted non-owner in a project
        incurs one project primary-key read, and none while Factory is off.
        A list page that already decided the project passes *factory_project* and reads nothing.
        """
        del user_id, conversation_id
        from omnigent.server.auth import LEVEL_OWNER
        from omnigent.server.session_sharing import factory_project_ids
        from omnigent.server.sharing_settings import effective_public_level

        if (
            project_id is None
            or access.user_grant_level == LEVEL_OWNER
            or (
                access.user_grant_level is None
                and effective_public_level(access.public_grant_level) is None
            )
        ):
            return access
        if factory_project is None:
            factory_project = project_id in factory_project_ids(
                self.storage_location, [project_id]
            )
        if not factory_project:
            return access
        return ResolvedAccess(access.is_admin, None, None)

    @abstractmethod
    def get_permission_level(
        self,
        user_id: str | None,
        conversation_id: str,
    ) -> int | None:
        """Return the user's effective permission level for UI display.

        Returns ``None`` when the user has no access. Implementations may
        return ``LEVEL_OWNER`` for admin users or the session creator.

        :param user_id: The authenticated user, or ``None``.
        :param conversation_id: The session to check.
        :returns: Numeric level, or ``None``.
        """
        ...

    @abstractmethod
    def resolve_access(
        self,
        user_id: str | None,
        conversation_id: str,
    ) -> ResolvedAccess:
        """Fetch admin flag + the user's and public grants in one round-trip.

        Bundles the three reads that back :meth:`check_access` and
        :meth:`get_permission_level` so a caller needing BOTH the access
        decision and the displayed level pays a single store round-trip
        instead of two. Does NOT apply the admin bypass, public fallback,
        or sub-agent parent delegation — those are resolution policy and
        live in :mod:`omnigent.server.permissions`
        (:func:`resolved_allows` / :func:`resolved_level`). Implementations
        MUST issue the reads on one connection/transaction.

        :param user_id: The authenticated user, e.g.
            ``"alice@example.com"``, or ``None`` if unauthenticated.
        :param conversation_id: The session to resolve, e.g.
            ``"conv_abc123"``.
        :returns: A :class:`ResolvedAccess` snapshot. For ``user_id=None``
            every field is falsy (``is_admin=False``, both levels ``None``).
        """
        ...

    @abstractmethod
    def has_any_grants(self, conversation_id: str) -> bool:
        """Check whether a session has any permission rows at all.

        Used for backwards-compat: pre-migration sessions with no
        grants are treated as open-access during the transition
        period.

        :param conversation_id: The session to check, e.g.
            ``"conv_abc123"``.
        :returns: ``True`` if at least one grant exists.
        """
        ...

    def validate_grants(self, grants: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
        """Check a batch of ``(user_id, level)`` grants before they are saved.

        The default accepts every grant and writes nothing, because :meth:`grant`
        creates users on demand. Stores that resolve principals override this.
        Overrides must follow this contract:

        * Return the grants in input order with each ``user_id`` replaced by the
          store's canonical name. Save the returned list, not the input, so one
          person cannot be stored under two spellings.
        * Raise ``OmnigentError(ErrorCode.INVALID_INPUT)`` that names every unknown
          principal, not just the first.
        * Raise ``OmnigentError(ErrorCode.FORBIDDEN)`` for a grant the store refuses.

        :param grants: The ``(user_id, level)`` pairs to check, e.g.
            ``[("alice@example.com", 1)]``.
        :returns: The grants with canonical user IDs, in input order.
        :raises OmnigentError: ``INVALID_INPUT`` for unknown principals, or
            ``FORBIDDEN`` for a refused grant.
        """
        return list(grants)

    def display_names(self, user_ids: Sequence[str]) -> dict[str, str]:
        """Return a display name for each grantee ID, resolved in one batch.

        The default returns each ID unchanged. Stores whose canonical IDs are not
        readable names (see :meth:`validate_grants`) override this.

        :param user_ids: Grantee IDs as the store returns them, e.g.
            ``["alice@example.com"]``.
        :returns: A name for every ID in *user_ids*.
        """
        return {user_id: user_id for user_id in user_ids}

    def public_grantees(self) -> frozenset[str]:
        """The grantee IDs that stand for public or workspace-wide access to a session.

        A sync to an automation's grantees keeps grants to these. The default is
        ``{"__public__"}``; stores that grant General access to a group override this.
        """
        # Imported here so loading the store ABCs doesn't load the server's auth module.
        from omnigent.server.auth import RESERVED_USER_PUBLIC

        return frozenset({RESERVED_USER_PUBLIC})

    # ── Scheduled task grants ─────────────────────────────────────────────
    # The defaults suit a store that cannot persist these grants: it holds none,
    # refuses new ones and deletes nothing.

    @property
    def supports_scheduled_task_grants(self) -> bool:
        """Whether this store persists scheduled task grants.

        Callers hide automation sharing when this is ``False``, the default.
        """
        return False

    def scheduled_task_shareable(self, scheduled_task_id: str) -> bool:  # noqa: ARG002
        """Whether this automation can be shared, given a server that shares automations.

        A store returns ``False`` for an automation whose grants it cannot keep, such as
        one created before the store supported grants. Automation lists call this once
        per row, so it must be a pure check with no I/O.

        :param scheduled_task_id: The automation.
        :returns: ``True``, the default, unless the store cannot keep its grants.
        """
        return True

    def grant_for_scheduled_task(
        self,
        user_id: str,  # noqa: ARG002
        scheduled_task_id: str,  # noqa: ARG002
        level: int,  # noqa: ARG002
    ) -> ScheduledTaskPermission:
        """Upsert a grant on a scheduled task, as :meth:`grant` does on a session.

        Overwrites the level of an existing grant. As for session grants, the
        caller authorizes the request and calls :meth:`ensure_user` first. The
        task's owner is implicit and holds no grant, and automations are never
        public.

        :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
        :param scheduled_task_id: The task to grant access to.
        :param level: A level in
            :data:`~omnigent.server.session_sharing.SCHEDULED_TASK_GRANT_LEVELS`.
        :returns: The resulting :class:`ScheduledTaskPermission`.
        :raises OmnigentError: ``INVALID_INPUT`` for the owner, a reserved grantee
            or a level outside the allowlist; ``NOT_FOUND`` when the task is missing
            or deleted; ``FORBIDDEN`` when the store does not support these grants.
        """
        raise scheduled_task_sharing_unsupported()

    def revoke_for_scheduled_task(
        self,
        user_id: str,  # noqa: ARG002
        scheduled_task_id: str,  # noqa: ARG002
    ) -> bool:
        """Remove a grant on a scheduled task, as :meth:`revoke` does on a session.

        :param user_id: The grantee to revoke, e.g. ``"alice@example.com"``.
        :param scheduled_task_id: The task to revoke access from.
        :returns: ``True`` if a grant was deleted, ``False`` if none existed.
        """
        return False

    def list_for_scheduled_task(
        self,
        scheduled_task_id: str,  # noqa: ARG002
        *,
        limit: int = 100,  # noqa: ARG002
        after_user_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[ScheduledTaskPermission], str | None]:
        """Return a scheduled task's grants with cursor pagination.

        Pages exactly like :meth:`list_for_session`. Grants can outlive a task whose
        row was purged, so callers check that the task is live before trusting them.

        :param scheduled_task_id: The task to query.
        :param limit: Max grants to return, 1 to :data:`MAX_GRANTS_PAGE_SIZE`
            (default 100).
        :param after_user_id: Exclusive cursor — return grants with
            user_id > this value.
        :returns: Tuple of (grants ordered by user_id, next_cursor). next_cursor
            is the user_id to pass as after_user_id, or None on the last page.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range.
        """
        return [], None

    def scheduled_task_ids_with_grants(
        self, scheduled_task_ids: Collection[str]
    ) -> frozenset[str]:
        """Return the ids among *scheduled_task_ids* that anyone holds a grant on.

        This default reads each task's first grant; stores override it with one query.
        """
        return frozenset(
            task_id
            for task_id in dict.fromkeys(scheduled_task_ids)
            if self.list_for_scheduled_task(task_id, limit=1)[0]
        )

    def resolve_scheduled_task_access(
        self,
        principals: Sequence[str],  # noqa: ARG002
        scheduled_task_id: str,  # noqa: ARG002
    ) -> int | None:
        """Return the highest level any of *principals* holds on a scheduled task.

        Reads grants only: owner and admin rules are the caller's. Grants can outlive
        a task whose row was purged, so callers check that the task is live first.

        :param principals: The caller's user ID and any groups they belong to,
            e.g. ``["alice@example.com"]``.
        :param scheduled_task_id: The task to resolve.
        :returns: The highest granted level, or ``None`` when no principal has a grant.
        """
        return None

    def caller_principals(self, user_id: str) -> list[str]:
        """Return the principals *user_id* acts as for automation and workflow access.

        The default is the user alone. Stores that model group membership override
        this to add the user's groups, so a grant to a group reaches its members.
        Keep the list small: :meth:`list_scheduled_tasks_shared_with` reads one
        window per principal, so a store with many groups must cap what it returns.

        :param user_id: The caller, e.g. ``"alice@example.com"``.
        :returns: The caller's ID followed by any groups they belong to.
        """
        return [user_id]

    def list_scheduled_tasks_shared_with(
        self,
        principals: Sequence[str],  # noqa: ARG002
        *,
        limit: int = 50,  # noqa: ARG002
        after_scheduled_task_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[str], str | None]:
        """Return one page of the live scheduled tasks shared with any of *principals*.

        Ordered by task ID, each task once however many principals hold a grant on it.
        A page can be shorter than *limit*, even empty, while ``next_cursor`` is set:
        grants on deleted tasks are skipped, not replaced. Owner rules are the caller's.
        Work grows with the number of principals, one bounded window each; SQLite also
        refuses a compound select of more than 500 terms, so callers cap *principals*.

        :param principals: The caller's ID and groups, from :meth:`caller_principals`.
        :param limit: Max task IDs to return, 1 to
            :data:`MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE`.
        :param after_scheduled_task_id: Exclusive cursor, a previous page's
            ``next_cursor``.
        :returns: Tuple of (task IDs, next_cursor), next_cursor ``None`` on the last page.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range, from a
            store that keeps these grants.
        """
        return [], None

    def delete_for_scheduled_task(self, scheduled_task_id: str) -> int:  # noqa: ARG002
        """Delete every grant on a scheduled task.

        Call after the task is deleted, so a concurrent grant sees the deletion
        and is refused instead of leaving a grant behind. Implementations may delete
        in batches that each commit, so a failure can leave some grants; they are
        inert on a deleted task, and calling again finishes. ``ScheduledTaskStore.delete``
        can remove the task row in the same call; grants this call misses are then
        orphans that nothing else removes, which is why readers check the task first.

        :param scheduled_task_id: The deleted task.
        :returns: The number of grants deleted.
        """
        return 0

    # ── Workflow grants ───────────────────────────────────────────────────
    # As for scheduled tasks, the defaults suit a store that cannot persist these
    # grants: it holds none, refuses new ones and deletes nothing.

    @property
    def supports_workflow_grants(self) -> bool:
        """Whether this store persists workflow grants.

        Callers hide workflow sharing when this is ``False``, the default.
        """
        return False

    def workflow_shareable(self, workflow_id: str) -> bool:  # noqa: ARG002
        """Whether this workflow can be shared, given a store that keeps workflow grants.

        A store returns ``False`` for a workflow whose grants it cannot keep, such as
        one saved before the store supported grants. Workflow lists call this once per
        row, so it must be a pure check with no I/O.

        :param workflow_id: The workflow.
        :returns: ``True``, the default, unless the store cannot keep its grants.
        """
        return True

    def grant_for_workflow(
        self,
        user_id: str,  # noqa: ARG002
        workflow_id: str,  # noqa: ARG002
        level: int,  # noqa: ARG002
    ) -> WorkflowPermission:
        """Upsert a grant on a saved workflow, as :meth:`grant` does on a session.

        Overwrites the level of an existing grant. As for session grants, the caller
        authorizes the request and calls :meth:`ensure_user` first. The workflow's
        owner is implicit and holds no grant, and workflows are never public.

        :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
        :param workflow_id: The workflow to grant access to.
        :param level: A level in
            :data:`~omnigent.server.session_sharing.WORKFLOW_GRANT_LEVELS`.
        :returns: The resulting :class:`WorkflowPermission`.
        :raises OmnigentError: ``INVALID_INPUT`` for the owner, a reserved grantee
            or a level outside the allowlist; ``NOT_FOUND`` when the workflow is
            missing; ``FORBIDDEN`` when the store does not support these grants.
        """
        raise workflow_sharing_unsupported()

    def revoke_for_workflow(
        self,
        user_id: str,  # noqa: ARG002
        workflow_id: str,  # noqa: ARG002
    ) -> bool:
        """Remove a grant on a saved workflow, as :meth:`revoke` does on a session.

        :param user_id: The grantee to revoke, e.g. ``"alice@example.com"``.
        :param workflow_id: The workflow to revoke access from.
        :returns: ``True`` if a grant was deleted, ``False`` if none existed.
        """
        return False

    def list_for_workflow(
        self,
        workflow_id: str,  # noqa: ARG002
        *,
        limit: int = 100,  # noqa: ARG002
        after_user_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[WorkflowPermission], str | None]:
        """Return a saved workflow's grants with cursor pagination.

        Pages exactly like :meth:`list_for_session`. Grants can outlive a deleted
        workflow, so callers check that the workflow exists before trusting them.

        :param workflow_id: The workflow to query.
        :param limit: Max grants to return, 1 to :data:`MAX_GRANTS_PAGE_SIZE`
            (default 100).
        :param after_user_id: Exclusive cursor — return grants with
            user_id > this value.
        :returns: Tuple of (grants ordered by user_id, next_cursor). next_cursor
            is the user_id to pass as after_user_id, or None on the last page.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range.
        """
        return [], None

    def resolve_workflow_access(
        self,
        principals: Sequence[str],  # noqa: ARG002
        workflow_id: str,  # noqa: ARG002
    ) -> int | None:
        """Return the highest level any of *principals* holds on a saved workflow.

        Reads grants only: owner and admin rules are the caller's. Grants can outlive
        a deleted workflow, so callers check that the workflow exists first.

        :param principals: The caller's user ID and any groups they belong to, from
            :meth:`caller_principals`, e.g. ``["alice@example.com"]``.
        :param workflow_id: The workflow to resolve.
        :returns: The highest granted level, or ``None`` when no principal has a grant.
        """
        return None

    def list_workflows_shared_with(
        self,
        principals: Sequence[str],  # noqa: ARG002
        *,
        limit: int = 50,  # noqa: ARG002
        after_workflow_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[str], str | None]:
        """Return one page of the saved workflows shared with any of *principals*.

        Ordered by workflow ID, each workflow once however many principals hold a
        grant on it. A page can be shorter than *limit*, even empty, while
        ``next_cursor`` is set: grants on deleted workflows are skipped, not replaced.
        Owner rules are the caller's, and work grows with the number of principals,
        as for :meth:`list_scheduled_tasks_shared_with`.

        :param principals: The caller's ID and groups, from :meth:`caller_principals`.
        :param limit: Max workflow IDs to return, 1 to
            :data:`MAX_SHARED_WORKFLOWS_PAGE_SIZE`.
        :param after_workflow_id: Exclusive cursor, a previous page's ``next_cursor``.
        :returns: Tuple of (workflow IDs, next_cursor), next_cursor ``None`` on the
            last page.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range, from a
            store that keeps these grants.
        """
        return [], None

    def delete_for_workflow(self, workflow_id: str) -> int:  # noqa: ARG002
        """Delete every grant on a saved workflow.

        Call after the workflow is deleted, so a concurrent grant sees the deletion and
        is refused instead of leaving a grant behind. Implementations may delete in
        batches that each commit, so a failure can leave some grants; they are inert on
        a deleted workflow, and calling again finishes.

        :param workflow_id: The deleted workflow.
        :returns: The number of grants deleted.
        """
        return 0

    # ── Space grants ─────────────────────────────────────────────────────
    # Spaces live in a SpaceStore, not in this database, so these grants name a
    # space ID the store cannot check: callers authorize against the space first,
    # and grants left on a deleted space are inert because IDs are never reused.
    # A grant names a username, not one registration of it: a store that keeps grants
    # must make sure a username registered again after its account was deleted does
    # not inherit them, for example by removing them with the account and refusing the
    # new registration while any remain.

    @property
    def supports_space_grants(self) -> bool:
        """Whether this store persists space grants.

        Callers keep spaces private to their owners when this is ``False``, the
        default.
        """
        return False

    def grant_for_space(
        self,
        user_id: str,  # noqa: ARG002
        space_id: str,  # noqa: ARG002
        level: int,  # noqa: ARG002
        *,
        ensure_minimum: bool = False,  # noqa: ARG002
    ) -> SpacePermission:
        """Upsert a grant on a space, as :meth:`grant` does on a session.

        The caller authorizes the request, refuses the space's owner and calls
        :meth:`ensure_user` first. Spaces are never public.

        :param user_id: The grantee, a user or group, e.g. ``"alice@example.com"``.
        :param space_id: The space, 32 lowercase hex characters.
        :param level: A level in
            :data:`~omnigent.server.session_sharing.SPACE_GRANT_LEVELS`.
        :param ensure_minimum: Keep a higher existing level instead of replacing it.
        :returns: The resulting :class:`SpacePermission`.
        :raises OmnigentError: ``INVALID_INPUT`` for a reserved grantee or a level
            outside the allowlist; ``FORBIDDEN`` when the store does not support
            these grants.
        """
        raise space_sharing_unsupported()

    def revoke_for_space(
        self,
        user_id: str,  # noqa: ARG002
        space_id: str,  # noqa: ARG002
    ) -> bool:
        """Remove a grant on a space.

        :returns: ``True`` if a grant was deleted, ``False`` if none existed.
        """
        return False

    def list_for_space(
        self,
        space_id: str,  # noqa: ARG002
        *,
        limit: int = 100,  # noqa: ARG002
        after_user_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[SpacePermission], str | None]:
        """Return a space's grants with cursor pagination, like :meth:`list_for_session`.

        :param limit: Max grants to return, 1 to :data:`MAX_GRANTS_PAGE_SIZE`.
        :param after_user_id: Exclusive cursor, a previous page's ``next_cursor``.
        :returns: ``(grants ordered by user_id, next_cursor)``.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range.
        """
        return [], None

    def resolve_space_access(
        self,
        principals: Sequence[str],  # noqa: ARG002
        space_id: str,  # noqa: ARG002
    ) -> int | None:
        """Return the highest level any of *principals* holds on a space.

        Reads grants only: owner rules are the caller's.

        :param principals: The caller's ID and groups, from :meth:`caller_principals`.
        :returns: The highest granted level, or ``None`` when no principal has a grant.
        """
        return None

    def list_spaces_shared_with(
        self,
        principals: Sequence[str],  # noqa: ARG002
        *,
        limit: int = 50,  # noqa: ARG002
        after_space_id: str | None = None,  # noqa: ARG002
    ) -> tuple[list[str], str | None]:
        """Return one page of the space IDs shared with any of *principals*.

        Ordered by ID, each space once however many principals hold a grant on it.
        The IDs may name deleted spaces; callers resolve them in the space store.

        :param principals: The caller's ID and groups, from :meth:`caller_principals`.
        :param limit: Max IDs to return, 1 to :data:`MAX_SHARED_SPACES_PAGE_SIZE`.
        :param after_space_id: Exclusive cursor, a previous page's ``next_cursor``.
        :returns: ``(space IDs, next_cursor)``, next_cursor ``None`` on the last page.
        :raises OmnigentError: ``INVALID_INPUT`` when *limit* is out of range, from a
            store that keeps these grants.
        """
        return [], None

    def delete_for_space(self, space_id: str) -> int:  # noqa: ARG002
        """Delete every grant on a space, after the space is deleted.

        :returns: The number of grants deleted.
        """
        return 0
