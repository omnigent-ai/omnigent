"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import nullcontext, suppress
from typing import TYPE_CHECKING, Any

from fastapi import Request

from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.host.frames import (
    CAP_SESSION_STOP_STATUS,
    HostSessionStopStatusFrame,
    encode_host_frame,
)
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.routing import ROUTING_LABEL_KEYS
from omnigent.server.project_cleanup_walks import (
    CLEANUP_CERTIFICATE_KEYS,
    CLEANUP_CERTIFICATE_STATEMENTS,
    CleanupAncestry,
    CleanupCollectionTooLarge,
    CleanupPending,
    cleanup_teardown_scope,
    cleanup_walk_scope,
    current_cleanup_budget,
    discard_cleanup_walks,
)
from omnigent.server.session_orchestration import require_archive_outside_source_lineage
from omnigent.stores.conversation_store import (
    MAX_SESSION_FAMILY_MEMBERS,
    PROJECT_CLEANUP_CLEARED_LABEL_KEY,
    PROJECT_CLEANUP_COMPLETED_LABEL_KEY,
    PROJECT_CLEANUP_MEMBER_LABEL_KEY,
    ClearedRunnerReceiptVoid,
    ConversationNotFoundError,
    ConversationStore,
    ProjectFenceOptions,
    RunnerBindingOptions,
    has_cleared_runner_receipt,
)
from omnigent.stores.host_store import host_is_live
from omnigent.stores.project_store import (
    FACTORY_CONFIG_KEY,
    PROJECT_SESSION_CLEANUP_STARTED,
    factory_config_enabled,
)
from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_KEYS

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.server.host_registry import HostConnection, HostRegistry

_ARCHIVE_CONCURRENCY = 32
# The longest declared fingerprint string column is workspace (2048 characters).
_CLEANUP_FINGERPRINT_SCALAR_CHARS = 2048


def project_fence_options(
    factory: FactoryRuntime | None, caller_id: str | None
) -> ProjectFenceOptions:
    """Keep off callers dark; check the destination owner under its store lock."""
    if factory is not None and factory.may_be_enabled() and factory.enabled_for(caller_id):
        return {"fence_project": factory.enabled_for}
    return {}


def runner_binding_project(
    factory: FactoryRuntime | None, member: Conversation, *, refuse_missing: bool = False
) -> str | None:
    """Read only an opted-in launch's project, retaining its placement through admission."""
    if member.project_id is None or factory is None or not factory.may_be_enabled():
        return None
    project = factory.project(member.project_id, refresh_gate=False)
    if project is None:
        return member.project_id if refuse_missing else None
    return member.project_id if project_requires_session_cleanup(project, factory) else None


async def runner_binding_options(
    factory: FactoryRuntime | None, member: Conversation
) -> RunnerBindingOptions:
    if factory is None or member.project_id is None:
        return {}
    return {"launch_binding": member}


async def invalidate_cleared_runner_receipt(
    factory: FactoryRuntime | None, conversation_store: ConversationStore, member: Conversation
) -> ClearedRunnerReceiptVoid | None:
    """Void *member*'s receipt; with Factory off the store voids none, so nothing runs."""
    if (
        member.labels.get(PROJECT_CLEANUP_CLEARED_LABEL_KEY)
        and factory is not None
        and factory.may_be_enabled()
    ):
        return await await_receipt_void(
            conversation_store,
            asyncio.to_thread(conversation_store.invalidate_cleared_runner_receipt, member),
        )
    return None


async def restore_unlaunched_receipt(
    conversation_store: ConversationStore,
    voided: ClearedRunnerReceiptVoid | None,
    admitted: Collection[str],
    *,
    bind_refused: bool = False,
) -> None:
    """Undo a refused attempt's void unless one of its launches passed admission."""
    if voided is not None and voided.conversation.id not in admitted:
        await asyncio.to_thread(
            conversation_store.restore_cleared_runner_receipt, voided, bind_refused=bind_refused
        )


async def await_receipt_void(
    conversation_store: ConversationStore,
    voiding: Awaitable[ClearedRunnerReceiptVoid | None],
) -> ClearedRunnerReceiptVoid | None:
    """Hand *voiding*'s void to the caller, or withdraw it if the caller is cancelled first."""
    work = asyncio.ensure_future(voiding)
    try:
        return await await_joined(work)
    except asyncio.CancelledError:
        # The caller never took the void, so nothing launched under it.
        if not work.cancelled() and work.exception() is None:
            with suppress(Exception):
                await await_joined(
                    restore_unlaunched_receipt(
                        conversation_store, work.result(), (), bind_refused=True
                    )
                )
        raise


