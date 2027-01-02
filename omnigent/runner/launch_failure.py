"""Classify harness launch/terminal failures into human-readable diagnoses.

When a harness terminal exits unexpectedly (or a launch/connection step
fails), the raw signal is a terse code plus a tail of PTY output — hard to
act on. This module maps that raw signal to a :class:`FailureDiagnosis`
(``title`` / ``cause`` / ``remediation``) the web UI can render as a clear
failure card, and provides English fallbacks for the failure *codes* that
have no output to pattern-match.

The design goal is one shared classification layer for every harness: the
terminal-exit path is common to all ~20 harnesses, so a matcher added here
covers them all. A new harness quirk becomes one entry in
:data:`_TERMINAL_EXIT_MATCHERS`, never per-harness branching.
"""

from __future__ import annotations

import re
import signal as _signal_module
from collections.abc import Callable
from dataclasses import dataclass

from omnigent.cli_invocation import cli_invocation
from omnigent.errors import SESSION_AGENT_MISSING_MESSAGE, ErrorCategory
from omnigent.llms.errors import (
    REQUEST_SIZE_OVERFLOW_GUIDANCE,
    detect_request_size_overflow,
    is_request_size_rejection,
)

__all__ = [
    "GATEWAY_CLI_VERSION_CHECK_FAILED",
    "HOST_PROCESS_LIMIT",
    "TERMINAL_CLOSED_OUTSIDE_OMNIGENT",
    "FailureDiagnosis",
    "classify_native_turn_error",
    "classify_terminal_failure",
    "describe_failure_code",
    "describe_gateway_policy_refusal",
    "diagnose_client_update_required",
    "diagnose_codex_compaction_model_failure",
    "diagnose_codex_model_rejection",
    "diagnose_codex_provider_auth_failure",
    "diagnose_content_policy_refusal",
    "diagnose_model_unavailable",
    "is_codex_provider_auth_failure",
]

# A Codex turn failed while compacting on the thread's previous model, not the selected one.
CODEX_COMPACTION_MODEL_FAILED = "codex_compaction_model_failed"
# A Codex turn failed because the model provider's token command gave Codex no token.
CODEX_PROVIDER_AUTH_FAILED = "codex_provider_auth_failed"
# A runner that connected and then exited, as opposed to one that never came up.
RUNNER_PROCESS_CRASH = "runner_process_crash"
# An agent CLI stopped because the host reached its process and thread limit.
HOST_PROCESS_LIMIT_CODE = "host_process_limit"
# The gateway launcher could not read the Databricks CLI version, so it never started the agent.
GATEWAY_CLI_VERSION_CHECK_FAILED_CODE = "gateway_cli_version_check_failed"
# The model provider rejected the agent's credentials, or its token helper failed.
PROVIDER_AUTH_FAILED = "provider_auth_failed"
# The model provider rejected a malformed request, e.g. an unknown or oversized field.
PROVIDER_INVALID_REQUEST = "provider_invalid_request"


@dataclass(frozen=True)
class FailureDiagnosis:
    """A human-readable interpretation of a launch/terminal failure.

    :param title: Short headline naming what went wrong, e.g.
        ``"Claude Code can't run as root"``. Renders as the card title.
    :param cause: One or two sentences explaining *why* it failed, in terms
        the user can act on.
    :param remediation: The concrete next step, e.g. a command to run or a
        config to change. ``None`` when there is no single clear fix.
    :param category: Fault attribution stamped on the failure's log row.
    :param error_code: Turn error code naming this cause, e.g.
        ``"host_process_limit"``. ``None`` keeps the caller's generic code.
    """

    title: str
    cause: str
    remediation: str | None = None
    category: ErrorCategory = ErrorCategory.CONFIG
    error_code: str | None = None


@dataclass(frozen=True)
class _Signal:
    """The normalized terminal-exit signal a matcher inspects.

    :param command: Launched executable basename, lowercased (``""`` if unknown).
    :param exit_code: Inner process exit code, or ``None`` if unknown.
    :param output: Terminal's last captured output, lowercased (``""`` if none).
    :param exit_signal: Signal name tmux reported for the dead pane, e.g.
        ``"SIGABRT"``, or ``None`` when it exited with a status or is unknown.
    :param process_start_refused: Whether the runner itself was recently refused
        a new process on this host (``EAGAIN``), i.e. the host hit its process limit.
    """

    command: str
    exit_code: int | None
    output: str
    exit_signal: str | None = None
    process_start_refused: bool = False

    def died_of(self, signal_name: str) -> bool:
        """Whether the process died of *signal_name*, directly or via a shell's 128+N status.

        :param signal_name: Signal name, e.g. ``"SIGKILL"``.
        """
        number = getattr(_signal_module, signal_name, None)
        if self.exit_signal == signal_name:
            return True
        return number is not None and self.exit_code == 128 + int(number)

    @property
    def crashed(self) -> bool:
        """Whether the exit was not a clean ``0``."""
        return self.exit_code != 0

    def output_contains_any(self, needles: tuple[str, ...]) -> bool:
        return any(n in self.output for n in needles)


@dataclass(frozen=True)
class _TerminalMatcher:
    """One declarative rule mapping a terminal-exit signal to a diagnosis.

    :param name: Short slug for the matcher (test/debug identifier).
    :param predicate: Returns ``True`` when this rule explains the failure,
        given the normalized :class:`_Signal`.
    :param diagnosis: The :class:`FailureDiagnosis` to return on a match.
    """

    name: str
    predicate: Callable[[_Signal], bool]
    diagnosis: FailureDiagnosis


# --- root + --dangerously-skip-permissions -----------------------------------
# Claude Code refuses that flag as root ("cannot be run with root privileges
# for security reasons"). The harness passes the flag for autonomous runs, so a
# root container's agent terminal exits immediately.
_ROOT_MARKERS = ("root privileges", "security reasons", "cannot be run with root")

