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
import json
import logging
import os
import tempfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from omnigent._platform import resolve_cli_binary
from omnigent.inner._subprocess_lifecycle import terminate_subprocess
from omnigent.inner.codex_executor import (
    CodexElicitationHandler,
    CodexExecutor,
    _codex_home_config_source_from_env,
    _CodexAppServerSession,
    _populate_codex_home_config,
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
    return _parse_admin_policy(response)


def _parse_admin_policy(response: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """The allowed values per thread/start key in a ``configRequirements/read`` reply.

    A key the policy doesn't bound, or a reply without requirements, is absent.
    """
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


def _disallowed_by_admin_policy(
    settings: Mapping[str, str], allowed: Mapping[str, frozenset[str]]
) -> list[str]:
    """The thread/start keys of ``settings`` whose value Genie's admin policy disallows."""
    return [
        key
        for key, value in settings.items()
        if (values := allowed.get(key)) is not None and value not in values
    ]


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
    for key in _disallowed_by_admin_policy(settings, allowed):
        value = settings[key]
        if key == "sandbox":
            rank = _SANDBOX_RANK.get(value, 0)
            narrower = [m for m in allowed[key] if _SANDBOX_RANK.get(m, rank) < rank]
            widest = max(narrower, key=_SANDBOX_RANK.__getitem__, default="read-only")
            logger.warning(
                "genie: the admin policy doesn't allow sandbox %r; using %r", value, widest
            )
            permitted[key] = widest
        else:
            logger.warning(
                "genie: the admin policy doesn't allow %s %r; leaving it to Genie", key, value
            )
            permitted[key] = None
    return permitted


# Why the New Chat picker greys out a mode: the first of its settings the policy disallows.
_FORBIDDEN_MODE_REASONS = {
    ("sandbox", "danger-full-access"): "Your Genie admin policy doesn't allow full access",
    ("sandbox", "workspace-write"): "Your Genie admin policy doesn't allow edits in the workspace",
    ("approvalPolicy", "never"): "Your Genie admin policy requires approvals",
    ("approvalPolicy", "on-request"): "Your Genie admin policy doesn't allow asking on request",
    ("approvalsReviewer", "auto_review"): "Your Genie admin policy doesn't allow Genie's reviewer",
    ("approvalsReviewer", "user"): "Your Genie admin policy requires Genie's reviewer",
}


def genie_forbidden_permission_modes(allowed: Mapping[str, frozenset[str]]) -> dict[str, str]:
    """The Genie permission modes an admin policy forbids, each with a short reason.

    A mode is forbidden when the policy disallows any of its thread/start settings, the
    same rule :func:`_within_admin_policy` narrows a session's mode by at thread start.

    :param allowed: What the policy allows per thread/start key, as
        :func:`_parse_admin_policy` reads it, e.g. ``{"sandbox": frozenset({"read-only"})}``.
    :returns: Mode id to reason, e.g. ``{"full-access": "Your Genie admin policy ..."}``.
    """
    forbidden: dict[str, str] = {}
    for mode, settings in _GENIE_THREAD_START_SETTINGS.items():
        disallowed = _disallowed_by_admin_policy(settings, allowed)
        if disallowed:
            key = disallowed[0]
            forbidden[mode] = _FORBIDDEN_MODE_REASONS.get(
                (key, settings[key]), "Your Genie admin policy doesn't allow this mode"
            )
    return forbidden


_POLICY_PROBE_TIMEOUT_S = 10.0
_POLICY_PROBE_LINE_LIMIT = 4 * 1024 * 1024


async def probe_genie_forbidden_permission_modes(
    *, timeout_s: float = _POLICY_PROBE_TIMEOUT_S
) -> dict[str, str] | None:
    """Ask this machine's ``genie app-server`` which permission modes its admin policy forbids.

    Runs ``genie app-server`` over stdio in a private ``GENIE_HOME`` seeded from the user's
    (so a provider-scoped policy applies), reads ``configRequirements/read`` and removes the
    home. Starts no thread and no model call.

    :param timeout_s: Seconds for the whole probe, e.g. ``10.0``.
    :returns: Forbidden mode to reason (see :func:`genie_forbidden_permission_modes`), or
        ``None`` when the policy couldn't be read: no ``genie``, a failed start, an error
        reply or a timeout.
    """
    genie = _find_genie_cli()
    if genie is None:
        return None
    try:
        with tempfile.TemporaryDirectory(
            prefix="omnigent-genie-policy-", ignore_cleanup_errors=True
        ) as home:
            await asyncio.to_thread(_seed_policy_probe_home, Path(home))
            response = await asyncio.wait_for(
                _read_genie_requirements(genie, Path(home)), timeout=timeout_s
            )
    except Exception as exc:  # noqa: BLE001 — an unread policy greys out nothing
        logger.warning("genie: the admin policy probe failed (%s)", str(exc)[:200] or type(exc))
        return None
    if response is None or "error" in response:
        return None
    return genie_forbidden_permission_modes(_parse_admin_policy(response))


def _seed_policy_probe_home(home: Path) -> None:
    """Copy the provider config (and its credentials) the executor's private home gets."""
    source = _codex_home_config_source_from_env(GENIE_HOME_ENV_VAR, GENIE_HOME_DIR_NAME)
    _populate_codex_home_config(home, source, minimal_config=True, keep_model_selection=True)


async def _read_genie_requirements(genie: str, home: Path) -> dict[str, Any] | None:
    """Initialize ``genie app-server`` in ``home`` and return its ``configRequirements/read``."""
    proc = await asyncio.create_subprocess_exec(
        genie,
        "app-server",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=str(home),
        env={**os.environ, GENIE_HOME_ENV_VAR: str(home)},
        limit=_POLICY_PROBE_LINE_LIMIT,
        start_new_session=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        stdin, stdout = proc.stdin, proc.stdout

        async def call(request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            await _send_line(stdin, {"id": request_id, "method": method, "params": params})
            while True:
                line = await stdout.readline()
                if not line:
                    raise RuntimeError(f"genie app-server exited before answering {method}")
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    # Notifications and server requests are skipped; only our answer counts.
                    if (
                        isinstance(message, dict)
                        and message.get("id") == request_id
                        and ("result" in message or "error" in message)
                    ):
                        return message

        initialized = await call(
            1,
            "initialize",
            {
                "clientInfo": {"name": "omnigent-genie-policy-probe", "version": "0.1"},
                # The policy's approval lists are experimental fields in Genie's protocol.
                "capabilities": {"experimentalApi": True},
            },
        )
        if "error" in initialized:
            return initialized
        await _send_line(stdin, {"method": "initialized"})
        return await call(2, "configRequirements/read", {})
    finally:
        await terminate_subprocess(
            proc, terminate_timeout=2.0, kill_timeout=1.0, label="genie policy probe"
        )


async def _send_line(stdin: asyncio.StreamWriter, message: dict[str, Any]) -> None:
    stdin.write(json.dumps(message).encode() + b"\n")
    await stdin.drain()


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
        policy disallows the reviewer; in an unattended (automation) session nobody would
        answer, so it refuses instead (``never``), as ``genie exec`` does. What Genie's
        admin policy disallows is narrowed or left to Genie (:func:`_within_admin_policy`).
        """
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
            if permitted.get("approvalPolicy") == "on-request" and (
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
        else:
            logger.warning("genie: %s; approvals go to the user", why)
            settings["approvalsReviewer"] = "user"

    def _app_server_elicitation_handler(self) -> CodexElicitationHandler | None:
        return self._relay_approval

    async def _relay_approval(
        self, elicitation_id: str, params: ElicitationRequestParams
    ) -> ElicitationResult:
        """Show one genie approval request in the web UI; decline when no UI is attached."""
        handler = self._form_elicitation_handler
        if handler is None:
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