class UnlaunchedReceiptGuard:
    """Restore a launch attempt's voids on any exit until its bind disarms the guard."""

    def __init__(
        self, conversation_store: ConversationStore, *voids: ClearedRunnerReceiptVoid | None
    ) -> None:
        self._conversation_store = conversation_store
        self._voids = list(voids)

    def disarm(self) -> None:
        """The bind settled the voids, and a launch frame may follow it."""
        self._voids.clear()

    async def __aenter__(self) -> UnlaunchedReceiptGuard:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        for void in self._voids:
            await restore_unlaunched_receipt(self._conversation_store, void, (), bind_refused=True)


# This prefix is already protected from client writes by older replicas.
_STOP_RECEIPT_LABEL = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.stopped_runner.v2"
_MEMBER_TEARDOWN_LABEL = PROJECT_CLEANUP_MEMBER_LABEL_KEY
_COMPLETION_CERTIFICATE_LABEL = PROJECT_CLEANUP_COMPLETED_LABEL_KEY
CLEANUP_LABEL_KEYS = (
    *ROUTING_LABEL_KEYS,
    _COMPLETION_CERTIFICATE_LABEL,
    PROJECT_CLEANUP_CLEARED_LABEL_KEY,
)
STOP_EVIDENCE_LABEL_KEYS = (
    *ROUTING_LABEL_KEYS,
    _STOP_RECEIPT_LABEL,
    PROJECT_CLEANUP_CLEARED_LABEL_KEY,
)

# An orphan's binding and host probe fit the existing cheap-check allowance.
assert len(PROFILE_LABEL_KEYS) + 3 <= CLEANUP_CERTIFICATE_KEYS
assert CLEANUP_CERTIFICATE_STATEMENTS >= 4


def require_cleanup_family_size(count: int) -> None:
    if count > MAX_SESSION_FAMILY_MEMBERS:
        raise OmnigentError(
            "Session nest exceeds the 100-member cleanup limit; "
            "repair its nest membership before retrying project cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "cleanup_family_too_large", "retryable": False},
        )


def _require_bounded_fingerprint(bindings: Sequence[Sequence[str | int | None]]) -> None:
    """Bound stored characters before JSON escaping expands them."""
    if len(bindings) > MAX_SESSION_FAMILY_MEMBERS:
        raise CleanupCollectionTooLarge
    for binding in bindings:
        for value in binding:
            if isinstance(value, str) and len(value) > _CLEANUP_FINGERPRINT_SCALAR_CHARS:
                raise CleanupCollectionTooLarge


def _fingerprint_bindings(bindings: Sequence[Sequence[str | int | None]]) -> str:
    """Encode only fixed-size string digests, one small binding manifest at a time."""
    _require_bounded_fingerprint(bindings)
    fingerprint = hashlib.sha256(b"project_cleanup.bindings.v2\n")
    for binding in bindings:
        manifest = [
            hashlib.sha256(value.encode("utf-8")).hexdigest() if isinstance(value, str) else value
            for value in binding
        ]
        fingerprint.update(json.dumps(manifest, separators=(",", ":")).encode("ascii"))
        fingerprint.update(b"\n")
    return fingerprint.hexdigest()


def _completion_certificate_value(targets: Mapping[str, Conversation | None]) -> str | None:
    if any(target is None for target in targets.values()):
        return None
    if len(targets) > MAX_SESSION_FAMILY_MEMBERS:
        raise CleanupCollectionTooLarge
    bindings: list[list[str | int | None]] = [
        [
            target.id,
            target.parent_conversation_id,
            target.side_chat_parent_id,
            target.project_id,
            target.host_id,
            target.runner_id,
            target.workspace,
            target.git_branch,
            target.archived,
            target.next_position,
        ]
        for _, target in sorted(targets.items())
        if target is not None
    ]
    return _fingerprint_bindings(bindings)


async def _completion_certificate_matches(
    member: Conversation, conversation_store: ConversationStore
) -> bool:
    from omnigent.server.routes._sessions.helpers import _collect_descendant_conversation_ids

    budget = current_cleanup_budget()
    assert budget is not None
    discard_cleanup_walks(member.id)
    descendants = await _collect_descendant_conversation_ids(
        conversation_store, member.id, cleanup=True
    )
    ids = [member.id, *descendants]
    # Seventeen indexed child pages plus three batched SELECTs; at most 33 keys.
    budget.take(0)
    budget.take(0)
    budget.take(len(ids))
    targets = await asyncio.to_thread(
        conversation_store.get_conversations, ids, label_keys=(_COMPLETION_CERTIFICATE_LABEL,)
    )
    walk = budget.descendant_snapshots[member.id]
    walk.targets = {target_id: targets.get(target_id) for target_id in ids}
    current = targets.get(member.id)
    return (
        current is not None
        and current.archived
        and current.project_id == member.project_id
        and current.runner_id == member.runner_id
        and current.host_id == member.host_id
        and current.labels.get(_COMPLETION_CERTIFICATE_LABEL) is not None
        and current.labels[_COMPLETION_CERTIFICATE_LABEL]
        == _completion_certificate_value(walk.targets)
    )