# --- not authenticated --------------------------------------------------------
_AUTH_MARKERS = (
    "not logged in",
    "please run /login",
    "please run `/login`",
    "invalid api key",
    "authentication_error",
    "401 unauthorized",
    "not authenticated",
)

# --- Claude Code install failed or left broken -------------------------------
# A launcher that installs Claude Code before starting it reports npm's
# ENOENT text, which also reads like a missing binary.
_BROKEN_CLAUDE_INSTALL_MARKERS = (
    "failedtoinstallclaudecode",
    "claudenativebinarynotinstalled",
)
# The launcher's exec of a half-written binary, "Exec format error: '<path>/claude'";
# matched on compacted text, so only the quoted path may name claude.
_EXEC_FORMAT_ERROR = re.compile(r"execformaterror:'[^']*claude'")
# Pane captures wrap long lines and draw borders, which can split a marker.
_PANE_WRAP = re.compile(r"[\s│┃]+")

# --- binary missing -----------------------------------------------------------
_MISSING_MARKERS = (
    "command not found",
    "no such file or directory",
    "not recognized as an internal or external command",
    "executable file not found",
)

# --- CLI rejected its arguments -----------------------------------------------
# Usage errors from the agent CLI or a wrapper around it, e.g. a flag added by a
# host-side launcher that this CLI version (or Omnigent's env) does not allow.
_REJECTED_ARGUMENT_MARKERS = (
    "unknown option",
    "unrecognized option",
    "unexpected argument",
    "is disabled by claude_code_",
    "usage: claude",
    "usage: codex",
)

_BACKGROUND_SESSION_REFUSAL = re.compile(
    r"that session is running in the\s+background.*?claude attach.*?claude stop",
    re.DOTALL,
)


# --- host ran out of processes ----------------------------------------------
# Every program on the host shares its process and thread limit (``ulimit -u``,
# a cgroup's ``pids.max``). At the limit, fork, posix_spawn and thread creation
# fail with EAGAIN, and Claude Code aborts once it cannot start a thread.
_PROCESS_LIMIT_MARKERS = (
    "resource temporarily unavailable",
    "eagain",
    "can't start new thread",
    "cannot fork",
    "fork: retry",
    # Node (the npm ``codex`` launcher) aborts when libuv cannot start a thread.
    "== (uv_thread_create(",
)

HOST_PROCESS_LIMIT = FailureDiagnosis(
    title="The host ran out of processes",
    cause=(
        "The agent CLI stopped because the host reached its limit on processes and threads, "
        "so it could not start the commands, tools and threads it needs. Every session, "
        "tool and background job on the host counts toward that limit."
    ),
    remediation=(
        "Close sessions you no longer need or stop heavy background jobs on the host, "
        "then send your message again to relaunch the agent."
    ),
    category=ErrorCategory.HOST,
    error_code=HOST_PROCESS_LIMIT_CODE,
)

# --- gateway launcher could not read the Databricks CLI version -------------
# The gateway launcher runs ``databricks --version`` with a short timeout before
# it starts Claude Code, and exits when that times out on a busy host or its output
# can't be parsed. Matched on compacted text because the pane wraps the long line.
_GATEWAY_CLI_VERSION_MARKER = "couldnotparsedatabrickscliversion"

GATEWAY_CLI_VERSION_CHECK_FAILED = FailureDiagnosis(
    title="The gateway launcher couldn't read the Databricks CLI version",
    cause=(
        "The Databricks gateway launcher stopped before starting Claude Code because "
        "`databricks --version` didn't answer in time or printed output it couldn't read. "
        "This usually happens when the host is busy."
    ),
    remediation=(
        "Check that `databricks --version` answers quickly on the host, close sessions or "
        "stop heavy jobs you no longer need, then send your message again."
    ),
    category=ErrorCategory.HOST,
    error_code=GATEWAY_CLI_VERSION_CHECK_FAILED_CODE,
)

