"""Executor for the ``genie`` harness, the Databricks Genie Code CLI.

Genie Code CLI (``genie``) serves the same app-server JSON-RPC protocol as the
codex CLI, so :class:`~omnigent.inner.codex_executor.CodexExecutor` drives it.
Genie owns its workspace, credential, and model: ``genie`` onboarding writes a
Databricks provider into ``~/.genie/config.toml``, and its model catalog picks
the model, which is what Genie Code usage is billed against. This subclass
keeps Omnigent out of those choices:

1. **Binary**: run ``genie`` (``OMNIGENT_GENIE_PATH``), not ``codex``.
2. **Home**: ``GENIE_HOME`` / ``~/.genie``, not ``CODEX_HOME`` / ``~/.codex``.
   The per-session private home copies the user's ``config.toml``, so genie
   uses the provider and profile that onboarding wrote.
3. **No ``-c``**: genie denies ``-c`` and every ``app-server`` flag, so the
   few remaining overrides are written into the private ``config.toml``.
4. **No model or provider**: no gateway, provider, or model override is set,
   and a per-turn model pick is dropped, so genie runs its own default.
5. **Approvals**: the session's permission mode sets genie's sandbox and
   approval policy at ``thread/start``, within what genie's admin policy
   (``requirements.toml``) allows. Genie's approval requests (and those an admin
   policy forces) are shown as Genie approval cards in the web UI.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
from collections.abc import AsyncIterator, Mapping
from typing import Any

from omnigent._platform import resolve_cli_binary
from omnigent.inner.codex_executor import (
    CodexElicitationHandler,
    CodexExecutor,
    _CodexAppServerSession,
)
from omnigent.inner.executor import ExecutorConfig, ExecutorEvent, Message, ToolSpec
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

logger = logging.getLogger(__name__)

# Env override for an explicit genie binary, mirroring codex's
# ``OMNIGENT_CODEX_PATH``. Set this when genie lives on a PATH the host daemon
# doesn't inherit.
_GENIE_PATH_ENV = "OMNIGENT_GENIE_PATH"

# Genie's ``thread/start`` sandbox and approval params per mode, the same as codex-native's
# args for the mode. Hard-coded so a missing preset can't start a mode on the wrong settings.
_GENIE_THREAD_START_SETTINGS: dict[str, dict[str, str]] = {
    "ask-for-approval": {
        "sandbox": "workspace-write",
        "approvalPolicy": "on-request",
        "approvalsReviewer": "user",
    },
    "approve-for-me": {
        "sandbox": "workspace-write",
        "approvalPolicy": "on-request",
        "approvalsReviewer": "auto_review",
    },
    "full-access": {"sandbox": "danger-full-access", "approvalPolicy": "never"},
}

# The agent's own sandbox policies that Omnigent runs uncontained. An approved escalation
# would leave one of these, so a mode under one asks nothing.
_UNCONTAINED_POLICY_SANDBOXES = frozenset({"read-only", "workspace-write"})

# Provenance stamps: Codex's approval requests are relayed under Genie's own names.
_CODEX_POLICY_PREFIX = "codex_native_"
_GENIE_POLICY_PREFIX = "genie_native_"

GENIE_HOME_ENV_VAR = "GENIE_HOME"
GENIE_HOME_DIR_NAME = ".genie"

# CodexExecutor arguments that choose a model, provider, or credential.
_GENIE_OWNED_SETTINGS: dict[str, Any] = {
    "model": None,
    "gateway": False,
    "brokered_gateway": False,
    "databricks_profile": None,
    "model_provider_override": None,
    "gateway_host": None,
    "base_url_override": None,
    "gateway_auth_command": None,
    "gateway_auth_refresh_interval_ms": None,
    "signer_launch_config": None,
}

# Non-secret selectors genie's onboarded ``databricks auth token`` command needs
# to read the same CLI config and token store that onboarding used.
_GENIE_AUTH_SELECTOR_ENV = ("DATABRICKS_CONFIG_FILE", "DATABRICKS_AUTH_STORAGE")


def _find_genie_cli() -> str | None:
    """Resolve the ``genie`` CLI binary (override → ``PATH`` → global dirs)."""
    return resolve_cli_binary("genie", env_var=_GENIE_PATH_ENV)


_AUTO_REVIEW_CHECK_TIMEOUT_S = 10.0


_SANDBOX_RANK = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}


def _narrower_sandbox(mode_sandbox: str, policy_sandbox: str) -> str:
    """The stricter of a mode's sandbox and the agent's own sandbox policy."""
    if _SANDBOX_RANK.get(policy_sandbox, 0) < _SANDBOX_RANK.get(mode_sandbox, 0):
        return policy_sandbox
    return mode_sandbox


async def _check_auto_review(session: _CodexAppServerSession) -> bool:
    """Whether the access workspace serves Genie's reviewer model.

    Reads ``autoReviewAvailable`` from ``account/databricks/runStartupCheck``. A timeout or
    an error means unavailable.
    """
    try:
        response = await asyncio.wait_for(
            session._request("account/databricks/runStartupCheck", {}),
            timeout=_AUTO_REVIEW_CHECK_TIMEOUT_S,
        )
    except (TimeoutError, RuntimeError, OSError) as exc:
        logger.warning(
            "genie: runStartupCheck failed (%s); treating auto-review as unavailable",
            str(exc)[:200],
        )
        return False
    result = response.get("result")
    return isinstance(result, dict) and result.get("autoReviewAvailable") is True


def _auto_review_check(session: _CodexAppServerSession) -> asyncio.Task[bool]:
    """The app server's reviewer check, started once and shared by its threads."""
    if session.auto_review_check is None:
        session.auto_review_check = asyncio.ensure_future(_check_auto_review(session))
    return session.auto_review_check