def _member_teardown_value(member: Conversation) -> str:
    binding = [member.project_id, member.host_id, member.workspace, member.git_branch]
    return _fingerprint_bindings([binding])


def _stop_receipt_value(session_id: str, host_id: str, runner_id: str) -> str:
    return f"{session_id}:{host_id}:{runner_id}"


def runner_stop_receipt_host(
    member: Conversation,
    conversation_store: ConversationStore,
    *,
    ancestry: dict[str, Conversation | None] | None = None,
) -> str | None:
    """Validate the owning session's generation-bound stop receipt, not process exit."""
    from omnigent.server.routes._sessions.helpers import _host_runner_owner

    if not member.runner_id:
        return None
    label_keys = (*ROUTING_LABEL_KEYS, _STOP_RECEIPT_LABEL)
    current = (
        conversation_store.get_conversation(member.id, label_keys=label_keys)
        if ancestry is None
        else ancestry[member.id]
    )
    if current is None or current.runner_id != member.runner_id:
        return None
    owner = _host_runner_owner(
        current,
        conversation_store,
        label_keys=label_keys,
        ancestry=ancestry,
    )
    if owner is None:
        return None
    value = owner.labels.get(_STOP_RECEIPT_LABEL, "")
    parts = value.split(":", 2)
    if (
        len(parts) == 3
        and parts[0] == owner.id
        and parts[1] == owner.host_id
        and parts[2] == member.runner_id
        and (member.host_id is None or member.host_id == parts[1])
        and _stop_receipt_value(owner.id, parts[1], member.runner_id) == value
    ):
        return parts[1]
    return None


async def cleanup_descendant_stop_confirmed(
    target: Conversation,
    conversation_store: ConversationStore,
    registry: HostRegistry | None,
    ancestry: dict[str, Conversation | None],
) -> bool:
    """Confirm this session's stop or the exact owning runner's exit."""
    from omnigent.runner.routing import routing_host_session
    from omnigent.server.routes._sessions.helpers import _host_runner_owner
    from omnigent.server.routes._sessions.orchestration import _query_host_runner_status

    routed: Conversation | None = target
    if has_cleared_runner_receipt(target):
        return True
    if target.runner_id is None:
        if target.host_id is not None:
            routed = (
                ancestry[target.parent_conversation_id] if target.parent_conversation_id else None
            )
        if routed is None:
            return False
        routed = await asyncio.to_thread(
            routing_host_session,
            routed,
            conversation_store,
            label_keys=STOP_EVIDENCE_LABEL_KEYS,
            ancestry=ancestry,
        )
        if routed is None or target.host_id not in (None, routed.host_id):
            return False
    if routed is None:
        return False
    owner = await asyncio.to_thread(
        _host_runner_owner,
        routed,
        conversation_store,
        label_keys=STOP_EVIDENCE_LABEL_KEYS,
        ancestry=ancestry,
    )
    if owner is None or owner.host_id is None or not owner.runner_id:
        if target.runner_id and target.host_id is None and target.parent_conversation_id:
            raise _retained_runner_exit_unavailable(target)
        return False
    evidence_runner_id = target.runner_id or owner.runner_id
    retained_generation = evidence_runner_id != owner.runner_id
    receipt_host = await asyncio.to_thread(
        runner_stop_receipt_host,
        target if target.runner_id is not None else owner,
        conversation_store,
        ancestry=ancestry,
    )
    connection = registry.get(owner.host_id) if registry is not None else None
    if target.runner_id is not None and receipt_host is not None and connection is None:
        return True
    if connection is not None:
        assert registry is not None
        budget = current_cleanup_budget()
        assert budget is not None
        budget.take(1)
        if await _query_host_runner_status(connection, registry, evidence_runner_id) == "dead":
            return registry.get(owner.host_id) is connection
    elif retained_generation:
        raise _retained_runner_exit_unavailable(target, owner.host_id)
    return (
        await query_session_stop_status(
            owner if target.runner_id is None else target,
            conversation_store,
            registry,
            target_session_id=owner.id if retained_generation else target.id,
            ancestry=ancestry,
        )
        == "stopped"
    )