# Ordered most-specific first: the root case also reads like a permission /
# auth problem, and a broken install like a missing binary, so they must win
# over the broader rules below them.
_TERMINAL_EXIT_MATCHERS: tuple[_TerminalMatcher, ...] = (
    _TerminalMatcher(
        "root_permission",
        lambda s: "security reasons" in s.output and s.output_contains_any(_ROOT_MARKERS),
        FailureDiagnosis(
            title="Claude Code can't run as root",
            cause=(
                "The agent terminal exited immediately because Claude Code refuses "
                "--dangerously-skip-permissions when running as the root user."
            ),
            remediation="Run the host as a non-root user (uid != 0).",
        ),
    ),
    _TerminalMatcher(
        "claude_install_broken",
        lambda s: _claude_install_is_broken(s.output),
        FailureDiagnosis(
            title="Claude Code's install is broken",
            cause=(
                "Claude Code could not start because its install failed or is incomplete. "
                "Launches that update Claude Code at the same time can leave it this way."
            ),
            remediation=(
                "Send your message again. If it fails again, reinstall Claude Code on the "
                "host with the installer you used, then retry."
            ),
        ),
    ),
    _TerminalMatcher(
        "background_session_running",
        lambda s: _BACKGROUND_SESSION_REFUSAL.search(s.output) is not None,
        FailureDiagnosis(
            title="Claude session is already running in the background",
            cause=(
                "Claude Code refused to resume this session because it is already "
                "running in another background process."
            ),
            remediation=(
                "Send your message again to resume a copy of the session here. To "
                "resume the original instead, inspect the background session on the "
                "host with `claude attach <session-id>` (the ID is in the terminal "
                "output), stop it with `claude stop <session-id>`, then retry."
            ),
        ),
    ),
    # The launcher's own error names the cause; its pane can also carry broad markers.
    _TerminalMatcher(
        "gateway_cli_version_check_failed",
        lambda s: _GATEWAY_CLI_VERSION_MARKER in _PANE_WRAP.sub("", s.output),
        GATEWAY_CLI_VERSION_CHECK_FAILED,
    ),
    _TerminalMatcher(
        "missing_binary",
        lambda s: s.exit_code == 127 or s.output_contains_any(_MISSING_MARKERS),
        FailureDiagnosis(
            title="Agent command not found",
            cause=(
                "The host couldn't find the agent's CLI on its PATH, so the terminal "
                "exited before the session could start."
            ),
            remediation=f"Install the harness on the host (e.g. run `{cli_invocation()} setup`).",
        ),
    ),
    _TerminalMatcher(
        "not_authenticated",
        lambda s: s.output_contains_any(_AUTH_MARKERS),
        FailureDiagnosis(
            title="Agent isn't signed in",
            cause=(
                "The agent CLI exited because it has no valid credentials for this "
                "host — it needs to be logged in before it can run a session."
            ),
            remediation=(
                f"Sign the agent in on the host (e.g. run its `/login`, "
                f"or `{cli_invocation()} login`)."
            ),
        ),
    ),
    _TerminalMatcher(
        "rejected_arguments",
        lambda s: s.output_contains_any(_REJECTED_ARGUMENT_MARKERS),
        FailureDiagnosis(
            title="Agent CLI rejected its launch arguments",
            cause=(
                "The agent CLI exited at startup because it did not accept the "
                "arguments it was started with, often from a wrapper script, shell "
                "alias, or extra launch arguments configured on the host."
            ),
            remediation=(
                "Check the agent's launcher and any extra arguments configured on "
                "the host, then retry."
            ),
        ),
    ),
    # The gateway launcher checks the installed Claude Code before it starts it.
    _TerminalMatcher(
        "gateway_claude_too_old",
        lambda s: s.output_contains_any(("ug requires claude code",)),
        FailureDiagnosis(
            title="Claude Code is too old for the Databricks gateway",
            cause=(
                "The gateway launcher needs a newer Claude Code than the one installed, "
                "and it does not update a copy that a package manager manages."
            ),
            remediation=(
                "Update Claude Code on the host using the same installer or package manager "
                "you used to install it, then send your message again."
            ),
        ),
    ),
    # Broad substrings that can appear in any pane, so they come after the specific
    # launch, authentication and argument rules above.
    _TerminalMatcher(
        "host_process_limit",
        lambda s: s.crashed and s.output_contains_any(_PROCESS_LIMIT_MARKERS),
        HOST_PROCESS_LIMIT,
    ),
    # The pane text did not say why, but the runner was refused new processes on
    # this host just before the exit. After the output-based rules: their text is
    # specific to this terminal, while the refusal is host-wide.
    _TerminalMatcher(
        "host_process_limit_observed",
        lambda s: s.crashed and s.process_start_refused,
        HOST_PROCESS_LIMIT,
    ),
    _TerminalMatcher(
        "killed",
        lambda s: s.died_of("SIGKILL"),
        FailureDiagnosis(
            title="The agent CLI was killed",
            cause=(
                "Something outside Omnigent ended the agent CLI with SIGKILL. On Linux this is "
                "most often the kernel's out-of-memory killer."
            ),
            remediation=(
                "Check the host's memory (look for 'Out of memory' in `dmesg` or "
                "`journalctl -k`), free memory or stop heavy jobs, then send your message "
                "again to relaunch the agent."
            ),
            category=ErrorCategory.RUNNER,
        ),
    ),
    _TerminalMatcher(
        "terminated",
        lambda s: s.died_of("SIGTERM"),
        FailureDiagnosis(
            title="The agent CLI was stopped from outside Omnigent",
            cause=(
                "The agent CLI received SIGTERM, which Omnigent did not send: for example a "
                "`kill` or `pkill` on the host, a process manager, or a tool that stops "
                "matching processes."
            ),
            remediation="Send your message again to relaunch the agent.",
            category=ErrorCategory.RUNNER,
        ),
    ),
    _TerminalMatcher(
        "crashed",
        lambda s: any(s.died_of(name) for name in ("SIGABRT", "SIGSEGV", "SIGBUS")),
        FailureDiagnosis(
            title="The agent CLI crashed",
            cause="The agent CLI aborted with a fatal error (SIGABRT, SIGSEGV or SIGBUS).",
            remediation=(
                "Send your message again to relaunch the agent. If it keeps crashing, update "
                "the agent CLI and check its logs on the host."
            ),
            category=ErrorCategory.RUNNER,
        ),
    ),
)


def _claude_install_is_broken(output: str) -> bool:
    compact = _PANE_WRAP.sub("", output)
    return any(m in compact for m in _BROKEN_CLAUDE_INSTALL_MARKERS) or bool(
        _EXEC_FORMAT_ERROR.search(compact)
    )


# A tmux kill run inside the pane acts on Omnigent's private server via $TMUX;
# ``killall tmux`` run anywhere on the host stops that server too.
TERMINAL_CLOSED_OUTSIDE_OMNIGENT = FailureDiagnosis(
    title="Claude Code's terminal was closed outside Omnigent",
    cause=(
        "Claude Code's tmux session, or the tmux server running it, was ended and Omnigent "
        "did not end it. A tmux command such as `tmux kill-session`, `tmux kill-server` or "
        "`killall tmux`, or another tool on the host, closes it this way."
    ),
    remediation=(
        "Send your message again to relaunch Claude Code. Don't use `killall tmux` or kill "
        "tmux sessions you didn't start; give your own tmux its own server with "
        "`tmux -L <name>` and stop it with `tmux -L <name> kill-server`."
    ),
    category=ErrorCategory.USER,
)


