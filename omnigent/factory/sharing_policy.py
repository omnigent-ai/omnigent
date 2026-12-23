"""The deployment's sharing mode, applied to whichever project access provider is registered.

:class:`SharingPolicyProvider` caps the registered provider's answers by the live
:class:`~omnigent.server.auth.SharingMode`, read on every call, and a mode that
can't be read counts as ``off``. Stored grants are kept, so relaxing the mode
restores them, and listing and revoking work in every mode.

Read-only modes cap project levels too, unless a deployment setting lifts that
cap. With that cap lifted, role sessions retain project-derived access; ordinary
sessions still obey the session sharing restrictions.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import collect_lead_session_bindings
from omnigent.server import session_sharing
from omnigent.server.auth import LEVEL_READ, SharingMode, workspace_sharing_blocked
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY, ConversationStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    Grant,
    Page,
    ProjectAccessProvider,
)

_logger = logging.getLogger(__name__)

_READ_ONLY_MODES = frozenset({SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY})


def factory_sharing_mode(state: Any) -> SharingMode:
    """The mode Factory applies: ``state.factory_sharing_mode`` when set, else
    ``state.sharing_mode``. A reader that raises or returns an unknown value is ``OFF``."""
    try:
        reader = getattr(state, "factory_sharing_mode", None) or state.sharing_mode
        mode = reader()
        return mode if isinstance(mode, SharingMode) else SharingMode(mode)
    except Exception:
        _logger.warning("Couldn't read the sharing mode; project sharing is off", exc_info=True)
        return SharingMode.OFF


def require_factory_sharing_allowed(
    state: Any, owner_id: str | None, *, actor: str | None = None
) -> None:
    """Gate Editor/Manager grants and new Slack links on the owner's pilot, not Viewer grants.
    With no hook set, everyone is allowed; a hook that raises or doesn't return
    ``True`` refuses. The message speaks to *actor* as "you" when they are the owner.

    :raises OmnigentError: ``FORBIDDEN`` when the owner is not allowed.
    """
    hook = getattr(state, "factory_sharing_allowed", None)
    if hook is None:
        return
    try:
        allowed = hook(owner_id) is True
    except Exception:
        _logger.warning(
            "Couldn't read the Factory sharing pilot; sharing is refused", exc_info=True
        )
        allowed = False
    if not allowed:
        message = (
            "Sharing isn't available for your projects yet. You aren't in the sharing pilot."
            if actor is not None and actor == owner_id
            else (
                "Sharing isn't available for this project yet. "
                "Its owner isn't in the sharing pilot."
            )
        )
        raise OmnigentError(message, code=ErrorCode.FORBIDDEN)


def _capped(level: int, allowed: Iterable[int]) -> int | None:
    """The highest level in *allowed* at or below *level*, if any."""
    return max((candidate for candidate in allowed if candidate <= level), default=None)


class SharingPolicyProvider:
    """A :class:`ProjectAccessProvider` that caps *inner* by the sharing mode.

    :param inner: The registered provider.
    :param state: ``app.state``, which carries the mode readers.
    :param conversations: Reads the working directories ``restricted_read_only`` checks.
    :param cap_project_levels: Whether read-only modes cap project levels and project
        grants, asked on each call. Only ``False`` lifts the cap; anything else, or a
        reader that raises, keeps it. ``None`` always caps. With the cap lifted,
        role sessions retain their project-derived levels.
    :param role_session_ids: Verifies loaded candidates against authoritative identity
        bindings. Called only with caps lifted; no verifier means no role exemption.
    """

    def __init__(
        self,
        inner: ProjectAccessProvider,
        *,
        state: Any,
        conversations: ConversationStore | None,
        cap_project_levels: Callable[[], bool] | None = None,
        role_session_ids: Callable[[Sequence[Conversation]], set[str]] | None = None,
    ) -> None:
        self.inner = inner
        self._state = state
        self._conversations = conversations
        self._cap_project_levels = cap_project_levels or (lambda: True)
        self._role_session_ids = role_session_ids

    def _caps_project_levels(self) -> bool:
        """Whether read-only modes cap project levels right now; ``True`` unless the
        setting reads ``False``."""
        try:
            return self._cap_project_levels() is not False
        except Exception:
            _logger.warning(
                "Couldn't read the project-level cap; project levels stay capped", exc_info=True
            )
            return True

    def role_labels_needed(self) -> bool:
        """Whether initial labels must include the marker to reuse the row for policy."""
        mode = factory_sharing_mode(self._state)
        return mode == SharingMode.RESTRICTED_READ_ONLY or (
            mode == SharingMode.READ_ONLY and not self._caps_project_levels()
        )

    def _project_level(self, level: int | None, mode: SharingMode) -> int | None:
        # Levels compare as ints, so one that isn't READ, EDIT or MANAGE gives nothing.
        if mode == SharingMode.OFF or level not in GRANTABLE_LEVELS:
            return None
        if mode in _READ_ONLY_MODES and self._caps_project_levels():
            return _capped(level, session_sharing.READ_ONLY_MODE_LEVELS)
        return level

    def _apply_level_policy(
        self, project: Project, user_id: str | None, level: int | None
    ) -> int | None:
        if project.user_id == user_id:
            # The owner is never capped on their own project.
            return level
        return self._project_level(level, factory_sharing_mode(self._state))

    def level(self, project: Project, user_id: str | None) -> int | None:
        return self._apply_level_policy(project, user_id, self.inner.level(project, user_id))

    def level_for_active_project(self, project: Project, user_id: str | None) -> int | None:
        """Keep the live sharing policy when the caller already checked activity."""
        reader = getattr(self.inner, "level_for_active_project", self.inner.level)
        return self._apply_level_policy(project, user_id, reader(project, user_id))

    def cleanup_level(self, project: Project, user_id: str | None) -> int | None:
        """Keep administrative sharing caps when cleanup ignores feature rollout flags."""
        reader = getattr(self.inner, "cleanup_level", self.inner.level)
        return self._apply_level_policy(project, user_id, reader(project, user_id))

    def level_in_transaction(
        self, project: Project, user_id: str | None, *, session: Session
    ) -> int | None:
        """Retain the live sharing policy when a provider reuses a write transaction."""
        reader = getattr(self.inner, "level_in_transaction", None)
        level = (
            reader(project, user_id, session=session)
            if reader is not None
            else self.inner.level(project, user_id)
        )
        return self._apply_level_policy(project, user_id, level)

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        mode = factory_sharing_mode(self._state)
        if mode == SharingMode.OFF:
            return {}
        return {
            project_id: capped
            for project_id, level in self.inner.levels(project_ids, user_id).items()
            if (capped := self._project_level(level, mode)) is not None
        }

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        if factory_sharing_mode(self._state) == SharingMode.OFF:
            return Page(items=[])
        return self.inner.shared_with_me(user_id, after=after, limit=limit)

    def grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        return self.inner.grants(project, after=after, limit=limit)

    def _require_grant_allowed(self, project: Project, level: int, *, actor: str | None) -> None:
        if level != LEVEL_READ:
            require_factory_sharing_allowed(self._state, project.user_id, actor=actor)
        mode = factory_sharing_mode(self._state)
        if mode == SharingMode.OFF or self._caps_project_levels():
            # A project has no working directory; the directory rule applies to sessions.
            session_sharing.require_sharing_mode_allows_grant(
                SimpleNamespace(sharing_mode=lambda: mode),
                level=level,
                load_workspace=lambda: None,
            )

    def grantable_levels(self, project: Project, *, actor: str | None) -> tuple[int, ...]:
        """Levels the live deployment policy permits, lowest first, without writing."""
        allowed = []
        for level in GRANTABLE_LEVELS:
            try:
                self._require_grant_allowed(project, level, actor=actor)
            except OmnigentError as exc:
                if exc.code != ErrorCode.FORBIDDEN:
                    raise
            else:
                allowed.append(level)
        return tuple(allowed)

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        self._require_grant_allowed(project, level, actor=actor)
        self.inner.grant(project, user_id, level, actor=actor)

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        self.inner.revoke(project, user_id, actor=actor)

    def session_levels(
        self,
        user_id: str,
        session_ids: Sequence[str],
        *,
        loaded_role_sessions: Mapping[str, Conversation] | None = None,
    ) -> dict[str, int]:
        """Cap ordinary sessions; verify uncapped role input against the live binding.

        ``loaded_role_sessions`` contains request-local rows whose identity label was
        loaded (including a known absence). Omit rows with unloaded identity labels.
        Grants are always checked live by the inner provider.
        """
        mode = factory_sharing_mode(self._state)
        if mode == SharingMode.OFF:
            return {}
        role_access = mode in _READ_ONLY_MODES and not self._caps_project_levels()
        with collect_lead_session_bindings(role_access):
            return self._session_levels(
                user_id, session_ids, mode, role_access, loaded_role_sessions
            )

    def _session_levels(
        self,
        user_id: str,
        session_ids: Sequence[str],
        mode: SharingMode,
        role_access: bool,
        loaded_role_sessions: Mapping[str, Conversation] | None,
    ) -> dict[str, int]:
        levels = self.inner.session_levels(user_id, session_ids)
        if mode not in _READ_ONLY_MODES:
            return levels
        levels = {
            session_id: level for session_id, level in levels.items() if level in GRANTABLE_LEVELS
        }
        loaded = loaded_role_sessions or {}
        found = {
            session_id: session
            for session_id in levels
            if (session := loaded.get(session_id)) is not None and session.id == session_id
        }
        missing = [session_id for session_id in levels if session_id not in found]
        if (
            missing
            and self._conversations is not None
            and (role_access or mode == SharingMode.RESTRICTED_READ_ONLY)
        ):
            found.update(
                self._conversations.get_conversations(
                    missing, label_keys=(PROJECT_IDENTITY_LABEL_KEY,) if role_access else ()
                )
            )
        candidates = (
            [
                session
                for session in found.values()
                if session.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            ]
            if role_access
            else []
        )
        verified = (
            self._role_session_ids(candidates)
            if role_access and candidates and self._role_session_ids is not None
            else set()
        )
        allowed = {}
        for session_id, level in levels.items():
            session = found.get(session_id)
            if session_id in verified:
                allowed[session_id] = level
            elif mode != SharingMode.RESTRICTED_READ_ONLY or (
                session is not None
                and session.workspace
                and not workspace_sharing_blocked(session.workspace)
            ):
                allowed[session_id] = LEVEL_READ
        return allowed

    def on_project_created(self, project: Project) -> None:
        self.inner.on_project_created(project)

    def on_project_deleted(self, project: Project) -> None:
        self.inner.on_project_deleted(project)

    def cleanup_project_grants(self, project: Project, *, session: Session) -> bool:
        """Forward cleanup without consulting access levels or rollout flags."""
        cleanup = getattr(self.inner, "cleanup_project_grants", None)
        return True if cleanup is None else cleanup(project, session=session)
