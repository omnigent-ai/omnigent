"""Browser action bridge routes.

An action runs in the desktop app's embedded browser by default. A ``mac_chrome``
claim runs it in Google Chrome on the session owner's Mac instead, signed in as
them, so only the owner's desktop bound to the session may make one, and only for
an action the session's own runner marked eligible. That desktop gets a short head
start over embedded claims; after it, they take the action as before. An action issued
while no desktop was bound runs on the owner's Mac Chrome only by promotion: the desktop
that won its embedded claim binds the session to itself and promotes that same lease
(``browser/action_promote``), checked against the live session as a ``mac_chrome`` claim is.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from enum import StrEnum
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Request,
)
from pydantic import BaseModel, Field

from omnigent.chrome_browser_desktop_binding import bound_device_id, desktop_binding_generation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import (
    session_stream,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    RESERVED_USER_LOCAL,
    AuthProvider,
)
from omnigent.server.feature_flags import (
    Feature,
    FeatureFlags,
    deployment_gate_enabled,
)
from omnigent.server.routes._agent_origin import runner_hosts_session
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    is_session_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._mac_chrome_input import (
    OWNER_PRIVATE_GRANT_PAGE,
    PROVENANCE_LABEL_KEYS,
    mac_chrome_on,
    provenance_clean,
    session_takes_only_owner_input,
)
from omnigent.server.routes._sessions.common import (
    _BROWSER_ACTION_NO_RENDERER_RESULT,
    _BROWSER_ACTION_TIMEOUT_RESULT,
    _browser_action_claim_events,
    _browser_action_claims,
    _browser_action_mac_chrome,
    _browser_action_owners,
    _browser_action_registry,
    _BrowserMacChromeAction,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.schemas import (
    BrowserActionRequestEvent,
)
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    Conversation,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

_logger = logging.getLogger(__name__)

# The labels the ownership walks read (``runner_hosts_session`` and the owner-private
# check), plus the provenance labels, so rows authorization already read serve them all.
_OWNERSHIP_LABEL_KEYS = (
    CLOSED_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    *PROVENANCE_LABEL_KEYS,
)
# What a stamped request reads of its session once: the binding and the ownership labels.
_MAC_CHROME_SESSION_LABEL_KEYS = (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY, *_OWNERSHIP_LABEL_KEYS)


class MacChromeRefusal(StrEnum):
    """Why a ``mac_chrome`` claim was refused, sent as the claim's ``refused``."""

    TURNED_OFF = "turned_off"
    NOT_OWNER = "not_owner"
    NOT_ELIGIBLE = "not_eligible"
    NOT_BOUND = "not_bound"
    WRONG_DEVICE = "wrong_device"
    BINDING_CHANGED = "binding_changed"
    SHARED = "shared"
    # Only from ``browser/action_promote``.
    EXPIRED = "expired"
    WRONG_TOKEN = "wrong_token"
    ISSUED_BOUND = "issued_bound"


class BrowserActionClaimRequest(BaseModel):
    """Optional body of a claim; an empty one claims for the embedded browser."""

    executor: Literal["embedded", "mac_chrome"] = "embedded"
    device_id: str | None = None
    """The claiming desktop's device id, required for ``mac_chrome``."""
    decline: bool = False
    """With ``mac_chrome``: the bound device won't run this action, so embedded
    claims stop waiting for it at once. Takes no lease."""


class BrowserActionPromoteRequest(BaseModel):
    """The lease a desktop holds on an action, and the binding to its device it made."""

    claim_token: str = Field(min_length=1, max_length=256)
    device_id: str = Field(min_length=1, max_length=128)
    generation: str = Field(min_length=1, max_length=128)
    """The generation that device's bind answered with."""