def classify_terminal_failure(
    *,
    command: str | None,
    exit_status: int | None,
    output: str | None,
    exit_signal: str | None = None,
    process_start_refused: bool = False,
) -> FailureDiagnosis | None:
    """Classify a required-terminal exit into a :class:`FailureDiagnosis`.

    :param command: The launched executable (may be a full path); only the
        basename is matched, case-insensitively.
    :param exit_status: The inner process's exit code, or ``None`` if unknown.
    :param output: The terminal's last captured output, or ``None``.
    :param exit_signal: The signal tmux reported for the dead pane, e.g.
        ``"SIGABRT"``, or ``None``.
    :param process_start_refused: Whether the runner was recently refused a new
        process on this host (see :func:`omnigent.inner.terminal.process_start_refused_recently`).
    :returns: A diagnosis when a matcher recognizes the failure, else ``None``
        (the caller falls back to the generic message).
    """
    signal = _Signal(
        command=(command or "").rsplit("/", 1)[-1].lower(),
        exit_code=exit_status,
        output=(output or "").lower(),
        exit_signal=exit_signal,
        process_start_refused=process_start_refused,
    )
    for matcher in _TERMINAL_EXIT_MATCHERS:
        if matcher.predicate(signal):
            return matcher.diagnosis
    return None


_RATE_LIMIT_ERROR = re.compile(
    r"\b(?:rate[ _-]limit[ _-](?:error|exceeded|reached)|request_limit_exceeded"
    r"|rate[ _-]limited|too many requests)\b",
    re.IGNORECASE,
)
_NATIVE_ERROR_HTTP_STATUS = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?|status(?:[ _]code)?|api error|request rejected)"
    r"\s*[:=(]?\s*(\d{3})\b",
    re.IGNORECASE,
)
# AI-gateway budget / usage-limit markers. The gateway returns HTTP 403 +
# PERMISSION_DENIED for these; they are not auth failures.
_BUDGET_EXHAUSTED_FRAGMENTS = (
    "has reached its limit",
    "rate limit is set to 0",
)
# Claude Code's retry row can cut that message to the pane width, e.g.
# '403 Budget "example" (00000000-…', before any fragment above. A narrow pane
# cuts it to its 10-column minimum, leaving only '403 Budge…' or '403 Budget …'.
_CLAUDE_BUDGET_REJECTION = re.compile(r'\b403 (?:Budget "|Budge(?:t ?)?…)')
_IP_ACCESS_LIST_BLOCKED_FRAGMENT = "blocked by databricks ip acl"
# An endpoint configured with a zero request rate is disabled, not an account
# authentication failure. Require Claude's API-error prefix and an HTTP 403.
_MODEL_ENDPOINT_DISABLED = re.compile(
    r"\A\s*(?:Please run /login\s*·\s*)?API Error:\s*403\b"
    r"[\s\S]{0,200}?\bEndpoint\s+[\w.-]+\s+has a rate limit set to 0(?!\d|\.\d)",
    re.IGNORECASE,
)


def is_model_endpoint_disabled_error(message: str) -> bool:
    """Return whether a Claude API error names an endpoint configured at rate zero."""
    return _MODEL_ENDPOINT_DISABLED.search(message) is not None


