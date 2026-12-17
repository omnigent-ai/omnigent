"""Creation-time proof for source-owner attribution, without changing turn authority."""

from __future__ import annotations

import tarfile
import zlib
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING

import yaml
from sqlalchemy.orm import Session

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.envelope import EnvelopeDecodeError
from omnigent.db.utils import now_epoch
from omnigent.entities import Agent, Conversation, MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.ticket_store import (
    NOTIFICATION_QUEUED,
    Ticket,
    notification_batch,
    notification_singleton_input_id,
    notification_singleton_recipient,
)
from omnigent.harness_aliases import canonicalize_harness, session_harness
from omnigent.spec.tar_utils import ExtractionError
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

if TYPE_CHECKING:
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.runtime import FactoryRuntime

# Background digests can wait ten minutes before delivery.
EVENT_MAX_AGE_SECONDS = 15 * 60
INPUT_MAX_AGE_SECONDS = 5 * 60
RECENT_INPUT_ITEMS = 32
INPUT_EVIDENCE_MAX_BYTES = 64 * 1024


@dataclass(frozen=True)
class InputSource:
    """A resolved launch binding, rechecked before using its delivery evidence."""

    conversation: Conversation
    agent: Agent


def _optional_spec_failure(error: Exception) -> bool:
    """Availability and malformed bundles can omit optional attribution evidence."""
    if isinstance(error, OmnigentError):
        return error.code not in (
            ErrorCode.UNAUTHORIZED,
            ErrorCode.FORBIDDEN,
            ErrorCode.UPSTREAM_PERMISSION_DENIED,
        )
    # Backends are optional dependencies; their auth/configuration errors still propagate.
    for name in ("botocore.exceptions", "databricks.sdk.errors"):
        try:
            errors = import_module(name)
        except ImportError:
            continue
        if name == "botocore.exceptions":
            if isinstance(error, errors.ClientError):
                status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status in (401, 403):
                    return False
                return (
                    isinstance(status, int) and (status >= 500 or status in (408, 429))
                ) or error.response.get("Error", {}).get("Code") in (
                    "RequestTimeout",
                    "SlowDown",
                    "Throttling",
                    "InternalError",
                    "ServiceUnavailable",
                )
            if isinstance(
                error,
                (
                    errors.HTTPClientError,
                    errors.EndpointConnectionError,
                    errors.ConnectTimeoutError,
                    errors.IncompleteReadError,
                ),
            ):
                return True
        elif isinstance(error, errors.DatabricksError):
            return isinstance(
                error,
                (
                    errors.InternalError,
                    errors.TemporarilyUnavailable,
                    errors.DeadlineExceeded,
                    errors.TooManyRequests,
                ),
            )
    if isinstance(error, PermissionError):
        return False
    status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(error, OSError) and isinstance(status, int):
        return status >= 500 or status in (408, 429)
    # Generic ValueError can mean invalid artifact/cache configuration, not bundle content.
    return isinstance(
        error,
        (
            ExtractionError,
            tarfile.TarError,
            zlib.error,
            EOFError,
            yaml.YAMLError,
            KeyError,
            ImportError,
            OSError,
        ),
    )


def prepare_input_source(factory: FactoryRuntime, caller: FactoryCaller) -> InputSource | None:
    """Only the known persisted-before-execution input path can supply proof."""
    if caller.source_session_id is None or factory.conversation_store is None:
        return None
    source = caller.source_conversation or factory.conversation_store.get_conversation(
        caller.source_session_id
    )
    if (
        source is None
        or source.agent_id is None
        or source.labels.get(WRAPPER_LABEL_KEY)
        or factory.agent_store is None
    ):
        return None
    agent = factory.agent_store.get(source.agent_id)
    if agent is None:
        return None
    spec = None
    if source.harness_override is None or source.sub_agent_name:
        if factory.agent_cache is None:
            return None
        from omnigent.runtime.workflow import _find_spec_by_name

        try:
            spec = factory.agent_cache.load_spec(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            )
        except Exception as error:
            if _optional_spec_failure(error):
                return None
            raise
        if source.sub_agent_name:
            spec = _find_spec_by_name(spec, source.sub_agent_name)
            if spec is None:
                return None
    harness = canonicalize_harness(session_harness(source, spec))
    return InputSource(source, agent) if harness == "openai-agents" else None


def _same_input_source(
    factory: FactoryRuntime, caller: FactoryCaller, prepared: InputSource
) -> bool:
    source = caller.source_conversation
    previous = prepared.conversation
    if (
        source is None
        or source.id != previous.id
        or source.agent_id != previous.agent_id
        or source.harness_override != previous.harness_override
        or source.sub_agent_name != previous.sub_agent_name
        or source.labels.get(WRAPPER_LABEL_KEY)
        or factory.agent_store is None
    ):
        return False
    agent = factory.agent_store.get(prepared.agent.id)
    return agent is not None and (
        agent.version,
        agent.bundle_location,
        agent.operator_authored,
    ) == (prepared.agent.version, prepared.agent.bundle_location, prepared.agent.operator_authored)


def verified_source_event(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    source: Ticket,
    event_id: str,
    session: Session,
    prepared: InputSource,
) -> bool:
    """Require a settled digest with no subsequent user input in a bounded history."""
    recipient = caller.source_session_id
    conversations = factory.conversation_store
    if (
        recipient is None
        or conversations is None
        or not _same_input_source(factory, caller, prepared)
    ):
        return False
    try:
        event = factory.tickets.get_event(source.project_id, source.id, event_id, session=session)
        now = now_epoch()
        if (
            event is None
            or event.notification_state != NOTIFICATION_QUEUED
            or not 0 <= now - event.created_at <= EVENT_MAX_AGE_SECONDS
            or event.actor.user_id != caller.user_id
            or not (
                event.actor.session_id is not None
                or event.actor.agent_id == SYSTEM_ACTOR
                or event.actor.user_id == source.owner_id
            )
        ):
            return False
        try:
            batch = notification_batch(event)
        except EnvelopeDecodeError:
            if notification_singleton_recipient(event) != recipient:
                return False
            input_id = notification_singleton_input_id(event)
        else:
            if batch.session_id != recipient:
                return False
            input_id = batch.input_id
        item = conversations.get_uninterrupted_input(
            recipient, input_id, limit=RECENT_INPUT_ITEMS, max_bytes=INPUT_EVIDENCE_MAX_BYTES
        )
        return (
            item is not None
            and isinstance(item.data, MessageData)
            and item.data.role == "user"
            and item.data.ticket_delivery == recipient
            and item.response_id != PENDING_INPUT_RESPONSE_ID
            and item.created_by == event.actor.user_id
            and 0 <= now - item.created_at <= INPUT_MAX_AGE_SECONDS
        )
    except (EnvelopeDecodeError, ValueError):
        return False