async def _auto_review_available(session: _CodexAppServerSession) -> bool:
    """Wait for the reviewer check; any outcome other than an answer means unavailable."""
    check = _auto_review_check(session)
    try:
        # Shielded: one waiter's cancellation leaves the check for the next thread.
        return await asyncio.shield(check)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        # Only a check its app server cancelled means unavailable; a cancelled waiter unwinds.
        if not check.cancelled() or (current is not None and current.cancelling()):
            raise
        return False
    except Exception:
        logger.warning("genie: the auto-review check failed", exc_info=True)
        return False


def _drop_auto_review_check(session: _CodexAppServerSession) -> None:
    """Forget the reviewer check when its app server closes, cancelling it if pending."""
    check, session.auto_review_check = session.auto_review_check, None
    if check is not None and not check.done():
        # close() can run off the check's loop; Task.cancel isn't thread-safe.
        with contextlib.suppress(RuntimeError):
            check.get_loop().call_soon_threadsafe(check.cancel)


_ADMIN_POLICY_READ_TIMEOUT_S = 10.0

# thread/start keys, and the configRequirements/read lists that bound them.
_ADMIN_POLICY_FIELDS = {
    "sandbox": "allowedSandboxModes",
    "approvalPolicy": "allowedApprovalPolicies",
    "approvalsReviewer": "allowedApprovalsReviewers",
}


async def _admin_policy(session: _CodexAppServerSession) -> dict[str, frozenset[str]]:
    """What Genie's admin policy (``requirements.toml``) allows, per thread/start key.

    Reads ``configRequirements/read``. A key the policy doesn't bound, or a failed read,
    is absent.
    """
    try:
        response = await asyncio.wait_for(
            session._request("configRequirements/read", {}),
            timeout=_ADMIN_POLICY_READ_TIMEOUT_S,
        )
    except (TimeoutError, RuntimeError, OSError) as exc:
        logger.warning(
            "genie: configRequirements/read failed (%s); sending the mode as is", str(exc)[:200]
        )
        return {}
    except Exception:
        logger.warning(
            "genie: configRequirements/read failed; sending the mode as is", exc_info=True
        )
        return {}
    result = response.get("result")
    requirements = result.get("requirements") if isinstance(result, dict) else None
    if not isinstance(requirements, dict):
        return {}
    allowed: dict[str, frozenset[str]] = {}
    for key, field in _ADMIN_POLICY_FIELDS.items():
        values = requirements.get(field)
        if isinstance(values, list):
            allowed[key] = frozenset(v for v in values if isinstance(v, str))
    return allowed