async def cleanup_stop_bindings_unchanged(
    ancestry: dict[str, Conversation | None], conversation_store: ConversationStore
) -> bool:
    """Revalidate the stored routing and receipt snapshot after exit probes."""

    budget = current_cleanup_budget()
    assert budget is not None
    # A 17-session tree plus at most two bounded 16-ancestor owner/routing walks.
    assert len(ancestry) <= 49
    budget.take(0)
    budget.take(0)
    budget.take(len(ancestry))
    current = await asyncio.to_thread(
        conversation_store.get_conversations, list(ancestry), label_keys=STOP_EVIDENCE_LABEL_KEYS
    )

    def binding(target: Conversation | None) -> object:
        if target is None:
            return None
        return (
            target.parent_conversation_id,
            target.root_conversation_id,
            target.host_id,
            target.runner_id,
            target.labels,
        )

    return all(binding(current.get(key)) == binding(target) for key, target in ancestry.items())


class DescendantStopRequired(OmnigentError):
    """An unfiled descendant needs an owner-routed stop before cleanup can resume."""


class HostUpgradeRequired(OmnigentError):
    """The owner host cannot supply session-scoped teardown evidence."""


class RunnerExitEvidenceUnavailable(OmnigentError):
    """A rejected stop left no exit evidence for this runner generation."""


def _retained_runner_exit_unavailable(
    member: Conversation, host_id: str | None = None
) -> RunnerExitEvidenceUnavailable:
    return RunnerExitEvidenceUnavailable(
        f"Session '{member.id}' retains runner '{member.runner_id}' without confirmed "
        "exit evidence; its owner can clear this stale binding with PATCH "
        f'/v1/sessions/{member.id} (runner_id=""), then retry project cleanup.',
        code=ErrorCode.CONFLICT,
        fields={
            "cleanup_code": "runner_exit_evidence_unavailable",
            "session_id": member.id,
            "host_id": host_id,
            "runner_id": member.runner_id,
            "retryable": False,
        },
    )


async def _query_host_session_stop_status(
    connection: HostConnection, registry: HostRegistry, session_id: str, runner_id: str
) -> str | None:
    """Read exact-session, exact-generation evidence from one connected host."""
    from omnigent.server.routes import sessions as facade

    if CAP_SESSION_STOP_STATUS not in connection.hello.capabilities:
        raise HostUpgradeRequired(
            f"Upgrade host '{connection.hello.name}' and retry project cleanup.",
            code=ErrorCode.CONFLICT,
            fields={
                "cleanup_code": "host_upgrade_required",
                "host_id": connection.host_id,
                "retryable": True,
            },
        )
    budget = current_cleanup_budget()
    if budget is not None:
        budget.take(1)
    request_id = secrets.token_hex(8)
    future: asyncio.Future[dict[str, str | None]] = asyncio.get_running_loop().create_future()
    connection.pending_session_stop_status[request_id] = future
    try:
        registry.send_text(
            connection,
            encode_host_frame(
                HostSessionStopStatusFrame(
                    request_id=request_id,
                    session_id=session_id,
                    runner_id=runner_id,
                )
            ),
        )
        result = await asyncio.wait_for(future, timeout=facade._HOST_RUNNER_STATUS_TIMEOUT_S)
        if (
            registry.get(connection.host_id) is connection
            and result.get("session_id") == session_id
            and result.get("runner_id") == runner_id
        ):
            return result.get("status")
    except (TimeoutError, ConnectionError):
        return None
    finally:
        connection.pending_session_stop_status.pop(request_id, None)
    return None


