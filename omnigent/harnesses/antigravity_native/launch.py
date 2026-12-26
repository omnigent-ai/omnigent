"""Launch-config helpers for native Antigravity (agy) TUI sessions.

This module assembles the ``agy`` command-line arguments and environment
overrides needed to start or resume a native agy session.  It contains only
argument builders and setup credential resolution.

Key design points:

* **Authentication** — an Omnigent Gemini provider selects the API key and
  endpoint together. Otherwise agy inherits the user's existing login.

* **Per-session identity is discovered, not assigned** — agy mints its own UUID
  conversation and ignores the ``ANTIGRAVITY_CONVERSATION_ID`` env var
  (verified empirically; see ``docs/claude/antigravity-spike-findings.md``). A
  fresh session therefore sets nothing for identity; the forwarder discovers
  agy's real id from the newest ``brain/<uuid>`` dir and persists it. A resume
  passes ``--conversation <id>`` with that discovered id on the command line.

* **Workspace = the agy process cwd** — agy runs its tools in its own working
  directory (verified empirically: a tmux-launched agy with ``cwd`` set to a
  project dir ran ``run_command`` with that ``Cwd``, never the default
  ``scratch`` dir). The launcher pins the terminal cwd to the session working
  directory, so no ``--add-dir`` flag is required.

* **No usable env knobs** — agy also ignores ``ANTIGRAVITY_SIDECAR_WEB_PORT``
  (it binds its own ephemeral ports) and ``ANTIGRAVITY_EXECUTABLE_DATA_DIR``
  (its conversation store stays under the default ``~/.gemini/antigravity-cli``)
  for the host process; both are sidecar-plugin-scoped no-ops. So
  :func:`build_agy_launch` emits no env overrides for a fresh session.

* **Auth is inherited** — current agy releases accept either their persisted
  Google OAuth login or ``GEMINI_API_KEY``. The isolated settings prepared by
  the bridge select the Gemini provider when the key is present.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.onboarding.gemini_auth import gemini_auth_has_credential
from omnigent.onboarding.gemini_gateway import GEMINI_BASE_URL_ENV

_logger = logging.getLogger(__name__)

# agy's coarse permission control. agy honors exactly one pre-emptive flag,
# ``--dangerously-skip-permissions`` ("Auto-approve all tool permission requests
# without prompting"); without it agy defaults to ``toolPermission=request-review``
# and prompts in the TUI for each tool. This is the ONLY pre-emptive control agy
# exposes — its ``hooks.json`` PreToolUse hook does not fire on tool execution in
# 1.0.8 (verified; see docs/claude/antigravity-native-governance-design.md §2.3),
# so there is no per-tool / web-routed gate. Omnigent therefore maps its
# ``permission_mode`` onto this single flag.
_SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
# Omnigent permission mode that maps to agy's all-or-nothing bypass.
_BYPASS_PERMISSION_MODE = "bypassPermissions"
# Fallback binary path when ``agy`` is not on PATH.
_AGY_FALLBACK_PATH = Path.home() / ".local" / "bin" / "agy"
# Install instructions surfaced in the RuntimeError when agy is missing.
_AGY_INSTALL_HINT = (
    "Install agy via the Antigravity installer script:\n"
    "  curl -fsSL https://antigravity.google/cli/install.sh | bash\n"
    "Then restart your shell so ~/.local/bin is on PATH."
)


# agy takes its local RPC token only as ``--csrf_token`` on its command line, which
# another local account can read from /proc unless /proc is mounted with hidepid.
# Set this to 1 to refuse to launch agy on such a host, or on one whose /proc state
# can't be verified; unset, a known exposure proceeds and is logged.
REQUIRE_HIDEPID_ENV_VAR = "OMNIGENT_ANTIGRAVITY_REQUIRE_HIDEPID"
# hidepid values that hide other users' /proc/<pid>/cmdline (proc(5)).
_HIDEPID_PROTECTED_VALUES = frozenset({"1", "2", "4", "noaccess", "invisible", "ptraceable"})
_PROC_MOUNTINFO = Path("/proc/self/mountinfo")
_PROC_ROOT = Path("/proc")


def _proc_mount_options(mountinfo: Path | None = None) -> dict[str, str] | None:
    """
    Mount options of the /proc mount in ``mountinfo``, the least protective if stacked.

    :param mountinfo: The mountinfo file to read; ``None`` reads this process's.
    :returns: The options, e.g. ``{"hidepid": "invisible", "gid": "0"}``, or ``None``
        when the file can't be read or lists no /proc mount.
    """
    try:
        # Mount paths are not guaranteed to be UTF-8, and a decode error here would
        # break every launch, so undecodable bytes are carried through unchanged.
        text = (mountinfo or _PROC_MOUNTINFO).read_text(errors="surrogateescape")
    except OSError:
        return None
    records: list[dict[str, str]] = []
    for line in text.splitlines():
        mount_fields, separator, fs_fields = line.partition(" - ")
        mount_parts = mount_fields.split()
        fs_parts = fs_fields.split()
        if not separator or len(mount_parts) < 5 or len(fs_parts) < 3:
            continue
        if mount_parts[4] != "/proc" or fs_parts[0] != "proc":
            continue
        options: dict[str, str] = {}
        for option in fs_parts[2].split(","):
            if option:
                key, _, value = option.partition("=")
                options[key] = value
        records.append(options)
    # Stacked /proc mounts don't say which one path lookup sees, so the least
    # protective of them is reported.
    for options in records:
        if not _options_hide_other_users_cmdlines(options):
            return options
    return records[0] if records else None


def _options_hide_other_users_cmdlines(options: dict[str, str]) -> bool:
    """Whether one /proc mount's options hide other users' command lines."""
    # Members of a non-root gid= group read other users' cmdlines as though hidepid
    # were off, so hidepid alone does not hide the token from them.
    if options.get("gid", "0") != "0":
        return False
    return options.get("hidepid", "0") in _HIDEPID_PROTECTED_VALUES


def proc_hides_other_users_cmdlines(mountinfo: Path | None = None) -> bool | None:
    """
    Whether /proc hides other users' process command lines on this Linux host.

    :param mountinfo: The mountinfo file to read, e.g. ``Path("/proc/self/mountinfo")``;
        ``None`` reads this process's.
    :returns: ``True`` when the /proc mount sets a protecting ``hidepid`` and no
        non-root ``gid`` group, ``False`` when it does not, ``None`` when it can't be
        told (no /proc mount listed or the file can't be read).
    """
    options = _proc_mount_options(mountinfo)
    if options is None:
        return None
    return _options_hide_other_users_cmdlines(options)


def _current_uid() -> int:
    return os.getuid()


def _other_users_cmdline_readable() -> bool:
    """
    Whether this user can read the command line of a process owned by another account.

    Used when the /proc mount can't be checked: if another account's cmdline is readable
    here, hidepid is not hiding it from us, so it is not hiding agy's token from them
    either. Unreadable cmdlines (hidden, or the process is gone) count as protected.
    """
    uid = _current_uid()
    try:
        pids = [entry for entry in os.listdir(_PROC_ROOT) if entry.isdigit()]
    except OSError:
        return False
    for pid in pids:
        cmdline = _PROC_ROOT / pid / "cmdline"
        try:
            if cmdline.stat().st_uid == uid:
                continue
            cmdline.read_bytes()
        except OSError:
            continue
        return True
    return False


# Why other local accounts can read agy's token, keyed by the refusal message's cause.
_EXPOSED_GID = "gid"
_EXPOSED_NO_HIDEPID = "no_hidepid"
_EXPOSED_PROBE = "probe"
_EXPOSURE_MESSAGES = {
    _EXPOSED_GID: (
        "Remove gid= from the /proc mount, which lets that group read other accounts' command "
        f"lines. Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a host-daemon restart."
    ),
    _EXPOSED_NO_HIDEPID: (
        "Mount /proc with hidepid=invisible: it is mounted without hidepid, so other accounts "
        f"can read agy's token. Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a "
        "host-daemon restart."
    ),
    _EXPOSED_PROBE: (
        "Mount /proc with hidepid=invisible: other accounts' command lines are readable here. "
        f"Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a host-daemon restart."
    ),
}


def _token_exposure() -> str | None:
    """
    The reason other local accounts can read agy's token, or ``None`` when /proc hides it.

    :returns: A key of :data:`_EXPOSURE_MESSAGES`, or ``None``.
    """
    options = _proc_mount_options()
    if options is None:
        return _EXPOSED_PROBE if _other_users_cmdline_readable() else None
    if options.get("gid", "0") != "0":
        return _EXPOSED_GID
    if options.get("hidepid", "0") not in _HIDEPID_PROTECTED_VALUES:
        return _EXPOSED_NO_HIDEPID
    return None


# Title of the failure the runner reports for this refusal. The CLI matches it, together
# with the bound runner's id, to stop waiting for the runner instead of launching locally.
ARGV_TOKEN_REFUSAL_TITLE = "Antigravity can't start on this host"


class ArgvTokenExposureRefused(OmnigentError):
    """The refusal :func:`check_argv_token_exposure` raises when the switch is on."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.HARNESS_NOT_CONFIGURED)


def check_argv_token_exposure() -> None:
    """
    Refuse, or log, an agy launch whose RPC token other local accounts can read.

    agy accepts its RPC token only on its command line, so on a Linux host whose /proc
    lets other accounts read command lines, any of them can read it and drive the
    session. With :data:`REQUIRE_HIDEPID_ENV_VAR` set the launch is refused on such a
    host; otherwise it proceeds with a warning. A host whose /proc can't be checked is
    refused only when another account's command line is readable there. Other platforms
    are not checked.

    :raises ArgvTokenExposureRefused: When the token may be exposed and the refusal is on.
    """
    if not sys.platform.startswith("linux"):
        return
    cause = _token_exposure()
    if cause is None:
        return
    if os.environ.get(REQUIRE_HIDEPID_ENV_VAR, "").strip().lower() in ("1", "true", "yes"):
        raise ArgvTokenExposureRefused(_EXPOSURE_MESSAGES[cause])
    _logger.warning(
        "Starting agy with its session token on the command line, where other local accounts "
        "on this host can read it (%s). Set %s=1 to refuse.",
        cause,
        REQUIRE_HIDEPID_ENV_VAR,
    )


def agy_binary_path() -> str:
    """Return the absolute path to the ``agy`` CLI executable.

    Searches PATH first via :func:`shutil.which`, then falls back to
    ``~/.local/bin/agy`` (the installer's default location).

    :returns: Absolute path string for the agy executable, e.g.
        ``"/home/user/.local/bin/agy"``.
    :raises RuntimeError: When agy is not found on PATH and
        ``~/.local/bin/agy`` does not exist.  The error message includes
        the curl installer command.
    """
    on_path = shutil.which("agy")
    if on_path is not None:
        return on_path
    if _AGY_FALLBACK_PATH.is_file():
        return str(_AGY_FALLBACK_PATH)
    raise RuntimeError(
        f"agy CLI not found on PATH and not at {_AGY_FALLBACK_PATH}.\n{_AGY_INSTALL_HINT}"
    )


@dataclass(frozen=True)
class NativeAntigravityLaunch:
    """How a native Antigravity (agy) session should be launched.

    :param auth_mode: "api-key" for a resolved Gemini credential, otherwise
        "subscription" to let agy use its existing login.
    :param model: Optional model label to pass to agy via ``--model``, e.g.
        ``"gemini-2.5-pro"``.  ``None`` lets agy use its own default.
    :param extra_env: Additional environment variables to inject into the
        agy process, beyond those set by :func:`build_agy_launch`.  Empty
        by default.
    """

    auth_mode: str
    model: str | None
    extra_env: dict[str, str] = field(default_factory=dict, repr=False)


def resolve_native_antigravity_launch(
    *,
    model: str | None = None,
) -> NativeAntigravityLaunch:
    """Resolve setup credentials and a model override for native agy.

    Configured Gemini providers take precedence over legacy keys and ambient
    credentials. With no API key, agy retains its existing OAuth/ADC behavior.
    """
    from omnigent.harnesses.antigravity_native.credentials import resolve_antigravity_credentials

    try:
        credentials = resolve_antigravity_credentials()
    except OmnigentError as exc:
        if exc.code != ErrorCode.INVALID_INPUT:
            raise
        raise OmnigentError(
            exc.message + " Run omni setup on the host to repair the Gemini configuration.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        ) from None
    if credentials is not None:
        return NativeAntigravityLaunch(
            auth_mode="api-key",
            model=model if model is not None else credentials.model,
            extra_env=credentials.environment(),
        )
    if not gemini_auth_has_credential():
        _logger.warning(
            "No agy credential found (checked GEMINI_API_KEY, ~/.gemini/oauth_creds.json "
            "and ~/.gemini/antigravity-cli/antigravity-oauth-token, plus "
            "`agy models` for an OS keyring login); "
            "agy will prompt for login on first run."
        )
    return NativeAntigravityLaunch(auth_mode="subscription", model=model)


def agy_native_env_unset(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Env var names to strip from an agy child environment.

    An ambient ``GEMINI_API_KEY`` exported for other tooling would preempt the
    seeded OAuth login inside agy — pinning the session to that key's
    project quota — so the launch env drops it (and its companion
    ``GOOGLE_GEMINI_BASE_URL``) whenever the credential resolver declined the
    ambient key in favor of OAuth. Explicitly configured credentials are never
    stripped: the resolver returns them, and their env overrides carry the
    configured values instead.

    :param environ: Optional environment mapping; defaults to ``os.environ``.
    :returns: ``("GEMINI_API_KEY",)`` — plus ``("GOOGLE_GEMINI_BASE_URL",)``
        when ambient — or ``()``.
    """
    env = os.environ if environ is None else environ
    if not (env.get("GEMINI_API_KEY") or "").strip():
        return ()
    from omnigent.harnesses.antigravity_native.credentials import (
        resolve_antigravity_credentials,
    )

    if resolve_antigravity_credentials() is not None:
        return ()
    names = ["GEMINI_API_KEY"]
    if (env.get(GEMINI_BASE_URL_ENV) or "").strip():
        names.append(GEMINI_BASE_URL_ENV)
    return tuple(names)


def should_skip_permissions(
    *,
    permission_mode: str | None,
    headless: bool,
) -> bool:
    """Decide whether ``--dangerously-skip-permissions`` should be appended.

    agy's only pre-emptive permission control is the all-or-nothing bypass flag
    (see :data:`_SKIP_PERMISSIONS_FLAG`). The flag is appended when **either**:

    * ``permission_mode == "bypassPermissions"`` — the user/worker explicitly
      asked for full auto-approval (the truthful analogue of how
      ``claude-native`` maps ``--permission-mode bypassPermissions`` and
      ``codex-native`` maps ``--dangerously-bypass-approvals-and-sandbox``); or
    * the launch is **headless** — no interactive client will attach to answer
      agy's ``request-review`` TUI prompt, so leaving it on would hang the turn
      forever. Headless/unattended antigravity-native launches (sandbox,
      autonomous, server-spawned sub-agents) therefore auto-bypass, matching how
      the SDK/headless flavors run unattended.

    For a non-bypass, interactive (attended) launch the flag is omitted so agy's
    default ``request-review`` prompts the user per tool — answered by the
    attached TTY (CLI) or, on the host-spawned web path, surfaced as a real-time
    Omnigent elicitation by the RPC read driver's interaction bridge (see
    :mod:`omnigent.harnesses.antigravity_native.reader` /
    :mod:`omnigent.harnesses.antigravity_native.interactions`). agy exposes no firing
    pre-tool hook, so Omnigent cannot pre-empt a tool before it runs; the
    elicitation card is the honest gate.

    .. warning:: The ``headless`` argument is currently derived from the
       launching process's TTY (``_launch_is_headless`` in
       :mod:`omnigent.harnesses.antigravity_native.main`). That is sound only while
       antigravity-native is CLI-launched. If a Phase-5 server-spawn / web-attach
       launch path is added, "headless" must be redefined as "no web client
       attached" — otherwise a web-attended session would auto-bypass here. See
       the matching note on ``_launch_is_headless``.

    :param permission_mode: The session's effective Omnigent permission mode,
        e.g. ``"bypassPermissions"`` / ``"default"`` / ``"acceptEdits"``.
        ``None`` is treated as a non-bypass mode.
    :param headless: ``True`` when no interactive client will attach (sandbox /
        autonomous / server-spawned / detached launch).
    :returns: ``True`` when the bypass flag should be appended to the agy argv.
    """
    if permission_mode == _BYPASS_PERMISSION_MODE:
        return True
    return headless


def build_agy_launch(
    *,
    conversation_id: str | None,
    model: str | None,
    resume: bool,
    permission_mode: str | None = None,
    headless: bool = False,
    extra_args: tuple[str, ...] = (),
    log_dir: Path | None = None,
    check_exposure: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Build the argv and environment overrides for an agy launch.

    Each launch receives a fresh CSRF token for its local RPC server unless
    the caller supplies one in ``extra_args``.

    Two launch modes are supported:

    * **Fresh session** (``resume=False``) — nothing is set for identity. agy
      mints its own UUID conversation and ignores any
      ``ANTIGRAVITY_CONVERSATION_ID`` we set (verified empirically), so
      *conversation_id* is not used and the forwarder discovers agy's real id
      afterward. The ``--conversation`` flag is NOT added to argv.

    * **Resume session** (``resume=True``) — ``--conversation <id>`` is
      appended to argv so agy resumes the existing conversation. Here
      *conversation_id* MUST be agy's real (discovered) UUID, persisted from a
      prior launch; agy cannot resume the launcher's minted placeholder.

    **Permission mode → agy flag.** ``--dangerously-skip-permissions`` is
    appended when :func:`should_skip_permissions` says so — i.e. when
    ``permission_mode == "bypassPermissions"`` OR the launch is *headless*
    (no interactive client will attach to answer agy's ``request-review``
    prompt, which would otherwise hang an unattended turn). Otherwise it is
    omitted so agy's default ``request-review`` prompts the attached user. This
    is the *only* pre-emptive control agy honors; it is all-or-nothing and
    cannot be routed to the web UI or made per-tool (the genuine Omnigent policy
    gate for this harness is post-hoc/audit-only). The flag is not duplicated
    when *extra_args* already carries it.

    Both launch paths resolve setup credentials here and pass the resulting
    environment to the child. The terminal spec supplies the workspace cwd.

    :param conversation_id: agy's real conversation id to resume, e.g.
        ``"68caaeac-..."``. Required (non-``None``) when ``resume=True``;
        ignored when ``resume=False``.
    :param model: Optional model label, e.g. ``"gemini-2.5-pro"``.
        ``None`` omits ``--model`` so agy uses its default.
    :param resume: ``True`` to resume an existing conversation; ``False``
        to start a fresh one.
    :param permission_mode: The session's effective Omnigent permission mode,
        e.g. ``"bypassPermissions"``. ``None`` (the default) is a non-bypass
        mode. See :func:`should_skip_permissions`.
    :param headless: ``True`` when no interactive client will attach to the agy
        TUI (sandbox / autonomous / server-spawned / detached). Forces the
        bypass flag so agy does not hang waiting for a ``request-review``
        answer. See :func:`should_skip_permissions`.
    :param extra_args: Additional raw CLI args appended after all generated
        flags, e.g. ``("--print-timeout", "30")``.
    :param log_dir: Private directory for this launch's RPC discovery log.
    :param check_exposure: ``False`` when the caller already ran
        :func:`check_argv_token_exposure` before tearing down existing launch state,
        so the launch isn't checked twice.
    :returns: A ``(argv, env_overrides)`` tuple where *argv* is the full
        command list starting with the agy binary path and *env_overrides*
        is a dict of env variables to layer on top of the process
        environment.
    :raises ValueError: When ``resume=True`` but *conversation_id* is ``None``
        or empty (agy needs a real id to resume).
    :raises OmnigentError: When saved credentials need repair through setup, or when
        :func:`check_argv_token_exposure` refuses the launch.
    :raises RuntimeError: When the agy executable cannot be found.
    """
    if check_exposure:
        check_argv_token_exposure()
    launch = resolve_native_antigravity_launch(model=model)
    model = launch.model
    argv: list[str] = [agy_binary_path()]
    if not any(arg == "--csrf_token" or arg.startswith("--csrf_token=") for arg in extra_args):
        argv.append(f"--csrf_token={secrets.token_urlsafe(32)}")
    if log_dir is not None:
        argv.append(f"--log-file={log_dir / f'agy-{secrets.token_hex(16)}.log'}")
    if resume:
        if not conversation_id:
            raise ValueError("Resuming an agy conversation requires a conversation id.")
        argv.extend(["--conversation", conversation_id])
    if model is not None:
        argv.extend(["--model", model])
    # Append the coarse bypass flag iff permission mode / headless calls for it,
    # and only when the caller's pass-through args have not already added it
    # (a user can pass it explicitly; avoid a confusing duplicate).
    if should_skip_permissions(permission_mode=permission_mode, headless=headless) and (
        _SKIP_PERMISSIONS_FLAG not in extra_args
    ):
        argv.append(_SKIP_PERMISSIONS_FLAG)
    argv.extend(extra_args)

    return argv, launch.extra_env