def _within_admin_policy(
    settings: Mapping[str, str], allowed: Mapping[str, frozenset[str]]
) -> dict[str, str | None]:
    """``settings`` with what Genie's admin policy disallows replaced or left to Genie.

    A disallowed sandbox becomes the widest allowed one narrower than it: Genie's own
    fallback is read-only, and Genie refuses to start ``never`` with that fallback. A
    disallowed approval policy or reviewer becomes ``None`` (unset in thread/start), so
    Genie's own setting applies.
    """
    permitted: dict[str, str | None] = dict(settings)
    sandboxes = allowed.get("sandbox")
    sandbox = settings.get("sandbox")
    if sandboxes is not None and sandbox is not None and sandbox not in sandboxes:
        rank = _SANDBOX_RANK.get(sandbox, 0)
        narrower = [m for m in sandboxes if _SANDBOX_RANK.get(m, rank) < rank]
        widest = max(narrower, key=_SANDBOX_RANK.__getitem__, default="read-only")
        logger.warning(
            "genie: the admin policy doesn't allow sandbox %r; using %r", sandbox, widest
        )
        permitted["sandbox"] = widest
    for key in ("approvalPolicy", "approvalsReviewer"):
        values = allowed.get(key)
        value = settings.get(key)
        if values is not None and value is not None and value not in values:
            logger.warning(
                "genie: the admin policy doesn't allow %s %r; leaving it to Genie", key, value
            )
            permitted[key] = None
    return permitted


def _genie_provenance(params: ElicitationRequestParams) -> ElicitationRequestParams:
    """A relayed Codex request, named as Genie's: its prompt text and its provenance stamp."""
    updates: dict[str, str] = {}
    if params.message.startswith("Codex "):
        updates["message"] = "Genie " + params.message.removeprefix("Codex ")
    if params.policy_name is not None and params.policy_name.startswith(_CODEX_POLICY_PREFIX):
        updates["policy_name"] = _GENIE_POLICY_PREFIX + params.policy_name.removeprefix(
            _CODEX_POLICY_PREFIX
        )
    return params.model_copy(update=updates) if updates else params