def register_browser_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the browser routes on router."""

    @router.post(
        "/sessions/{session_id}/browser/action_request",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def browser_action_request(
        request: Request,
        session_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Park one embedded-browser action and await the renderer result.

        Mints an ``action_id``, parks a Future owned by ``session_id``, publishes
        a ``browser.action_request`` event, gives a renderer a short claim grace,
        and then awaits up to ``_BROWSER_ACTION_AWAIT_S`` for the claimed action.
        An unclaimed request returns promptly so a non-renderer stream subscriber
        cannot cause the full timeout. Called by the runner's ``browser_*``
        dispatch, not the LLM.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param body: ``{"action": <str>, "args": <dict>, "mac_chrome_eligible":
            <bool>}`` where ``action`` is the ``browser_`` tool name minus the
            prefix, and ``mac_chrome_eligible`` says the runner allows the
            owner's Mac Chrome to run it. It counts only from the session's own
            runner (its tunnel token, on the owner's behalf), and only while no one
            else can add input to the session; a missing stamp, any other caller or
            a shared session is not eligible.
        :returns: The renderer's action-result JSON, or the timeout result.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        stamped = body.get("mac_chrome_eligible") is True and mac_chrome_on(request)
        # The rows authorization reads (the session and any parents a sub-agent's access
        # walks), shared with the runner's ownership check so neither reads them twice.
        ancestry: dict[str, Conversation | None] | None = {} if stamped else None
        access = await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            label_keys=_MAC_CHROME_SESSION_LABEL_KEYS if stamped else None,
            ancestry=ancestry,
        )
        action = body.get("action")
        args = body.get("args")
        if not isinstance(action, str) or not action:
            raise OmnigentError(
                "browser action_request requires a non-empty 'action'",
                code=ErrorCode.INVALID_INPUT,
            )
        if not isinstance(args, dict):
            args = {}
        mac_chrome = False
        binding = None
        if stamped:
            # Read once: the authorization's row, or (for admins and servers without
            # permissions, which don't return one) a fetch with the same labels.
            conversation = access.conversation or await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
                label_keys=_MAC_CHROME_SESSION_LABEL_KEYS,
            )
            # Editors, admins and other sessions' agents can reach this route too; the
            # result of an owner's signed-in Chrome must go only to the owner's runner.
            cache = {**(ancestry or {})}
            if conversation is not None:
                cache[conversation.id] = conversation
            # Mac Chrome is signed in as the owner, so only their own input may steer it:
            # the session's own runner, and a session no one else can add input to, in
            # one ownership walk, then no one else's input in any session it walked and a
            # root created while that was tracked.
            mac_chrome = (
                conversation is not None
                and await asyncio.to_thread(
                    runner_hosts_session,
                    request,
                    conversation,
                    owner=user_id,
                    auth_provider=auth_provider,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    conversation_cache=cache,
                    owner_private=True,
                    grant_page_limit=OWNER_PRIVATE_GRANT_PAGE,
                    label_keys=PROVENANCE_LABEL_KEYS,
                )
                and await asyncio.to_thread(
                    provenance_clean, conversation, cache, conversation_store
                )
            )
            if mac_chrome and conversation is not None:
                binding = conversation.labels.get(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY)
            else:
                _logger.info(
                    "Ignoring mac_chrome_eligible on session %s: not from its own runner, "
                    "or others can add input to it or have",
                    session_id,
                )

        action_id = f"baction_{secrets.token_hex(16)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        claimed = asyncio.Event()
        _browser_action_registry[action_id] = future
        _browser_action_claim_events[action_id] = claimed
        _browser_action_owners[action_id] = session_id
        from omnigent.server.routes import sessions as _sessions_facade

        bound_device = bound_device_id(binding)
        if mac_chrome:
            head_start_over = asyncio.Event()
            if bound_device is None:
                head_start_over.set()
            _browser_action_mac_chrome[action_id] = _BrowserMacChromeAction(
                binding=binding,
                bound_device=bound_device,
                head_start_over=head_start_over,
                head_start_ends_at=asyncio.get_running_loop().time()
                + _sessions_facade._BROWSER_ACTION_MAC_CHROME_HEAD_START_S,
            )
        try:
            event = BrowserActionRequestEvent(
                type="browser.action_request",
                action_id=action_id,
                action=action,
                args=args,
                mac_chrome_eligible=mac_chrome,
                bound_device=bound_device,
            )

            delivered = _sessions_facade.session_stream.publish(session_id, event.model_dump())
            if delivered == 0:
                # Fail fast: the stream has no buffer or replay, so a
                # request delivered to zero subscribers can never be
                # answered — return immediately
                # instead of holding the runner's POST for the full
                # await budget. Checked on the publish return (not a
                # separate pre-check) so a subscriber disconnecting
                # between check and publish can't reintroduce the wait.
                return _BROWSER_ACTION_NO_RENDERER_RESULT
            try:
                await asyncio.wait_for(
                    claimed.wait(),
                    timeout=_sessions_facade._BROWSER_ACTION_CLAIM_GRACE_S,
                )
            except TimeoutError:
                # ``wait_for`` can time out in the same event-loop tick that
                # the claim handler sets the event. Honor that accepted lease
                # so the renderer cannot execute a side effect after we report
                # that no renderer claimed it.
                if not claimed.is_set():
                    return _BROWSER_ACTION_NO_RENDERER_RESULT
            done, _pending = await asyncio.wait(
                {future},
                timeout=_sessions_facade._BROWSER_ACTION_AWAIT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if future in done and not future.cancelled():
                return future.result()
            # Timed out/cancelled with no renderer result (no subscribed app).
            return _BROWSER_ACTION_TIMEOUT_RESULT
        finally:
            # Drop registry entries so a resolved/timed-out action leaks nothing.
            if _browser_action_registry.get(action_id) is future:
                _browser_action_registry.pop(action_id, None)
            _browser_action_claim_events.pop(action_id, None)
            _browser_action_owners.pop(action_id, None)
            _browser_action_claims.pop(action_id, None)
            _browser_action_mac_chrome.pop(action_id, None)

    @router.post(
        "/sessions/{session_id}/browser/action_claim/{action_id}",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def browser_action_claim(
        request: Request,
        session_id: str,
        action_id: str,
        body: BrowserActionClaimRequest | None = None,
    ) -> dict[str, Any]:
        """
        Atomically claim a parked browser action (one winner per action).

        The request event fans out to every subscribed renderer; an atomic
        ``setdefault`` grants exactly one claim so they don't double-execute.
        Winner gets ``{"claimed": true, "claim_token": <token>}``; everyone
        else ``{"claimed": false}``.

        A ``mac_chrome`` claim is refused, without taking the lease, unless
        ``chrome_browser`` is on, the caller owns the session (no admin bypass),
        still no one else can add input to it, the session's runner marked the
        action eligible, and ``device_id`` is the device the session was bound
        to when the action was issued and still is. A refusal names its
        :class:`MacChromeRefusal` in ``refused``.

        An embedded claim on an eligible, bound action first waits up to
        ``_BROWSER_ACTION_MAC_CHROME_HEAD_START_S`` for the bound device, which
        ends early when that device claims, is refused, or declines with
        ``{"executor": "mac_chrome", "device_id": ..., "decline": true}``
        (answered ``{"claimed": false, "declined": true}``). Other embedded
        claims don't wait.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param action_id: The action to claim, e.g. ``"baction_abc123"``.
        :param body: Which executor claims, ``embedded`` when omitted.
        :returns: ``{"claimed": true, "claim_token": <str>}`` to the winner,
            ``{"claimed": false}`` to losers or for an unknown/expired action,
            plus ``refused`` for a refused ``mac_chrome`` claim or ``declined``
            for a decline.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        claim = body or BrowserActionClaimRequest()
        mac_claim = claim.executor == "mac_chrome"
        ancestry: dict[str, Conversation | None] | None = {} if mac_claim else None
        access = await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            # The owner checks read only the ownership labels; an embedded claim reads as before.
            label_keys=_OWNERSHIP_LABEL_KEYS if mac_claim else None,
            ancestry=ancestry,
        )
        if mac_claim:
            refusal = await mac_chrome_refusal(
                request, user_id, session_id, action_id, claim, access.conversation, ancestry or {}
            )
            if refusal is not None or claim.decline:
                mac_action = _mac_chrome_action(session_id, action_id)
                # The bound device won't take it, so embedded claims needn't wait for it.
                # A non-owner naming that device can't end its head start.
                if (
                    mac_action is not None
                    and claim.device_id == mac_action.bound_device
                    and refusal is not MacChromeRefusal.NOT_OWNER
                ):
                    mac_action.head_start_over.set()
                if refusal is not None:
                    return {"claimed": False, "refused": refusal.value}
                return {"claimed": False, "declined": True}
        else:
            mac_action = _mac_chrome_action(session_id, action_id)
            remaining = (
                mac_action.head_start_ends_at - asyncio.get_running_loop().time()
                if mac_action is not None
                else 0.0
            )
            if mac_action is not None and remaining > 0:
                try:
                    await asyncio.wait_for(mac_action.head_start_over.wait(), remaining)
                except TimeoutError:
                    # A bound desktop that never answers (closed, or a stale binding)
                    # costs every embedded claim the whole head start.
                    _logger.info(
                        "Browser action %s on session %s: the bound desktop didn't claim "
                        "within its head start; embedded claims may take it",
                        action_id,
                        session_id,
                    )
        # Unknown / already-resolved action: nothing to claim. Checked after any
        # await, so a lease is never taken on an action already cleaned up.
        if _browser_action_owners.get(action_id) != session_id:
            return {"claimed": False}
        # Single-winner lease via atomic setdefault: a losing racer sees the
        # winner's token, not its own, and bails.
        claim_token = secrets.token_hex(16)
        existing = _browser_action_claims.setdefault(action_id, claim_token)
        if existing != claim_token:
            return {"claimed": False}
        claimed = _browser_action_claim_events.get(action_id)
        if claimed is not None:
            claimed.set()
        mac_action = _browser_action_mac_chrome.get(action_id)
        if mac_action is not None:
            # Waiting embedded claims now lose at once instead of at the head start's end.
            mac_action.head_start_over.set()
        return {"claimed": True, "claim_token": claim_token}

    def _mac_chrome_action(session_id: str, action_id: str) -> _BrowserMacChromeAction | None:
        if _browser_action_owners.get(action_id) != session_id:
            return None
        return _browser_action_mac_chrome.get(action_id)

    async def mac_chrome_refusal(
        request: Request,
        user_id: str | None,
        session_id: str,
        action_id: str,
        claim: BrowserActionClaimRequest,
        conversation: Conversation | None,
        ancestry: dict[str, Conversation | None],
    ) -> MacChromeRefusal | None:
        """Why this ``mac_chrome`` claim can't take the lease; ``None`` when it may.

        ``None`` too for an unknown or finished action, which the caller answers like
        any claim. The live binding is the last thing read: the checks after it run in
        the same tick as the caller's lease, so an unbind or rebind that finished
        before the read always refuses the old device.

        :param conversation: The session as authorization read it; ``None`` (for admins
            and servers without permissions) reads it here.
        :param ancestry: The parents authorization read, for the owner-private walk.
        """
        refusal = await owner_only_refusal(request, user_id, session_id, conversation, ancestry)
        if refusal is not None:
            return refusal
        live_binding = await read_live_binding(session_id)
        # No await from here to the caller's lease.
        if _browser_action_owners.get(action_id) != session_id:
            return None
        mac_action = _browser_action_mac_chrome.get(action_id)
        if mac_action is None:
            return MacChromeRefusal.NOT_ELIGIBLE
        if mac_action.bound_device is None:
            return MacChromeRefusal.NOT_BOUND
        if claim.device_id != mac_action.bound_device:
            return MacChromeRefusal.WRONG_DEVICE
        # Any unbind or rebind since the action was issued revokes it, even one back to
        # the same device: each bind writes a new generation.
        if live_binding != mac_action.binding:
            return MacChromeRefusal.BINDING_CHANGED
        return None

    async def owner_only_refusal(
        request: Request,
        user_id: str | None,
        session_id: str,
        conversation: Conversation | None,
        ancestry: dict[str, Conversation | None],
    ) -> MacChromeRefusal | None:
        """Why the session's owner's Mac Chrome may not run its actions now, for this caller.

        The checks every ``mac_chrome`` claim and promotion make, against live state: the
        server enables it, the caller owns the session (no admin bypass), and still no one
        else can add input to it.

        :param conversation: The session as authorization read it; ``None`` (for admins
            and servers without permissions) reads it here.
        :param ancestry: The parents authorization read, for the owner-private walk.
        """
        if not mac_chrome_on(request):
            return MacChromeRefusal.TURNED_OFF
        if conversation is None:
            conversation = await asyncio.to_thread(
                conversation_store.get_conversation, session_id, label_keys=_OWNERSHIP_LABEL_KEYS
            )
        if conversation is None:
            return MacChromeRefusal.NOT_OWNER
        # The Mac Chrome is signed in as its owner: one ownership walk refuses editors and
        # admins, and a session others can add input to, or did (rechecked since publish).
        if not await asyncio.to_thread(
            session_takes_only_owner_input,
            session_id,
            user_id,
            multi_user=auth_provider is not None,
            conversation_store=conversation_store,
            permission_store=permission_store,
            conversation_cache={**ancestry, conversation.id: conversation},
        ):
            # Only a refused claim reads the grant again, to tell its claimant why; a
            # non-owner's refusal must not end the bound device's head start.
            owner = await asyncio.to_thread(
                is_session_owner,
                user_id,
                conversation,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
            return MacChromeRefusal.SHARED if owner else MacChromeRefusal.NOT_OWNER
        return None

    async def read_live_binding(session_id: str) -> str | None:
        return (
            await asyncio.to_thread(
                conversation_store.get_labels,
                session_id,
                (CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,),
            )
        ).get(CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY)

    @router.post(
        "/sessions/{session_id}/browser/action_promote/{action_id}",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def browser_action_promote(
        request: Request,
        session_id: str,
        action_id: str,
        body: BrowserActionPromoteRequest,
    ) -> dict[str, Any]:
        """
        Let the session owner's Mac Chrome run an action whose embedded lease they hold.

        For the first action of a session no desktop was bound to when the action was
        issued: a ``mac_chrome`` claim can't take it, since it names the binding the action
        was issued under. The desktop that won the embedded claim asks its owner, binds the
        session to itself, and then promotes that same lease, just before running it.
        Decided here against live state, as a ``mac_chrome`` claim is: the server enables
        it, the caller owns the session and still no one else can add input to it, the
        lease is held with ``claim_token``, the runner marked the action eligible and no
        device was bound when it was issued, and the session is bound to ``device_id`` at
        ``generation`` now. The lease is the same either way: a refusal leaves it to run
        in the embedded browser.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param action_id: The held action, e.g. ``"baction_abc123"``.
        :param body: The lease's token, and the binding the caller made.
        :returns: ``{"promoted": true}``, or ``{"promoted": false, "refused": <reason>}``
            naming a :class:`MacChromeRefusal`.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        ancestry: dict[str, Conversation | None] = {}
        access = await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            label_keys=_OWNERSHIP_LABEL_KEYS,
            ancestry=ancestry,
        )
        refusal = await owner_only_refusal(
            request, user_id, session_id, access.conversation, ancestry
        )
        if refusal is None:
            live_binding = await read_live_binding(session_id)
            # No await from here to the answer, so nothing it checked changes before it.
            refusal = promotion_refusal(session_id, action_id, body, live_binding)
        if refusal is not None:
            _logger.info(
                "Browser action %s on session %s stays embedded: promotion refused (%s)",
                action_id,
                session_id,
                refusal.value,
            )
            return {"promoted": False, "refused": refusal.value}
        mac_action = _browser_action_mac_chrome[action_id]
        mac_action.promoted_device = body.device_id
        return {"promoted": True}

    def promotion_refusal(
        session_id: str,
        action_id: str,
        body: BrowserActionPromoteRequest,
        live_binding: str | None,
    ) -> MacChromeRefusal | None:
        """Why this held action can't be promoted to ``body``'s device; ``None`` when it may."""
        future = _browser_action_registry.get(action_id)
        if _browser_action_owners.get(action_id) != session_id or future is None or future.done():
            return MacChromeRefusal.EXPIRED
        lease = _browser_action_claims.get(action_id)
        if lease is None or not secrets.compare_digest(lease, body.claim_token):
            return MacChromeRefusal.WRONG_TOKEN
        mac_action = _browser_action_mac_chrome.get(action_id)
        if mac_action is None:
            return MacChromeRefusal.NOT_ELIGIBLE
        # A bound action's device takes it with a ``mac_chrome`` claim, under its head start.
        if mac_action.bound_device is not None:
            return MacChromeRefusal.ISSUED_BOUND
        if bound_device_id(live_binding) != body.device_id:
            return (
                MacChromeRefusal.NOT_BOUND
                if live_binding is None
                else MacChromeRefusal.WRONG_DEVICE
            )
        # Any unbind or rebind since the caller's bind, even back to the same device.
        if desktop_binding_generation(live_binding) != body.generation:
            return MacChromeRefusal.BINDING_CHANGED
        return None

    @router.post(
        "/sessions/{session_id}/browser/action_result/{action_id}",
        # Internal embedded-browser flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        response_model=None,
    )
    async def browser_action_result(
        request: Request,
        session_id: str,
        action_id: str,
        body: dict[str, Any],
    ) -> dict[str, bool]:
        """
        Deliver a browser action result, resolving the parked Future.

        Guarded by owner + claim-token: the caller must present the token this
        action was leased under, so a renderer that lost the claim race can't
        resolve the Future with stale work (tokenless/mismatched → 403).

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param action_id: The action being resolved, e.g. ``"baction_abc"``.
        :param body: ``{"result": <dict>, "claim_token": <str>}``.
        :returns: ``{"resolved": true}`` when the Future was set,
            ``{"resolved": false}`` when it was already done/gone.
        :raises OmnigentError: 404 if no session exists; 403 on a missing or
            mismatched claim token or an owner mismatch.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        claim_token = body.get("claim_token")
        expected = _browser_action_claims.get(action_id)
        if not isinstance(claim_token, str) or expected is None or claim_token != expected:
            raise OmnigentError(
                "browser action result requires a matching claim_token",
                code=ErrorCode.FORBIDDEN,
            )
        # Only the session that issued the action may resolve it.
        if _browser_action_owners.get(action_id) != session_id:
            raise OmnigentError(
                "browser action is not owned by this session",
                code=ErrorCode.FORBIDDEN,
            )
        future = _browser_action_registry.get(action_id)
        if future is None or future.done():
            return {"resolved": False}
        result = body.get("result")
        future.set_result(result if isinstance(result, dict) else {"result": result})
        return {"resolved": True}