# Match Claude Code's raw output limit, the bridge's guidance, or the forwarder's fallback.
# Anchor CLI forms so assistant explanations quoting them stay generic.
_OUTPUT_LIMIT_ERROR = re.compile(
    r"\A\s*(?:API Error:\s*)?(?:"
    r"(?:Claude['’]s )?response exceeded the [\d,]+ output token maximum\b"
    r"|Output limit reached\s*[—:-]\s*the response exceeded the model['’]s maximum output length\b"
    r"|Claude Code ended the turn with an API error \(max_output_tokens\))",
    re.IGNORECASE,
)
# Mid-stream upstream failures the gateway usually recovers from on its own;
# the runner itself stays healthy, so the turn can be continued by the user.
_TRANSIENT_UPSTREAM_FRAGMENTS = (
    "server error mid-response",
    "connection lost mid-response",
    "overloaded",
    "selected model is at capacity",
    "currently experiencing high demand, which may cause temporary errors",
)
_CLAUDE_RESPONSE_STOPPED_MESSAGE = (
    "api error: the response stopped arriving. the response above may be incomplete."
)
# 499 is the gateway reporting its own cancelled upstream call, which Claude Code never retries.
_TRANSIENT_UPSTREAM_STATUSES = {"499", "500", "502", "503", "504", "529"}
# The gateway's CANCELLED error envelope, which can arrive without a parseable status.
_UPSTREAM_CANCELLED_ENVELOPE = re.compile(r'"error_code"\s*:\s*"CANCELLED"', re.IGNORECASE)
# Claude Code's refusal when its installed version predates the selected model, e.g.
# "Claude Code 2.1.217 does not support this model; version 2.1.280 or newer is required".
_CLIENT_UPDATE_REQUIRED = re.compile(
    r"(?:Claude Code\s+(?P<installed>\S+)\s+)?does not support this model;"
    r"\s+version\s+(?P<required>\S+)\s+or newer is required",
    re.IGNORECASE,
)
# Claude Code's reply when the model's safeguards refuse a request (``stop_reason: refusal``),
# in its current and older wordings. The request succeeded, so the text has no HTTP status.
_CONTENT_POLICY_REFUSAL = re.compile(
    r"\A\s*(?:API Error:\s+[^\r\n]+?(?:['’]s safeguards flagged this (?:message|session)\b"
    r"| can['’]t help with this\. Start a new session to continue\b)"
    r"|(?:API Error:\s+)?Claude Code is unable to respond to this request, "
    r"which appears to violate our Usage Policy\b"
    # A gateway-served OpenAI model's cybersecurity safeguard, relayed by Claude Code.
    r"|(?:API Error:\s+(?:400\s+)?)?This content was flagged for possible cybersecurity risk\."
    # A gateway-served Gemini model's safety filter.
    r"|(?:API Error:\s+(?:400\s+)?)?(?:BAD_REQUEST:\s+)?Request to model \S+ was blocked"
    r" due to: SAFETY\b)",
    re.IGNORECASE,
)
# Codex's report that a model provider's ``auth.command`` gave it no token, e.g.
# "provider auth command `isaac` exited with status exit status: 1: <helper stderr>".
_CODEX_PROVIDER_AUTH_FAILURE = re.compile(
    r"provider auth command `(?P<command>[^`\n]+)` (?P<outcome>exited with status"
    r"|produced an empty token|timed out|failed to start|wrote non-UTF-8)"
)
# Claude Code's report that its ``apiKeyHelper`` token command failed, a gateway rejecting
# the credential it was sent (a narrow pane cuts it to "401 Creden…"), or Claude Code's
# own ``authentication_failed`` classification.
_PROVIDER_AUTH_REJECTION = re.compile(
    r"\A\s*(?:Your apiKeyHelper script is failing\b"
    r"|(?:Please run /login\s*·\s*)?API Error:\s*(?:401 (?:Credential was not sent\b|Creden…)"
    r"|40[13] Invalid (?:access )?token\b)"
    r"|Claude Code ended the turn with an API error \(authentication_failed\))",
    re.IGNORECASE,
)
# A provider's request validation naming the field it rejected, e.g.
# "Invalid 'input[3].call_id': string too long" or "default_model: Extra inputs are not
# permitted", or Claude Code's own ``invalid_request`` classification.
_PROVIDER_INVALID_REQUEST = re.compile(
    r"\A\s*(?:API Error:\s*(?:400\s+)?)?(?:\{\s*\"message\"\s*:\s*\")?(?:"
    r"Invalid '[^'\r\n]+': string too long\b"
    r"|[\w.\[\]-]+: Extra inputs are not permitted\b"
    r"|Claude Code ended the turn with an API error \(invalid_request\))",
)
_EXIT_STATUS_PREFIX = re.compile(r"^\s*(?:exit status: -?\d+|signal: \d+[^:\n]*):?\s*")
_STORAGE_EXHAUSTED_FRAGMENTS = ("no space left on device", "disk quota exceeded")
# Shells that wrap a token helper; the helper to run is in their arguments.
_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash"})
# Persisted error labels hold 256 characters.
_LABEL_LIMIT = 256


def classify_native_turn_error(code: str, message: str) -> str:
    """Refine a native turn's generic code when its text identifies the cause.

    Recognizes disabled model endpoints, rate limits, transient upstream failures,
    unsupported CLI versions, safeguard refusals, request-size caps, output-token
    limits, rejected provider credentials and malformed provider requests. Specific
    error codes retain precedence over matching text in an unrelated diagnosis.

    Also corrects ``codex_reauth_required`` for budget exhaustion and failed provider
    token commands, which ``codex login`` cannot renew.

    :param code: Existing error code; specific diagnoses are preserved.
    :param message: Native harness error text, from its status or transcript.
    :returns: The semantic error code, or the existing code if unrecognized.
    """
    if code == CODEX_COMPACTION_MODEL_FAILED:
        # Its budget text names the previous model's limit; the card explains it.
        return code
    if code in {"codex_turn_error", "codex_reauth_required"} and is_codex_provider_auth_failure(
        message
    ):
        return CODEX_PROVIDER_AUTH_FAILED
    lowered = message.lower()
    if any(
        fragment in lowered for fragment in _BUDGET_EXHAUSTED_FRAGMENTS
    ) or _CLAUDE_BUDGET_REJECTION.search(message):
        return "budget_exhausted"
    if code not in {"native_turn_error", "codex_turn_error"}:
        return code
    if is_model_endpoint_disabled_error(message):
        return "model_endpoint_disabled"
    if _CLIENT_UPDATE_REQUIRED.search(message):
        return "client_update_required"
    if _CONTENT_POLICY_REFUSAL.search(message):
        return "content_policy_refusal"
    if is_request_size_rejection(message):
        return "context_length_exceeded"
    if _OUTPUT_LIMIT_ERROR.search(message):
        return "output_limit_exceeded"
    if _PROVIDER_AUTH_REJECTION.search(message):
        return PROVIDER_AUTH_FAILED
    if _PROVIDER_INVALID_REQUEST.search(message):
        return PROVIDER_INVALID_REQUEST
    status_match = _NATIVE_ERROR_HTTP_STATUS.search(message)
    status = status_match.group(1) if status_match else None
    if status in {"401", "403"}:
        return code
    if status == "429" or _RATE_LIMIT_ERROR.search(message):
        return "rate_limit_exceeded"
    if (
        status in _TRANSIENT_UPSTREAM_STATUSES
        or _UPSTREAM_CANCELLED_ENVELOPE.search(message)
        or any(fragment in lowered for fragment in _TRANSIENT_UPSTREAM_FRAGMENTS)
        or lowered.strip().removesuffix(".") == "request timed out"
        or lowered.strip() == _CLAUDE_RESPONSE_STOPPED_MESSAGE
    ):
        return "transient_upstream_error"
    return code


