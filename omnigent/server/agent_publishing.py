"""
Publishing an agent to every user of a server (``POST /v1/agents?publish=true``).

:data:`AGENT_PUBLISHERS_ENV` names who may publish, comma-separated:

- a user id, e.g. ``alice@example.com`` or the machine client's
  ``OMNIGENT_MACHINE_SUB``;
- :data:`ADMIN_ROLE_ENTRY` (``role:admin``): every account with the admin role.

Unset or empty means nobody may publish (the default). The list is read on
every request, so an edit applies without a restart.

A published agent is a server agent: every user lists and binds it, and
publishing the same name again updates it in place. Its id is derived from its
name (:func:`omnigent.db.utils.published_agent_id`), so only rows published
this way can be republished or unpublished; an agent the operator registered
never can.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import published_agent_id
from omnigent.entities import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import effective_admin
from omnigent.server.bundles import content_bundle_location
from omnigent.spec import load
from omnigent.spec.tar_utils import extract_safe
from omnigent.stores import AgentStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

#: Comma-separated principals that may publish agents to every user.
AGENT_PUBLISHERS_ENV = "OMNIGENT_AGENT_PUBLISHERS"
#: The entry that makes every admin a publisher.
ADMIN_ROLE_ENTRY = "role:admin"

_NOT_A_PUBLISHER = (
    f"Publishing an agent to every user is limited to the principals {AGENT_PUBLISHERS_ENV} "
    "lists; install it without publish=true to keep it personal."
)
_ENV_REFERENCE = (
    "A published agent may not reference the server environment ($VAR or ${VAR}); "
    "resolve the values before publishing."
)


def may_publish(user_id: str | None, permission_store: PermissionStore | None) -> bool:
    """
    Whether *user_id* is listed in :data:`AGENT_PUBLISHERS_ENV`, directly or as an admin.

    :param user_id: Authenticated caller, or ``None``.
    :param permission_store: Where the admin role lives; ``None`` means no admins.
    :returns: ``True`` when the caller may publish.
    """
    raw = os.environ.get(AGENT_PUBLISHERS_ENV, "")
    publishers = {entry.strip() for entry in raw.split(",") if entry.strip()}
    if user_id is None or not publishers:
        return False
    if user_id in publishers:
        return True
    return (
        ADMIN_ROLE_ENTRY in publishers
        and permission_store is not None
        and effective_admin(permission_store.is_admin(user_id))
    )


def require_publisher(user_id: str | None, permission_store: PermissionStore | None) -> None:
    """
    Refuse a caller :func:`may_publish` does not allow.

    :raises OmnigentError: ``FORBIDDEN`` for anyone not listed.
    """
    if not may_publish(user_id, permission_store):
        raise OmnigentError(_NOT_A_PUBLISHER, code=ErrorCode.FORBIDDEN)


def is_published(agent: Agent) -> bool:
    """Whether *agent* is a server agent :func:`publish_agent` created."""
    return agent.operator_authored and agent.id == published_agent_id(agent.name)


def publish_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: AgentCache,
    *,
    publisher: str | None,
    name: str,
    bundle_bytes: bytes,
) -> Agent:
    """
    Create or update the published agent *name* from a validated bundle.

    :param publisher: The caller, recorded in the log (a server agent has no owner).
    :param name: Agent name from the bundle's spec, e.g. ``"orion"``.
    :param bundle_bytes: Gzipped tarball already checked by
        :func:`omnigent.server.bundles.validate_agent_bundle`.
    :returns: The created or updated server agent.
    :raises OmnigentError: ``INVALID_INPUT`` when the bundle references the
        server environment; ``CONFLICT`` when the operator registered *name*.
    """
    _refuse_env_references(bundle_bytes)
    agent_id = published_agent_id(name)
    existing = agent_store.get_by_name(name)
    if existing is None:
        location = content_bundle_location(agent_id, bundle_bytes)
        artifact_store.put(location, bundle_bytes)
        try:
            agent = agent_store.create(agent_id, name, location)
        except IntegrityError:
            # A concurrent publish of this name won; update its row instead.
            existing = agent_store.get(agent_id)
            if existing is None:
                raise
        else:
            agent_cache.evict(agent_id)
            _logger.info("%s published agent %s as %s", publisher, name, agent_id)
            return agent
    if not is_published(existing):
        raise OmnigentError(
            f"{name!r} is a server agent the operator registered; rename yours to publish it.",
            code=ErrorCode.CONFLICT,
        )
    location = content_bundle_location(existing.id, bundle_bytes)
    if existing.bundle_location == location:
        return existing
    artifact_store.put(location, bundle_bytes)
    updated = agent_store.update(existing.id, location)
    if updated is None:  # removed concurrently
        raise OmnigentError(f"Agent not found: {existing.id!r}", code=ErrorCode.NOT_FOUND)
    # Server agents expand ${VAR}; the refusal above keeps that a no-op here.
    agent_cache.replace(existing.id, location, bundle_bytes, expand_env=True)
    _logger.info("%s republished agent %s (%s)", publisher, name, existing.id)
    return updated


def _refuse_env_references(bundle_bytes: bytes) -> None:
    """
    Refuse a bundle whose spec changes when ``${VAR}`` expands.

    Server agents expand against the server environment, so a published
    bundle must not reference it. The spec parser decides which fields
    expand, so no field list is kept here. The error is fixed text: the
    expanding parse may hold server values, so none of it is returned.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir) / "agent"
        extract_safe(bundle_bytes, root)
        plain = load(root, expand_env=False)
        try:
            expanded = load(root, expand_env=True)
        except OmnigentError:  # an unset variable: the plain parse passed
            raise OmnigentError(_ENV_REFERENCE, code=ErrorCode.INVALID_INPUT) from None
    if expanded != plain:
        raise OmnigentError(_ENV_REFERENCE, code=ErrorCode.INVALID_INPUT)