class GenieExecutor(CodexExecutor):
    """Drive the Genie Code CLI's ``app-server`` with genie's own configuration.

    Runs ``genie`` with a private ``GENIE_HOME`` seeded from the user's
    ``~/.genie``, and never sets a model, provider, or credential.
    """

    def __init__(self, *, permission_mode: str, unattended: bool = False, **kwargs: Any) -> None:
        """
        :param permission_mode: The session's mode, e.g. ``"ask-for-approval"``.
        :param unattended: Whether the session is an automation's, which nobody watches,
            so an approval it can't have reviewed is refused rather than asked.
        """
        # Forced, not defaulted: a caller cannot pick genie's model or provider,
        # or hand the private home to it under codex's env var.
        kwargs.update(_GENIE_OWNED_SETTINGS)
        kwargs["home_env_var"] = GENIE_HOME_ENV_VAR
        kwargs["home_dir_name"] = GENIE_HOME_DIR_NAME
        kwargs["cli_owns_config"] = True
        super().__init__(**kwargs)
        for name in _GENIE_AUTH_SELECTOR_ENV:
            if value := os.environ.get(name):
                self._env[name] = value
        # Installed by ExecutorAdapter; forwards an approval card to the web UI.
        self._form_elicitation_handler: CodexElicitationHandler | None = None
        if permission_mode not in _GENIE_THREAD_START_SETTINGS:
            raise ValueError(
                f"unknown genie permission mode {permission_mode!r}; "
                f"use one of {', '.join(map(repr, _GENIE_THREAD_START_SETTINGS))}"
            )
        self._permission_settings = dict(_GENIE_THREAD_START_SETTINGS[permission_mode])
        self._unattended = unattended
        # Set at each thread start: an unattended Approve for me with no reviewer declines
        # every approval Genie asks for, since nobody would answer it.
        self._declines_approvals = False

    async def _ensure_app_session(self, *args: Any, **kwargs: Any) -> Any:
        app_session = await super()._ensure_app_session(*args, **kwargs)
        self._prepare_app_session(app_session)
        return app_session

    def _prepare_app_session(self, session: _CodexAppServerSession) -> None:
        session.thread_start_settings = self._thread_start_permissions
        session.on_close = _drop_auto_review_check

    async def _thread_start_permissions(
        self, session: _CodexAppServerSession
    ) -> dict[str, str | None]:
        """Sandbox and approval params for this session's ``thread/start``.

        Under the agent's own read-only or workspace-write policy, an approved escalation
        would leave the sandbox, so the mode asks nothing. Under Omnigent's outer sandbox
        the inner sandbox can't run, so the sandbox is ``danger-full-access`` and "on
        request" becomes ``untrusted``, which still asks for every command. "Approve for
        me" falls back to the user when Genie's reviewer model isn't served or the admin
        policy disallows the reviewer. In an unattended (automation) session nobody would
        answer, so it refuses instead, as ``genie exec`` does: ``never`` where the sandbox
        enforces it, and otherwise every approval Genie asks for is declined. What Genie's
        admin policy disallows is narrowed or left to Genie (:func:`_within_admin_policy`).

        :raises RuntimeError: When a mode that asks runs under Omnigent's sandbox with full
            access and the admin policy forbids ``untrusted``, so commands would go unreviewed.
        """
        self._declines_approvals = False
        settings = dict(self._permission_settings)
        policy_sandbox = session.policy_sandbox
        if policy_sandbox is not None and policy_sandbox in _UNCONTAINED_POLICY_SANDBOXES:
            settings["sandbox"] = _narrower_sandbox(settings["sandbox"], policy_sandbox)
            settings["approvalPolicy"] = "never"
            settings.pop("approvalsReviewer", None)
        if settings.get("approvalsReviewer") == "auto_review" and not await _auto_review_available(
            session
        ):
            self._no_reviewer(settings, "auto-review is unavailable")
        allowed = await _admin_policy(session)
        reviewers = allowed.get("approvalsReviewer")
        if (
            self._unattended
            and settings.get("approvalsReviewer") == "auto_review"
            and reviewers is not None
            and "auto_review" not in reviewers
        ):
            self._no_reviewer(settings, "the admin policy disallows the reviewer")
        permitted = _within_admin_policy(settings, allowed)
        if session._containment_confirmed:
            # Unless the admin policy forbids them: Genie refuses a thread/start that asks
            # for a value its policy disallows, so the policy's choice stands.
            sandboxes = allowed.get("sandbox")
            if sandboxes is None or "danger-full-access" in sandboxes:
                permitted["sandbox"] = "danger-full-access"
            policies = allowed.get("approvalPolicy")
            asks = (
                self._declines_approvals or self._permission_settings["approvalPolicy"] != "never"
            )
            if permitted["sandbox"] == "danger-full-access" and asks:
                # With no inner sandbox, only untrusted asks before each command: on-request
                # or the policy's own default would run them unreviewed. The relay declines
                # what nobody can review.
                if policies is not None and "untrusted" not in policies:
                    raise RuntimeError(
                        "Genie can't ask before commands under Omnigent's sandbox: the admin "
                        "policy doesn't allow the untrusted approval policy"
                    )
                permitted["approvalPolicy"] = "untrusted"
            elif permitted.get("approvalPolicy") == "on-request" and (
                policies is None or "untrusted" in policies
            ):
                permitted["approvalPolicy"] = "untrusted"
        return permitted

    def _no_reviewer(self, settings: dict[str, str], why: str) -> None:
        """Send "Approve for me" approvals to the user, or refuse them when nobody watches."""
        if self._unattended:
            logger.warning("genie: %s in an unattended session; approvals are refused", why)
            settings["approvalPolicy"] = "never"
            settings.pop("approvalsReviewer", None)
            # Containment or the admin policy can rule out never; then Genie asks and the
            # relay declines.
            self._declines_approvals = True
        else:
            logger.warning("genie: %s; approvals go to the user", why)
            settings["approvalsReviewer"] = "user"

    def _app_server_elicitation_handler(self) -> CodexElicitationHandler | None:
        return self._relay_approval

    async def _relay_approval(
        self, elicitation_id: str, params: ElicitationRequestParams
    ) -> ElicitationResult:
        """Show one genie approval request in the web UI; decline when nobody can answer it."""
        handler = self._form_elicitation_handler
        if handler is None:
            return ElicitationResult(action="decline")
        if self._declines_approvals:
            logger.info("genie: declined an approval in an unattended session with no reviewer")
            return ElicitationResult(action="decline")
        return await handler(elicitation_id, _genie_provenance(params))

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Run a turn on genie's configured model, ignoring a per-turn model pick."""
        config = dataclasses.replace(config or ExecutorConfig(), model=None)
        async for event in super().run_turn(messages, tools, system_prompt, config):
            yield event

    def _find_cli(self) -> str | None:
        return _find_genie_cli()

    def _cli_missing_message(self) -> str:
        return (
            "GenieExecutor requires the 'genie' CLI on PATH. If genie is "
            "installed on a PATH the host daemon didn't inherit, set "
            f"{_GENIE_PATH_ENV}=/path/to/genie."
        )