async def query_session_stop_status(
    member: Conversation,
    conversation_store: ConversationStore,
    registry: HostRegistry | None,
    *,
    target_session_id: str | None = None,
    record_receipt: bool = False,
    deferred_receipts: dict[str, dict[str, str]] | None = None,
    require_exit_evidence: bool = False,
    ancestry: dict[str, Conversation | None] | None = None,
) -> str | None:
    """Ask only the connected owner about this exact session generation."""
    from omnigent.server.routes._sessions.helpers import _host_runner_owner

    if not member.runner_id or registry is None:
        return None
    session_id = member.id if target_session_id is None else target_session_id
    owner = await asyncio.to_thread(
        _host_runner_owner,
        member,
        conversation_store,
        label_keys=ROUTING_LABEL_KEYS,
        ancestry=ancestry,
    )
    if owner is None or owner.host_id is None:
        return None
    retained_generation = owner.runner_id != member.runner_id
    budget = current_cleanup_budget()
    if retained_generation and budget is None:
        return None
    if retained_generation and target_session_id is None:
        session_id = owner.id
    connection = registry.get(owner.host_id)
    if connection is None or connection.host_id != owner.host_id:
        if retained_generation:
            raise _retained_runner_exit_unavailable(member, owner.host_id)
        return None
    try:
        status = await _query_host_session_stop_status(
            connection, registry, session_id, member.runner_id
        )
        if status is None:
            return None
        current_ancestry = None
        if ancestry is not None:
            # The initial owner walk already bounded and loaded this entire lineage.
            ids: list[str] = []
            visited: set[str] = set()
            target: Conversation | None = member
            for _ in range(17):
                if target is None or target.id in visited:
                    return None
                visited.add(target.id)
                ids.append(target.id)
                if target.parent_conversation_id is None:
                    break
                target = ancestry.get(target.parent_conversation_id)
            else:
                return None
            assert budget is not None
            budget.take(0)
            budget.take(0)
            budget.take(len(ids))
            current_ancestry = defaultdict(
                lambda: None,
                await asyncio.to_thread(
                    conversation_store.get_conversations, ids, label_keys=ROUTING_LABEL_KEYS
                ),
            )
            current = current_ancestry[member.id]
        else:
            current = await asyncio.to_thread(
                conversation_store.get_conversation, member.id, label_keys=ROUTING_LABEL_KEYS
            )
        current_owner = (
            await asyncio.to_thread(
                _host_runner_owner,
                current,
                conversation_store,
                label_keys=ROUTING_LABEL_KEYS,
                ancestry=current_ancestry,
            )
            if current is not None
            else None
        )
        if (
            registry.get(owner.host_id) is connection
            and current is not None
            and current.runner_id == member.runner_id
            and current_owner is not None
            and (current_owner.id, current_owner.host_id, current_owner.runner_id)
            == (owner.id, owner.host_id, owner.runner_id)
        ):
            if retained_generation and status == "unknown":
                raise _retained_runner_exit_unavailable(member, owner.host_id)
            if require_exit_evidence and status == "unknown":
                raise RunnerExitEvidenceUnavailable(
                    f"Session '{member.id}' has no confirmed runner exit evidence on "
                    f"host '{connection.hello.name}' ({owner.host_id}); have the session "
                    "owner archive and unfile it in one update, then retry project cleanup.",
                    code=ErrorCode.CONFLICT,
                    fields={
                        "cleanup_code": "runner_exit_evidence_unavailable",
                        "session_id": member.id,
                        "host_id": owner.host_id,
                        "runner_id": member.runner_id,
                        "retryable": False,
                    },
                )
            if record_receipt and session_id == member.id == owner.id and status == "stopped":
                if budget is not None:
                    # The receipt reuses the generation's already-counted key.
                    budget.take(0)
                labels = {
                    _STOP_RECEIPT_LABEL: _stop_receipt_value(
                        owner.id, owner.host_id, member.runner_id
                    )
                }
                if deferred_receipts is not None:
                    deferred_receipts[owner.id] = labels
                else:
                    await asyncio.to_thread(conversation_store.set_labels, owner.id, labels)
            return status
    except (TimeoutError, ConnectionError):
        return None
    return None


def require_family_in_project(
    members: list[Conversation],
    project_id: str,
    placements: Mapping[str, str | None] | None = None,
) -> None:
    if any(member.project_id != project_id for member in members) or (
        placements is not None and any(source != project_id for source in placements.values())
    ):
        raise OmnigentError(
            "Session family spans projects; turn Factory off for the project, "
            "then have an owner move or unfile the family's representative "
            "before retrying cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "family_spans_projects"},
        )


async def archive_project_member(
    request: Request,
    user_id: str | None,
    project: Project,
    member: Conversation,
    conversation_store: ConversationStore,
    *,
    wait_for_stop: bool = False,
) -> None:
    options: dict[str, Any] = {"cleanup_project": project}
    if wait_for_stop:
        options["wait_for_stop"] = True

    certificate = bool(
        wait_for_stop and member.archived and member.labels.get(_COMPLETION_CERTIFICATE_LABEL)
    )
    with cleanup_walk_scope() if current_cleanup_budget() is None else nullcontext():
        parent = current_cleanup_budget()
        prepared = (
            parent.prepared_teardowns.pop(member.id, None) if wait_for_stop and parent else None
        )
        async with (
            cleanup_teardown_scope(certificate=certificate, prepared=prepared)
            if wait_for_stop
            else nullcontext()
        ) as budget:
            if prepared is not None:
                assert budget is not None
                budget.reserve_full_preparation()
            elif wait_for_stop and certificate:
                if await _completion_certificate_matches(member, conversation_store):
                    return
                assert budget is not None
                budget.reserve_full_preparation()
            try:
                if not await await_joined(
                    request.app.state.session_archive(request, user_id, member.id, **options)
                ):
                    raise OmnigentError("Session archive failed", code=ErrorCode.CONFLICT)
            except CleanupPending:
                raise
            except BaseException:
                if wait_for_stop:
                    discard_cleanup_walks(member.id, member.runner_id)
                raise
            else:
                if wait_for_stop:
                    discard_cleanup_walks(member.id, member.runner_id)