def turn_error_display_message(code: str, message: str) -> str:
    """Return the text to show for a classified turn error.

    The limit-only gateway wording is replaced with the context-overflow guidance. The
    sized rejection keeps its text, which the UI shows with its byte counts.

    :param code: Classified error code, e.g. ``"context_length_exceeded"``.
    :param message: Raw harness error text.
    :returns: The guidance for a limit-only request-size rejection, else ``message``.
    """
    if (
        code == "context_length_exceeded"
        and detect_request_size_overflow(message) is None
        and is_request_size_rejection(message)
    ):
        return REQUEST_SIZE_OVERFLOW_GUIDANCE
    if code == "model_endpoint_disabled":
        return "The selected model endpoint is disabled because its configured rate limit is 0."
    return message


def diagnose_client_update_required(message: str) -> FailureDiagnosis | None:
    """Explain Claude Code's refusal of a model its installed version predates.

    :param message: Turn error text, e.g. ``"API Error: 400 ... Claude Code
        2.1.217 does not support this model; version 2.1.280 or newer is required"``.
    :returns: A diagnosis naming the installed and required versions and the
        update command, or ``None`` when *message* is not that refusal.
    """
    match = _CLIENT_UPDATE_REQUIRED.search(message)
    if match is None:
        return None
    installed = match.group("installed")
    client = f"Claude Code {installed}" if installed else "Claude Code"
    return FailureDiagnosis(
        title="Claude Code needs an update",
        cause=(
            f"{client} on the host doesn't support this model; "
            f"version {match.group('required')} or newer is required."
        ),
        remediation="Run `claude update` on the host, then start a new session.",
    )


def describe_gateway_policy_refusal(message: str) -> str | None:
    """Explain a gateway 403 that signing in again cannot clear.

    :param message: Turn error text, e.g. ``"Please run /login · API Error: 403
        Budget 'team' (id) has reached its limit of $0"``.
    :returns: The real cause and remedy, or ``None`` when *message* is not a
        budget, usage-limit or IP access list refusal.
    """
    lowered = message.lower()
    if any(fragment in lowered for fragment in _BUDGET_EXHAUSTED_FRAGMENTS):
        return (
            "Signing in again won't fix this: an AI gateway budget or usage limit "
            "is exhausted, and only an admin can raise it."
        )
    if _IP_ACCESS_LIST_BLOCKED_FRAGMENT in lowered:
        return (
            "Signing in again won't fix this: the workspace's IP access list blocks "
            "this host's network address. Connect from an allowed network, or ask a "
            "workspace admin to allow it."
        )
    return None


def diagnose_content_policy_refusal(message: str) -> FailureDiagnosis | None:
    """Explain the model's safeguards refusing a turn, and how to continue.

    :param message: Turn error text, e.g. ``"API Error: Claude can't help with
        this. Start a new session to continue."``.
    :returns: The refusal diagnosis, or ``None`` when *message* is not that refusal.
    """
    if _CONTENT_POLICY_REFUSAL.search(message) is None:
        return None
    return FailureDiagnosis(
        title="The model's safeguards blocked this message",
        cause=(
            "The model provider's usage-policy safeguards refused this request, which can "
            "happen with ordinary content. The flagged content stays in this session's "
            "history, so later turns here may be refused too."
        ),
        remediation=(
            "Start a new session and rephrase the request without the flagged content, "
            "or choose a different model with the model picker or /model."
        ),
        category=ErrorCategory.UPSTREAM,
    )


def is_codex_provider_auth_failure(message: str) -> bool:
    """Report whether *message* is Codex failing to run a model provider's token command."""
    return _CODEX_PROVIDER_AUTH_FAILURE.search(message) is not None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: max(limit - 1, 0)].rstrip()}…"


def _provider_auth_helper_output(remainder: str) -> str | None:
    """Return the token command's last output line from the text after Codex's outcome."""
    lines = [
        line.strip()
        for line in _EXIT_STATUS_PREFIX.sub("", remainder.lstrip(": "), count=1).splitlines()
        # Older runners append a `codex login` hint after the helper's output.
        if line.strip() and "`codex login`" not in line
    ]
    return lines[-1] if lines else None


def diagnose_codex_provider_auth_failure(message: str) -> FailureDiagnosis | None:
    """Explain a model provider token command that failed, naming the command to run.

    A custom Codex model provider can set ``auth.command`` (for example
    ``isaac``) to print a bearer token. Its output can identify an expired
    login or exhausted host storage, which need different recovery steps.

    :param message: Codex's turn error, e.g. ``"provider auth command `isaac`
        exited with status exit status: 1: ... Run `isaac` to log in and try again."``.
    :returns: A diagnosis whose fields each fit a persisted label, or ``None``
        when *message* is not that failure.
    """
    match = _CODEX_PROVIDER_AUTH_FAILURE.search(message)
    if match is None:
        return None
    command = _clip(match.group("command").strip(), 80)
    shell_wrapped = command.rsplit("/", 1)[-1] in _SHELL_PROGRAMS
    outcome = match.group("outcome")
    helper_output = _provider_auth_helper_output(message[match.end() :])
    if outcome == "exited with status":
        result = "failed on the host"
    elif outcome == "failed to start":
        result = "couldn't be started on the host"
    elif outcome == "timed out":
        result, helper_output = "timed out on the host", None
    else:
        result, helper_output = "returned no usable token", None
    subject = "The model provider's token command" + ("" if shell_wrapped else f" `{command}`")
    cause = f"{subject} {result}"
    cause = (
        f"{cause}: {_clip(helper_output, _LABEL_LIMIT - len(cause) - 2)}"
        if helper_output
        else f"{cause}."
    )
    if helper_output and any(
        fragment in helper_output.lower() for fragment in _STORAGE_EXHAUSTED_FRAGMENTS
    ):
        return FailureDiagnosis(
            title="Host storage is full",
            cause=cause,
            remediation=(
                "Free space or inodes on the affected host filesystem, or raise its disk quota, "
                "then send your message again."
            ),
            category=ErrorCategory.HOST,
        )
    if outcome == "failed to start":
        remediation = (
            f"Check that `{command}` is installed and on PATH on the host, "
            "then send your message again."
        )
    elif shell_wrapped:
        remediation = (
            "Sign in to the model provider again on the host, then send your message again."
        )
    else:
        remediation = (
            f"Run `{command}` on the host to sign in again, then send your message again."
        )
    return FailureDiagnosis(
        title="Codex couldn't get a model provider token",
        cause=cause,
        remediation=remediation,
    )


