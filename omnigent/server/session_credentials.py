"""Per-session runner credentials: proof that a request comes from the runner hosting a session.

A runner token speaks for every session bound to that runner, so one session's agent could
otherwise claim to be another session on the same runner. Each session's credential is an
HMAC of the session, the runner it is bound to and the binding's epoch, keyed by a server
secret that outlives a restart (see :func:`session_credential_secret`). So:

- every replica with the same secret derives the same value, and re-sending session-init
  re-delivers it unchanged;
- binding the session to another runner, or binding it again, changes it;
- nothing without the server secret can make one.

The server delivers a session's credential in session-init, only to a runner whose tunnel
advertises :data:`SESSION_CREDENTIALS_CAPABILITY` (or an embedded runner, which is this
build). The runner sends it with each request it makes while doing that session's work
(:data:`SESSION_CREDENTIAL_HEADER`).

Once a session is bound to such a runner it is marked, and the mark is never cleared: from
then on a claim to be the session needs its credential, and a runner that can't present one
can't host it. Otto, Leads and role sessions always need it, because their identity grants
more than their person's own access. Other sessions on runners that predate credentials keep
working as before until those runners update.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from enum import Enum
from typing import TYPE_CHECKING, Any

from starlette.requests import HTTPConnection

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.runner.transports.ws_tunnel.frames import SESSION_CREDENTIALS_CAPABILITY
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY
from omnigent.util.secret_file import load_or_create_secret
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore, SessionCredentialState

SESSION_CREDENTIAL_SECRET_ENV_VAR = "OMNIGENT_SESSION_CREDENTIAL_SECRET"
# The data directory's key file when the variable above isn't set.
SESSION_CREDENTIAL_KEY_FILE = "session-credential.key"
_SECRET_MIN_BYTES = 32
_DERIVATION_LABEL = "omnigent-session-credential/v1"
# Labels read to decide whether a session's identity needs a credential.
SESSION_CREDENTIAL_LABEL_KEYS: tuple[str, ...] = (ASSISTANT_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY)
# Headers a runner adds to an agent's requests; a request with none is the person's.
_AGENT_MARKER_HEADERS = (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
# The envelope field session-init carries the credential in.
SESSION_CREDENTIAL_ENVELOPE_FIELD = "session_credential"

_logger = logging.getLogger(__name__)
_secret_lock = threading.Lock()
_process_secret: bytes | None = None


def session_credential_secret() -> bytes:
    """Return the key every credential is derived from.

    ``OMNIGENT_SESSION_CREDENTIAL_SECRET`` (hex) wins, and every replica of a deployment
    must set the same value. Otherwise the key is kept in the data directory
    (:data:`SESSION_CREDENTIAL_KEY_FILE`, readable only by the server's user), so a runner
    that outlives a server restart keeps proving its sessions. An idle session is only
    initialized again on its next use, so a new key would leave its runner refused until
    then. Only when the data directory can't be written is the key made in memory.

    :raises ValueError: The configured secret isn't hex or is shorter than 32 bytes.
    """
    configured = os.environ.get(SESSION_CREDENTIAL_SECRET_ENV_VAR, "").strip()
    if configured:
        secret = bytes.fromhex(configured)
        if len(secret) < _SECRET_MIN_BYTES:
            raise ValueError(f"{SESSION_CREDENTIAL_SECRET_ENV_VAR} must be at least 32 bytes")
        return secret
    global _process_secret
    with _secret_lock:
        if _process_secret is None:
            _process_secret = _stored_secret()
        return _process_secret


def _stored_secret() -> bytes:
    """The data directory's credential key, or a fresh in-memory one if it can't be kept."""
    from omnigent.process_logging import data_dir

    path = data_dir() / SESSION_CREDENTIAL_KEY_FILE
    try:
        secret = load_or_create_secret(path, size=_SECRET_MIN_BYTES)
    except OSError:
        _logger.warning(
            "Can't keep the session credential key in %s; a restart will change every "
            "session's credential",
            path,
            exc_info=True,
        )
        return secrets.token_bytes(_SECRET_MIN_BYTES)
    if len(secret) < _SECRET_MIN_BYTES:
        raise ValueError(f"{path} must hold at least 32 bytes")
    return secret


def derive_session_credential(
    secret: bytes, *, workspace_id: int, session_id: str, runner_id: str, epoch: int
) -> str:
    """The credential for *session_id* while it is bound to *runner_id* in *epoch*."""
    message = json.dumps(
        [_DERIVATION_LABEL, workspace_id, session_id, runner_id, epoch],
        separators=(",", ":"),
    ).encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _expected_credential(session_id: str, state: SessionCredentialState) -> str | None:
    if not state.runner_id:
        return None
    return derive_session_credential(
        session_credential_secret(),
        workspace_id=current_workspace_id(),
        session_id=session_id,
        runner_id=state.runner_id,
        epoch=state.epoch,
    )


def presented_session_credential(connection: HTTPConnection) -> str | None:
    """The credential a request carries, or ``None`` when it carries none."""
    value = (connection.headers.get(SESSION_CREDENTIAL_HEADER) or "").strip()
    return value or None


def runner_holds_session_credentials(app_state: Any, runner_id: str | None) -> bool:
    """Whether *runner_id* is connected here over a tunnel that advertises credentials."""
    registry = getattr(app_state, "tunnel_registry", None)
    connection = registry.get(runner_id) if registry is not None and runner_id else None
    return (
        connection is not None and SESSION_CREDENTIALS_CAPABILITY in connection.hello.capabilities
    )


def identity_requires_credential(
    app_state: Any, conversations: ConversationStore, session_id: str
) -> bool:
    """Whether the session is Otto's, a role's or a project's Lead.

    Their identity grants more than their person's own access, so a claim to be one of
    them always needs the credential, whatever runner hosts it.
    """
    session = conversations.get_conversation(session_id, label_keys=SESSION_CREDENTIAL_LABEL_KEYS)
    if session is None:
        return False
    if any(key in (session.labels or {}) for key in SESSION_CREDENTIAL_LABEL_KEYS):
        return True
    projects = getattr(app_state, "project_store", None)
    if not session.project_id or projects is None:
        return False
    project = projects.get_for_access([session.project_id]).get(session.project_id)
    return project is not None and project.main_session_id == session.id


def session_requires_credential(
    app_state: Any,
    conversations: ConversationStore,
    session_id: str,
    state: SessionCredentialState,
) -> bool:
    """Whether a claim to be *session_id* must carry its credential.

    True once the session is marked, while its runner is connected here with credentials,
    and always for Otto, Lead and role sessions.
    """
    return (
        state.required
        or runner_holds_session_credentials(app_state, state.runner_id)
        or identity_requires_credential(app_state, conversations, session_id)
    )


def session_needs_credential(
    app_state: Any, session_id: str, conversations: ConversationStore
) -> bool:
    """Whether a claim to be *session_id* must carry its credential, read fresh."""
    state = conversations.session_credential_state(session_id)
    return state is not None and session_requires_credential(
        app_state, conversations, session_id, state
    )


class CredentialCheck(Enum):
    """What a request's credential says about its claim to be one session."""

    #: It presents the session's current credential, which also proves the session's runner.
    PROVEN = "proven"
    #: It presents none, and the session doesn't require one.
    ABSENT = "absent"
    #: Its credential is wrong, another session's or from an earlier binding, or it
    #: presents none where the session requires one.
    REFUSED = "refused"


def check_session_credential(
    connection: HTTPConnection, session_id: str, conversations: ConversationStore
) -> CredentialCheck:
    """Check a request's claim to be *session_id* against the session's credential.

    A request without a runner's markers is the person's own, and isn't checked here.
    """
    if not any(header in connection.headers for header in _AGENT_MARKER_HEADERS):
        return CredentialCheck.ABSENT
    app_state = connection.app.state
    session_id = normalize_uuid(session_id) or session_id
    presented = presented_session_credential(connection)
    state = conversations.session_credential_state(session_id)
    if state is None:
        # A store without credentials, or a session that no longer exists.
        return CredentialCheck.ABSENT if presented is None else CredentialCheck.REFUSED
    if presented is not None:
        expected = _expected_credential(session_id, state)
        if expected is not None and hmac.compare_digest(presented, expected):
            return CredentialCheck.PROVEN
        return CredentialCheck.REFUSED
    if session_requires_credential(app_state, conversations, session_id, state):
        return CredentialCheck.REFUSED
    return CredentialCheck.ABSENT


def require_session_credential(
    connection: HTTPConnection, session_id: str, conversations: ConversationStore
) -> CredentialCheck:
    """Refuse a request that claims to be *session_id* without its credential where needed.

    :returns: :attr:`CredentialCheck.PROVEN` or :attr:`CredentialCheck.ABSENT`.
    :raises OmnigentError: 403 when the credential is wrong, or missing where required.
    """
    check = check_session_credential(connection, session_id, conversations)
    if check is CredentialCheck.REFUSED:
        raise OmnigentError(
            "The request doesn't carry this session's credential", code=ErrorCode.FORBIDDEN
        )
    return check


async def request_credential_check(
    connection: HTTPConnection, session_id: str, conversations: ConversationStore
) -> CredentialCheck:
    """:func:`check_session_credential` off the event loop, read once per request."""
    cached = getattr(connection.state, "session_credential_check", None)
    if cached is not None and cached[0] == session_id:
        return cached[1]
    check = await asyncio.to_thread(
        check_session_credential, connection, session_id, conversations
    )
    connection.state.session_credential_check = (session_id, check)
    return check


def cached_credential_check(connection: HTTPConnection, session_id: str) -> CredentialCheck | None:
    """The check :func:`request_credential_check` already made for *session_id*, if any."""
    cached = getattr(connection.state, "session_credential_check", None)
    return cached[1] if cached is not None and cached[0] == session_id else None


async def require_request_credential(
    connection: HTTPConnection, session_id: str, conversations: ConversationStore
) -> CredentialCheck:
    """Refuse, off the event loop, a request whose credential check for *session_id* fails.

    :raises OmnigentError: 403 when the credential is wrong, or missing where required.
    """
    check = await request_credential_check(connection, session_id, conversations)
    if check is CredentialCheck.REFUSED:
        raise OmnigentError(
            "The request doesn't carry this session's credential", code=ErrorCode.FORBIDDEN
        )
    return check


def _runner_cannot_hold_credential_error() -> OmnigentError:
    return OmnigentError(
        "This session needs a runner that holds session credentials. Update Omnigent on "
        "the execution host, then restart the host and the session's runner.",
        code=ErrorCode.RUNNER_CAPABILITY_MISMATCH,
    )


async def with_session_credential(
    payload: dict[str, object], conversation: Conversation, app_state: Any
) -> dict[str, object]:
    """Add *conversation*'s credential to a session-init *payload* for its runner.

    *app_state* is the server app's state, whose stores and tunnels apply; ``None``, for
    an embedded runner without a server app, sends no credential.

    The runner is the one *conversation* is bound to. A runner connected here over a
    tunnel without credentials gets none, and is refused for a session that requires
    one. Delivering to a tunnel that advertises credentials marks the session, so its
    credential is required from then on.

    :raises OmnigentError: ``runner_capability_mismatch`` when the runner can't hold a
        credential the session requires.
    """
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    runner_id = conversation.runner_id
    if app_state is None or not runner_id or not isinstance(envelope, dict):
        return payload
    conversations: ConversationStore = app_state.conversation_store
    registry = getattr(app_state, "tunnel_registry", None)
    tunnel = registry.get(runner_id) if registry is not None else None
    state = await asyncio.to_thread(conversations.session_credential_state, conversation.id)
    if state is None or state.runner_id != runner_id:
        # The binding moved; the next initialization delivers the new runner's credential.
        return payload
    if tunnel is not None and SESSION_CREDENTIALS_CAPABILITY not in tunnel.hello.capabilities:
        if await asyncio.to_thread(
            session_requires_credential, app_state, conversations, conversation.id, state
        ):
            raise _runner_cannot_hold_credential_error()
        return payload
    if tunnel is not None and not state.required:
        await asyncio.to_thread(conversations.mark_requires_session_credential, conversation.id)
    credential = _expected_credential(conversation.id, state)
    return {
        **payload,
        SESSION_INIT_PAYLOAD_KEY: {**envelope, SESSION_CREDENTIAL_ENVELOPE_FIELD: credential},
    }


async def mark_sessions_on_capable_connect(
    conversations: ConversationStore, runner_id: str, capabilities: Any
) -> None:
    """Mark every session bound to a runner that just connected with credentials."""
    if SESSION_CREDENTIALS_CAPABILITY not in capabilities:
        return
    await asyncio.to_thread(conversations.mark_runner_sessions_require_credential, runner_id)