class MissingHistoryStopUnavailable(OmnigentError):
    """An orphaned binding has no confirmed teardown evidence."""

    def __init__(self, session_id: str, *, retryable: bool = False) -> None:
        super().__init__(
            f"Session '{session_id}' has missing history and its host can't confirm "
            "that its runner exited; its owner can PATCH this session with "
            'archived=true and project_id="" to unfile it, then retry project cleanup.'
            + (" Retry project cleanup once teardown can be confirmed." if retryable else ""),
            code=ErrorCode.CONFLICT,
            fields={
                "cleanup_code": "partly_completed"
                if retryable
                else "missing_history_stop_unavailable",
                "session_id": session_id,
                "retryable": retryable,
            },
        )


async def verify_missing_project_members(
    request: Request,
    session_ids: list[str],
    conversation_store: ConversationStore,
) -> dict[str, tuple[str | None, str | None]]:
    """Keep orphan bindings only after exact-generation stop evidence is confirmed."""
    verified = {}
    registry = getattr(request.app.state, "host_registry", None)
    for session_id in session_ids:
        async with cleanup_teardown_scope(certificate=True) as budget:
            # Seven profile keys, one metadata key and one status charge.
            budget.take(len(PROFILE_LABEL_KEYS) + 1)
            budget.take(0)
            try:
                binding = await asyncio.to_thread(
                    conversation_store.get_profile_host_binding, session_id
                )
            except ConversationNotFoundError:
                continue
            if binding.runner_id is not None or binding.host_id is not None:
                connection = (
                    registry.get(binding.host_id)
                    if registry is not None and binding.host_id is not None
                    else None
                )
                if not binding.runner_id or not binding.host_id:
                    raise MissingHistoryStopUnavailable(session_id)
                if registry is None or connection is None or connection.host_id != binding.host_id:
                    host_store = getattr(request.app.state, "host_store", None)
                    if host_store is not None:
                        budget.take(1)
                        host = await asyncio.to_thread(host_store.get_host, binding.host_id)
                        if host is None:
                            raise MissingHistoryStopUnavailable(session_id)
                        from omnigent.server.routes._host_launch import _deployment_is_sharded

                        # Preflight precedes every write, so the owning replica can replay it.
                        if _deployment_is_sharded() and host_is_live(host):
                            raise WrongReplicaError(
                                "host is on another replica; retry with the host's slice key",
                                host_id=binding.host_id,
                                replay_safe=True,
                            )
                    raise MissingHistoryStopUnavailable(session_id, retryable=True)
                status = await _query_host_session_stop_status(
                    connection, registry, session_id, binding.runner_id
                )
                if status != "stopped":
                    raise MissingHistoryStopUnavailable(session_id, retryable=True)
            verified[session_id] = (binding.runner_id, binding.host_id)
    return verified


async def unfile_archived_project_family(
    project: Project,
    session_id: str,
    members: list[Conversation],
    conversation_store: ConversationStore,
    *,
    expected_members: list[Conversation] | None = None,
    expected_member_ids: frozenset[str] | None = None,
    missing_runner_bindings: Mapping[str, tuple[str | None, str | None]] | None = None,
) -> None:
    snapshots = members if expected_members is None else expected_members
    if not await asyncio.to_thread(
        conversation_store.set_conversation_project,
        members[0].id if members else session_id,
        None,
        expected_project_id=project.id,
        require_archived=True,
        expected_member_ids=expected_member_ids,
        expected_runner_bindings={
            **(missing_runner_bindings or {}),
            **{member.id: (member.runner_id, member.host_id) for member in snapshots},
        },
        expected_cleared_receipts={
            member.id: member.labels[PROJECT_CLEANUP_CLEARED_LABEL_KEY]
            for member in snapshots
            if has_cleared_runner_receipt(member)
        },
    ):
        raise OmnigentError("Session unfile failed", code=ErrorCode.CONFLICT)