def diagnose_codex_model_rejection(message: str) -> FailureDiagnosis | None:
    """Explain Codex's explicit refusal of a model on a ChatGPT account."""
    if "model is not supported when using codex with a chatgpt account" not in message.lower():
        return None
    return FailureDiagnosis(
        title="Model unavailable with ChatGPT login",
        cause=message.strip(),
        remediation=(
            "Choose a model supported by your ChatGPT account using the model picker or /model. "
            f"To use another provider, configure it for Codex with `{cli_invocation()} setup` "
            "on the host, then start a new session."
        ),
    )


# Provider model-not-found shapes, matched narrowly so unrelated 404s, auth,
# rate-limit, and budget failures keep their own handling.
# Claude Code: "There's an issue with the selected model (<id>). It may not exist..."
_MODEL_UNAVAILABLE_MARKER = "issue with the selected model"
# Anthropic's not-found body for an unknown model id, as a harness forwards it:
# `404 {"type":"error","error":{"type":"not_found_error","message":"model: <id>"}}`.
_ANTHROPIC_MODEL_NOT_FOUND = re.compile(r'"message"\s*:\s*"model:\s*[^"\s]+"', re.IGNORECASE)
_NOT_FOUND_STATUS = re.compile(r"\b404\b|not_found_error", re.IGNORECASE)
# Claude Code's stop category when its hook carries no error text, e.g.
# "Claude Code ended the turn with an API error (model_not_found)."
_CLAUDE_STOP_MODEL_NOT_FOUND = re.compile(r"API error \(model_not_found\)", re.IGNORECASE)
# OpenAI's rejection of an unknown or inaccessible model id; the prose form must
# name the model so other "does not exist" resource errors stay unlabeled.
_OPENAI_MODEL_NOT_FOUND = re.compile(
    r'"code"\s*:\s*"model_not_found"'
    r"|\bmodel\b[^\n]{0,120}?does not exist or you do not have access to it",
    re.IGNORECASE,
)


def _is_model_unavailable(message: str) -> bool:
    if _MODEL_UNAVAILABLE_MARKER in message.lower():
        return True
    if _CLAUDE_STOP_MODEL_NOT_FOUND.search(message):
        return True
    if _OPENAI_MODEL_NOT_FOUND.search(message):
        return True
    return bool(_NOT_FOUND_STATUS.search(message) and _ANTHROPIC_MODEL_NOT_FOUND.search(message))


def diagnose_model_unavailable(message: str) -> FailureDiagnosis | None:
    """Explain a provider rejecting the selected model, with a recovery hint.

    Applies where the harness forwards the provider's rejection without a next
    step: the in-process SDK path and Pi's forwarded ``Pi model error: 404 …``
    item. Claude Code appends its own ``/model`` hint. Returns ``None`` for
    anything that is not a model-not-found rejection.
    """
    if not _is_model_unavailable(message):
        return None
    return FailureDiagnosis(
        title="Model unavailable",
        cause=message.strip(),
        remediation=(
            "Choose a different model with the model picker or /model, or check that the "
            "provider is configured and your account can access this model."
        ),
    )


def diagnose_codex_compaction_model_failure(
    code: str, *, compaction_model: str, selected_model: str
) -> FailureDiagnosis:
    """Explain a turn that failed while Codex compacted on its previous model.

    After a model switch, Codex compacts the conversation on the previous model
    before the first turn on the new one, and retries that on every later turn.
    A fork rebuilds the conversation from Omnigent's history without it.

    :param code: Classified failure code, e.g. ``"budget_exhausted"``.
    :param compaction_model: Model Codex compacted on, e.g.
        ``"system.ai.gpt-6-astra"``.
    :param selected_model: Model the session selected, e.g.
        ``"system.ai.gpt-6-1-sol"``.
    :returns: The failure diagnosis for the card.
    """
    from omnigent.models.codex_model_vocabulary import bare_model_id

    previous = bare_model_id(compaction_model)
    selected = bare_model_id(selected_model)
    # Each cause is stored as a 256-character label, so it names each model once.
    if code in {"rate_limit_exceeded", "transient_upstream_error"}:
        return FailureDiagnosis(
            title=f"Codex can't compact on {previous} right now",
            cause=(
                f"Codex compacts this conversation on the previous model, {previous}, "
                f"before switching to {selected}, and that model is temporarily unavailable."
            ),
            # These keep their Retry action, so Fork is only in the session menu.
            remediation=(
                f"Retry later, or choose Fork in the session menu to continue on {selected}."
            ),
            category=ErrorCategory.UPSTREAM,
        )
    repeated = (
        f"Codex retries it every turn before switching to {selected}, "
        "so switching models doesn't help."
    )
    fork = (
        f"Fork this session to continue on {selected}. The fork rebuilds the "
        f"conversation from its history, so it doesn't need {previous}."
    )
    if code == "budget_exhausted":
        # Lead with the gateway's refusal: the budget, not Codex, is the root cause.
        return FailureDiagnosis(
            title=f"{previous} is over its AI gateway budget",
            cause=(
                f"The AI gateway refused a compaction request on {previous}: its budget is "
                f"exhausted. {repeated}"
            ),
            remediation=f"{fork} Or ask an admin to raise that budget.",
            category=ErrorCategory.USER,
        )
    return FailureDiagnosis(
        title=f"Codex can't compact on {previous}",
        cause=f"{previous} rejected a compaction request. {repeated}",
        remediation=fork,
        category=ErrorCategory.UPSTREAM,
    )