async def preflight_project_family_archive(
    request: Request,
    members: list[Conversation],
    conversation_store: ConversationStore,
    *,
    reconcile_archived: bool = False,
    deferred_receipts: dict[str, dict[str, str]] | None = None,
) -> tuple[list[Conversation], list[tuple[Conversation, WrongReplicaError]]]:
    """Verify stop evidence before any archive or placement writes."""
    from omnigent.server.routes.sessions.routes_core import (
        _require_archive_spares_source_runner,
        _require_archive_teardown_replica,
    )

    local = []
    remote: list[tuple[Conversation, WrongReplicaError]] = []
    # A fresh allowance fits one uncertified member, advancing durable completion.
    if reconcile_archived:
        require_cleanup_family_size(len(members))
        members = sorted(
            members,
            key=lambda member: (
                bool(member.archived and member.labels.get(_COMPLETION_CERTIFICATE_LABEL)),
                member.archived,
            ),
        )
    for member in members:
        if reconcile_archived and member.runner_id is not None and member.host_id is None:
            from omnigent.runner.routing import routing_host_session

            owner = await asyncio.to_thread(
                routing_host_session,
                member,
                conversation_store,
                label_keys=ROUTING_LABEL_KEYS,
                ancestry=CleanupAncestry(conversation_store, {member.id: member}),
            )
            if owner is None:
                raise OmnigentError(
                    f"Session '{member.id}' uses a standalone runner without host exit "
                    "evidence; have the session owner archive and unfile it in one "
                    "update, then retry project cleanup.",
                    code=ErrorCode.CONFLICT,
                    fields={
                        "cleanup_code": "standalone_runner_exit_unavailable",
                        "session_id": member.id,
                        "runner_id": member.runner_id,
                        "retryable": False,
                    },
                )
        if (
            reconcile_archived
            and member.host_id is not None
            and member.runner_id is None
            and not has_cleared_runner_receipt(member)
        ):
            raise OmnigentError(
                "Session runner generation is missing; have the session owner archive "
                "and unfile it in one update, then retry project cleanup.",
                code=ErrorCode.CONFLICT,
                fields={
                    "cleanup_code": "runner_generation_missing",
                    "session_id": member.id,
                    "retryable": False,
                },
            )
        if (
            reconcile_archived
            and member.archived
            and member.labels.get(_COMPLETION_CERTIFICATE_LABEL)
        ):
            parent = current_cleanup_budget()
            assert parent is not None
            async with cleanup_teardown_scope(certificate=True) as prepared:
                if await _completion_certificate_matches(member, conversation_store):
                    continue
                # Keep the reservation and snapshot for a single full-teardown upgrade.
                prepared.retain_reservation = True
                parent.prepared_teardowns[member.id] = prepared
        elif member.archived:
            if not reconcile_archived:
                continue

            budget = current_cleanup_budget()
            if budget is not None:
                budget.take(1)
            children = await asyncio.to_thread(
                conversation_store.list_child_conversation_ids_page,
                member.id,
                limit=1,
            )
            if member.runner_id is None:
                completed = await asyncio.to_thread(
                    conversation_store.get_conversation,
                    member.id,
                    label_keys=(_MEMBER_TEARDOWN_LABEL,),
                )
                if (
                    not children
                    and completed is not None
                    and (
                        completed.labels.get(_MEMBER_TEARDOWN_LABEL)
                        == _member_teardown_value(member)
                        or (member.host_id is None and not member.git_branch)
                    )
                ):
                    continue
            # The owning host already acknowledged this archived runner generation.
            receipt_host = await asyncio.to_thread(
                runner_stop_receipt_host, member, conversation_store
            )
            if not children and receipt_host is not None and member.runner_id is not None:
                from omnigent.server.routes._sessions.orchestration import (
                    _query_host_runner_status,
                )

                registry = getattr(request.app.state, "host_registry", None)
                connection = registry.get(receipt_host) if registry is not None else None
                if (
                    registry is None
                    or connection is None
                    or await _query_host_runner_status(connection, registry, member.runner_id)
                    == "dead"
                ):
                    continue
            if not children and member.runner_id is not None:
                registry = getattr(request.app.state, "host_registry", None)
                if (
                    await query_session_stop_status(
                        member,
                        conversation_store,
                        registry,
                        record_receipt=True,
                        deferred_receipts=deferred_receipts,
                    )
                    == "stopped"
                ):
                    continue
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            await asyncio.to_thread(
                require_archive_outside_source_lineage,
                request,
                member.id,
                conversation_store,
                wait_for_stop=reconcile_archived,
            )
            await _require_archive_spares_source_runner(
                request, member.id, conversation_store, wait_for_stop=reconcile_archived
            )
        try:
            await _require_archive_teardown_replica(
                request,
                member.id,
                conversation_store,
                member,
                wait_for_stop=reconcile_archived,
            )
        except WrongReplicaError as error:
            remote.append((member, error))
        else:
            local.append(member)
    return local, remote


async def apply_project_family_cleanup(
    request: Request,
    user_id: str | None,
    project: Project,
    session_id: str,
    local: list[Conversation],
    remote: list[tuple[Conversation, WrongReplicaError]],
    conversation_store: ConversationStore,
    *,
    wait_for_stop: bool = False,
    defer_unfile: bool = False,
    expected_members: list[Conversation] | None = None,
    expected_member_ids: frozenset[str] | None = None,
    missing_runner_bindings: Mapping[str, tuple[str | None, str | None]] | None = None,
) -> set[str]:
    """Stop local members, then detach only families whose teardown is complete."""
    remote_host_ids: set[str] = set()
    for _, error in remote:
        if error.host_id is None:
            raise error
        remote_host_ids.add(error.host_id)
    if wait_for_stop:
        require_cleanup_family_size(len(expected_members or local))
        local = sorted(
            local,
            key=lambda member: (
                bool(member.archived and member.labels.get(_COMPLETION_CERTIFICATE_LABEL)),
                member.archived,
            ),
        )
        semaphore = asyncio.Semaphore(_ARCHIVE_CONCURRENCY)

        async def archive(member: Conversation) -> None:
            async with semaphore:
                await archive_project_member(
                    request, user_id, project, member, conversation_store, wait_for_stop=True
                )

        results = await asyncio.gather(
            *(archive(member) for member in local), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    else:
        for member in local:
            await archive_project_member(request, user_id, project, member, conversation_store)
    current = await asyncio.to_thread(
        conversation_store.get_project_cleanup_family,
        session_id,
        label_keys=ROUTING_LABEL_KEYS,
    )
    placements = await asyncio.to_thread(
        conversation_store.get_session_family_placements, session_id
    )
    if not placements:
        return remote_host_ids
    require_family_in_project(current, project.id, placements)
    if not defer_unfile and (not current or all(member.archived for member in current)):
        await unfile_archived_project_family(
            project,
            session_id,
            current,
            conversation_store,
            expected_members=expected_members,
            expected_member_ids=expected_member_ids,
            missing_runner_bindings=missing_runner_bindings,
        )
    return remote_host_ids


def factory_project_resolver(
    factory: FactoryRuntime | None, *, include_cleanup: bool = False
) -> Callable[[Project], bool]:
    """Resolve Factory lazily, caching deployment and owner flags for one request."""
    may_be_enabled: bool | None = None
    tables_ready: bool | None = None
    enabled_owners: dict[str | None, bool] = {}

    def uses_factory(project: Project) -> bool:
        nonlocal may_be_enabled, tables_ready
        settings = project.config.get(FACTORY_CONFIG_KEY)
        if factory is None or not isinstance(settings, dict):
            return False
        if not include_cleanup and not factory_config_enabled(project.config):
            return False
        if may_be_enabled is None:
            may_be_enabled = factory.may_be_enabled()
        if not may_be_enabled:
            return False
        if project.user_id not in enabled_owners:
            enabled_owners[project.user_id] = factory.enabled_for(project.user_id)
        if not enabled_owners[project.user_id]:
            return False
        if include_cleanup and not (
            factory_config_enabled(project.config)
            or settings.get(PROJECT_SESSION_CLEANUP_STARTED) is True
        ):
            return False
        if include_cleanup and tables_ready is None:
            tables_ready = factory.tables_ready()
        return not include_cleanup or bool(tables_ready)

    return uses_factory


def project_cleanup_available(project: Project, factory: FactoryRuntime | None) -> bool:
    """Ticket cleanup disables the project setting while member cleanup may still resume."""
    return (
        "factory" in project.config
        and factory is not None
        and factory.may_be_enabled()
        and factory.enabled_for(project.user_id)
        and factory.tables_ready()
    )


def project_uses_factory(project: Project, factory: FactoryRuntime | None) -> bool:
    """Honor the owner's live flag and the project's plain Factory setting."""
    return factory_project_resolver(factory)(project)


def project_requires_session_cleanup(project: Project, factory: FactoryRuntime | None) -> bool:
    """Preserve strict deletion after the ticket step disables Factory work."""
    return factory_project_resolver(factory, include_cleanup=True)(project)