# --- failure-code English fallbacks -------------------------------------------
# Every server-emitted failure code, mapped to a one-line human sentence, so
# even an unclassified failure reads as English instead of a raw enum. Terminal
# exits that a matcher recognizes use the richer diagnosis above; this table
# is the floor for everything else.
#
# This is the canonical source; the frontend keeps a hand-mirrored copy
# (``FAILURE_CODE_DESCRIPTIONS`` in ``web/src/components/blocks/StatusBlocks.tsx``)
# because the failure card renders client-side. Keep the two in sync when adding
# or editing a code.
_FAILURE_CODE_DESCRIPTIONS: dict[str, str] = {
    "required_terminal_exited": (
        "The agent's terminal exited unexpectedly, so the session can't continue."
    ),
    "terminal_launch_failed": "The agent's terminal couldn't be started on the host.",
    "runner_error": "Something went wrong setting up the turn on the host.",
    "runner_disconnected": "The connection to the host dropped unexpectedly.",
    "runner_unavailable": "The session's runner isn't connected to the server.",
    "connection_error": "The connection to the agent dropped mid-turn.",
    "context_length_exceeded": "The conversation grew past the model's context window.",
    "output_limit_exceeded": (
        "The model's response hit its maximum output length and was cut off."
    ),
    "executor_error": "The agent runtime hit an error while running the turn.",
    "codex_thread_reset": (
        "Codex hit an error reloading the earlier transcript, so it started a fresh thread."
    ),
    "codex_turn_error": "Codex ran into an error during this turn.",
    CODEX_COMPACTION_MODEL_FAILED: (
        "Codex couldn't compact the conversation on the previous model, so this turn didn't run."
    ),
    CODEX_PROVIDER_AUTH_FAILED: (
        "Codex couldn't get a token from the model provider's sign-in command on the host."
    ),
    "databricks_sign_in_pending": "The agent is waiting for a Databricks sign-in.",
    "agent_startup_pending": "The agent is still starting in the session terminal.",
    "databricks_sign_in_completed": "The Databricks sign-in completed and the agent is ready.",
    "codex_thread_not_started": "Codex stopped before it could start, so this turn never ran.",
    HOST_PROCESS_LIMIT_CODE: (
        "The agent stopped because the host ran out of processes, so this turn never ran."
    ),
    GATEWAY_CLI_VERSION_CHECK_FAILED_CODE: (
        "The gateway launcher couldn't read the Databricks CLI version, so the agent never "
        "started."
    ),
    PROVIDER_AUTH_FAILED: (
        "The model provider didn't accept the agent's credentials. Sign in again on the "
        "host, then retry."
    ),
    PROVIDER_INVALID_REQUEST: "The model provider rejected a request as invalid.",
    "native_turn_error": "The agent ran into an error during this turn.",
    "claude_prompt_pending": (
        "Message not sent: Claude Code is waiting for you to answer a prompt in its terminal."
    ),
    "claude_terminal_dialog_open": (
        "Message not sent: a dialog in Claude Code's terminal is blocking its input box."
    ),
    "claude_input_box_occupied": (
        "Message not sent: Claude Code's input box is in use in its terminal."
    ),
    "claude_composer_not_cleared": (
        "Message not sent: Claude Code's input box held a draft that couldn't be cleared."
    ),
    "claude_message_not_accepted": (
        "Claude Code didn't accept the message; it may still be in the input box."
    ),
    "claude_terminal_not_ready": (
        "Message not sent: Claude Code's terminal didn't become ready in time."
    ),
    "claude_terminal_exited": ("Message not sent: Claude Code's terminal had already exited."),
    "claude_terminal_not_advertised": (
        "Message not sent: Claude Code's terminal wasn't ready to receive input."
    ),
    "rate_limit_exceeded": "The model's rate limit was reached. You can retry this turn.",
    "model_endpoint_disabled": (
        "The selected model endpoint is disabled because its configured rate limit is 0."
    ),
    "transient_upstream_error": (
        "The model service hit a temporary error mid-response; retrying usually "
        "continues the turn."
    ),
    "budget_exhausted": (
        "The AI gateway refused this turn because a spending budget or usage limit is "
        "exhausted. Contact an admin to raise it, or use a different budget."
    ),
    "client_update_required": (
        "The agent CLI on the host is too old for the selected model. Update it on the "
        "host, then start a new session."
    ),
    "content_policy_refusal": (
        "The model's safeguards refused this message. Start a new session and rephrase "
        "it without the flagged content."
    ),
    "host_disk_full": "The host's disk is full, so the agent can't save the conversation.",
    "harness_not_configured": "The harness isn't set up on the host, so this session can't start.",
    "session_agent_missing": SESSION_AGENT_MISSING_MESSAGE,
}


def describe_failure_code(code: str | None) -> str | None:
    """Return a one-line English description for a failure *code*.

    Server-side counterpart of the frontend's ``FAILURE_CODE_DESCRIPTIONS``
    map. The live failure card is rendered client-side, so this function is
    currently a parity mirror exercised by tests; it exists so a server-side
    caller (e.g. a future REPL/CLI failure renderer) has the same code→sentence
    fallback the web UI uses, without re-deriving it.

    :param code: The machine-readable failure code, e.g. ``"runner_error"``.
    :returns: A human sentence, or ``None`` for an unknown/empty code (callers
        fall back to whatever message they already have).
    """
    if not code:
        return None
    return _FAILURE_CODE_DESCRIPTIONS.get(code)
