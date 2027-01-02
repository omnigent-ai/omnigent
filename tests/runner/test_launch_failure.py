"""Tests for the harness launch-failure classifier."""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCategory
from omnigent.llms.errors import REQUEST_SIZE_OVERFLOW_GUIDANCE
from omnigent.runner.launch_failure import (
    GATEWAY_CLI_VERSION_CHECK_FAILED,
    HOST_PROCESS_LIMIT,
    FailureDiagnosis,
    classify_native_turn_error,
    classify_terminal_failure,
    describe_failure_code,
    describe_gateway_policy_refusal,
    diagnose_client_update_required,
    diagnose_codex_compaction_model_failure,
    diagnose_codex_model_rejection,
    diagnose_codex_provider_auth_failure,
    diagnose_content_policy_refusal,
    diagnose_model_unavailable,
    turn_error_display_message,
)

# The tail Claude Code prints when refusing --dangerously-skip-permissions as
# root — the exact scenario a root container hits.
_ROOT_REFUSAL_OUTPUT = (
    "--dangerously-skip-permissions cannot be run with root privileges for security reasons"
)

# Claude Code's StopFailure text when the AI gateway cancels its upstream call.
_GATEWAY_499_OUTPUT = 'API Error: 499 {"error_code":"CANCELLED","message":""}'

# Claude Code's StopFailure text when its version predates the selected model.
_CLIENT_UPDATE_OUTPUT = (
    'API Error: 400 {"message":"Claude Code 2.1.217 does not support this model; '
    "version 2.1.280 or newer is required. Run 'claude update', or update the Claude "
    'desktop app, then try again."}'
)

# A gateway-served OpenAI model's cybersecurity safeguard, as Claude Code relays it.
_CYBER_SAFEGUARD_REFUSAL_OUTPUT = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try "
    "rephrasing your request. If you’re doing authorized security work that requires more "
    "cyber permissive safeguards, apply for Daybreak access via "
    "https://platform.openai.com/settings/organization/status-and-access before retrying."
)
# Claude Code's turn error when the model's safeguards refuse a request: two 2.1.283
# wordings, the wording older releases print, then the cyber safeguard in each prefix form.
_CONTENT_POLICY_REFUSAL_OUTPUTS = (
    "API Error: Sonnet 4 can't help with this. Start a new session to continue.\n\n"
    "Send feedback with /feedback or learn more: https://www.anthropic.com/legal/aup\n\n"
    "Message ID: msg_43124cd62101",
    "API Error: Claude Opus 4.7's safeguards flagged this message "
    "(https://www.anthropic.com/legal/aup). This sometimes happens with safe, normal "
    "conversations. Claude Code can't respond to this message with Claude Opus 4.7.",
    "Claude Code is unable to respond to this request, which appears to violate our Usage "
    "Policy. Please double press esc to edit your last message or start a new session.",
    _CYBER_SAFEGUARD_REFUSAL_OUTPUT,
    f"API Error: {_CYBER_SAFEGUARD_REFUSAL_OUTPUT}",
    f"API Error: 400 {_CYBER_SAFEGUARD_REFUSAL_OUTPUT}",
    "API Error: Claude Opus 5's safeguards flagged this session "
    "(https://www.anthropic.com/legal/aup). You may be seeing this for the first time.",
    "API Error: 400 BAD_REQUEST: Request to model example-gemini was blocked due to: SAFETY",
)
# Codex's turn error when a custom model provider's token command fails its refresh.
_PROVIDER_AUTH_OUTPUT = (
    "provider auth command `isaac` exited with status exit status: 1: [INFO] Access token "
    "expiring. Attempting silent refresh.\n[ERROR] Silent token refresh failed: Failed to "
    "refresh token: HTTP Error 400: Bad Request.\nError: Could not get an AI DevTools access "
    "token. Run `isaac` to log in and try again."
)
_CODEX_LOGIN_HINT = "\n\nIf this looks like an auth issue, running `codex login` may help."


def test_classifies_root_permission_failure() -> None:
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output=_ROOT_REFUSAL_OUTPUT,
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"
    assert "root" in diagnosis.cause.lower()
    assert diagnosis.remediation is not None
    assert "non-root" in diagnosis.remediation.lower()


def test_root_failure_survives_mid_word_truncation() -> None:
    # The pane snapshot may be clipped to "...for secuRITY REASONS" — the
    # matcher keys on "security reasons", which tail trimming keeps.
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output="root privileges\nfor security reasons",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"


@pytest.mark.parametrize(
    ("command", "exit_status", "output"),
    [
        (
            "env",
            0,
            "'--background' is disabled by CLAUDE_CODE_DISABLE_AGENT_VIEW.\n"
            "Claude Code exited with code 1",
        ),
        ("env", 0, "error: unknown option '--codex' (did you mean --model?)"),
        ("codex", 2, "error: unexpected argument '--foo' found\n\nUsage: codex [OPTIONS]"),
    ],
)
def test_classifies_rejected_arguments(command: str, exit_status: int, output: str) -> None:
    diagnosis = classify_terminal_failure(command=command, exit_status=exit_status, output=output)
    assert diagnosis is not None
    assert diagnosis.title == "Agent CLI rejected its launch arguments"
    assert diagnosis.category is ErrorCategory.CONFIG


@pytest.mark.parametrize("exit_status", [0, 1, None])
def test_classifies_background_session_refusal_even_when_wrapper_exits_zero(
    exit_status: int | None,
) -> None:
    diagnosis = classify_terminal_failure(
        command="env",
        exit_status=exit_status,
        output=(
            "That session is running in the\nbackground (abcd1234). "
            "Run `claude attach abcd1234` to open it, or `claude stop abcd1234` "
            "first to resume it here.\nAdd --fork-session to branch off a copy instead.\n"
            "Claude Code exited with code 1\nPane is dead (status 0)"
        ),
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude session is already running in the background"
    assert diagnosis.remediation is not None
    assert "claude attach <session-id>" in diagnosis.remediation
    assert "claude stop <session-id>" in diagnosis.remediation
    assert "abcd1234" not in str(diagnosis)


@pytest.mark.parametrize(
    "output",
    [
        "Background task running; use claude attach or claude stop to manage sessions.",
        "That session is running in the background; waiting for tool results.",
    ],
)
def test_background_work_alone_does_not_diagnose_a_resume_refusal(output: str) -> None:
    assert classify_terminal_failure(command="claude", exit_status=None, output=output) is None


@pytest.mark.parametrize(
    "output",
    [
        "Not logged in · Please run /login",
        "Error: Invalid API key",
        "authentication_error: 401 Unauthorized",
    ],
)
def test_classifies_auth_failure(output: str) -> None:
    diagnosis = classify_terminal_failure(command="codex", exit_status=1, output=output)
    assert diagnosis is not None
    assert diagnosis.title == "Agent isn't signed in"
    assert diagnosis.remediation is not None


def test_classifies_missing_binary_by_exit_code() -> None:
    diagnosis = classify_terminal_failure(command="qwen", exit_status=127, output="")
    assert diagnosis is not None
    assert diagnosis.title == "Agent command not found"


def test_classifies_missing_binary_by_output() -> None:
    diagnosis = classify_terminal_failure(
        command="qwen",
        exit_status=None,
        output="bash: qwen: command not found",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Agent command not found"


@pytest.mark.parametrize(
    ("exit_status", "output"),
    [
        # npm's ENOENT text from a launcher's failed install also says "no such file".
        (
            0,
            "npm error code ENOENT\n"
            "npm error syscall rename\n"
            "npm error enoent ENOENT: no such file or directory, rename "
            "'/home/dev/.local/lib/node_modules/@anthropic-ai/claude-code'\n"
            "Failed to install Claude Code version 2.1.400.\n"
            "Claude Code exited with code 127",
        ),
        (1, "Error: claude native binary not installed.\nClaude Code exited with code 1"),
        # Pane wrapping and borders can split the marker mid-word.
        (
            0,
            "│ An error occurred while running Claude Code: [Errno 8] Exec form │\n"
            "│ at error: '/home/dev/.local/bin/claude'                          │",
        ),
    ],
)
def test_classifies_broken_claude_install(exit_status: int, output: str) -> None:
    diagnosis = classify_terminal_failure(command="env", exit_status=exit_status, output=output)
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code's install is broken"
    assert diagnosis.remediation is not None
    assert "reinstall Claude Code" in diagnosis.remediation


def test_exec_format_error_of_another_program_is_not_a_broken_claude_install() -> None:
    # The launcher's exit box names Claude Code right after the other program's path.
    diagnosis = classify_terminal_failure(
        command="env",
        exit_status=1,
        output=(
            "OSError: [Errno 8] Exec format error: '/home/dev/bin/helper'\n"
            "│ Claude Code exited with code 1 │"
        ),
    )
    assert diagnosis is None


def test_classifies_gateway_claude_version_failure() -> None:
    diagnosis = classify_terminal_failure(
        command="env",
        exit_status=0,
        output=(
            "! ug requires Claude Code 2.1.290 or newer. Your current version is Claude "
            "Code 2.1.185.\nERROR ug requires Claude Code 2.1.290 or newer."
        ),
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code is too old for the Databricks gateway"
    assert diagnosis.remediation is not None


def test_gateway_claude_version_remediation_uses_existing_installation_method() -> None:
    diagnosis = classify_terminal_failure(
        command="env",
        exit_status=0,
        output="ERROR ug requires Claude Code 2.1.290 or newer. Your current version is 2.1.185.",
    )
    assert diagnosis is not None
    assert diagnosis.remediation is not None
    assert "Update Claude Code" in diagnosis.remediation
    assert "same installer or package manager you used to install it" in diagnosis.remediation
    assert "brew upgrade claude-code" not in diagnosis.remediation


def test_root_wins_over_generic_auth_when_both_markers_present() -> None:
    # Ordering guard: the root case also reads like a permission problem, so it
    # must be matched before any broader rule.
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output="not logged in\nroot privileges\nfor security reasons",
    )
    assert diagnosis is not None
    assert diagnosis.title == "Claude Code can't run as root"


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("worker-cli", "startup failed\ncomplete setup first"),
        # A gateway launcher exit without its version-check error stays unclassified.
        ("env", "Error: claude session failed to launch (exit code 1)"),
    ],
)
def test_unclassified_failure_returns_none(command: str, output: str) -> None:
    assert classify_terminal_failure(command=command, exit_status=1, output=output) is None


# What a Claude Code pane shows when the host is at its process limit: hooks
# and MCP servers fail to spawn, then Claude Code aborts.
_PROCESS_LIMIT_OUTPUT = (
    "PreToolUse:Bash hook error\n"
    "Failed with non-blocking status code: Error occurred while executing hook\n"
    "command: EAGAIN: resource temporarily unavailable, posix_spawn '/bin/sh'\n"
)


@pytest.mark.parametrize(
    "output",
    [
        _PROCESS_LIMIT_OUTPUT,
        "RuntimeError: can't start new thread",
        "bash: fork: retry: try again",
        "sh: 1: Cannot fork",
        "  #  Assertion failed: (0) == (uv_thread_create(t.get(), start_thread, this))",
    ],
)
def test_classifies_host_process_limit_from_output(output: str) -> None:
    diagnosis = classify_terminal_failure(command="claude", exit_status=134, output=output)
    assert diagnosis == HOST_PROCESS_LIMIT
    assert diagnosis.category is ErrorCategory.HOST


@pytest.mark.parametrize("exit_status", [1, None])
def test_host_process_limit_output_matches_any_crash_status(exit_status: int | None) -> None:
    diagnosis = classify_terminal_failure(
        command="claude", exit_status=exit_status, output=_PROCESS_LIMIT_OUTPUT
    )
    assert diagnosis == HOST_PROCESS_LIMIT


# The gateway launcher's pane when its ``databricks --version`` check fails, as
# tmux captures it: the long line wraps and the exit banner is boxed.
_GATEWAY_VERSION_TIMEOUT_OUTPUT = (
    "ERROR Could not parse Databricks CLI version from `databricks --version` output:\n"
    "'<error reading version: Command '['/usr/local/bin/databricks', '--version']' timed\n"
    " out after 10 seconds>'\n"
    "\u256d\u2500 Error \u2500\u256e\n"
    "\u2502 Claude Code exited with code 1 \u2502\n"
    "Error: claude session failed to launch (exit code 1)\n"
)


@pytest.mark.parametrize(
    "output",
    [
        _GATEWAY_VERSION_TIMEOUT_OUTPUT,
        # The discovery probe timed out though a later sample printed a version.
        "ERROR Could not parse Databricks CLI\n version from `databricks --version` output:"
        " 'Databricks CLI v1.32.0'\nNo such file or directory",
    ],
)
def test_classifies_gateway_cli_version_check_failure(output: str) -> None:
    diagnosis = classify_terminal_failure(command="env", exit_status=1, output=output)
    assert diagnosis == GATEWAY_CLI_VERSION_CHECK_FAILED
    assert diagnosis.error_code == "gateway_cli_version_check_failed"
    assert diagnosis.category is ErrorCategory.HOST


def test_thread_creation_denied_by_permissions_is_not_a_process_limit() -> None:
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=None,
        output="pthread_create: Operation not permitted",
        exit_signal="SIGABRT",
    )
    assert diagnosis is not None
    assert diagnosis.title == "The agent CLI crashed"
    assert diagnosis.category is ErrorCategory.RUNNER


def test_classifies_host_process_limit_from_the_runners_own_refusal() -> None:
    # The pane only shows Claude Code's exit banner; the runner's refused spawn says why.
    diagnosis = classify_terminal_failure(
        command="env",
        exit_status=134,
        output="Claude Code exited with code 134",
        process_start_refused=True,
    )
    assert diagnosis == HOST_PROCESS_LIMIT


def test_a_clean_exit_is_not_a_process_limit_failure() -> None:
    assert (
        classify_terminal_failure(
            command="claude",
            exit_status=0,
            output=_PROCESS_LIMIT_OUTPUT,
            process_start_refused=True,
        )
        is None
    )


def test_pane_text_wins_over_the_runners_host_wide_refusal() -> None:
    diagnosis = classify_terminal_failure(
        command="claude",
        exit_status=1,
        output="Not logged in · Please run /login",
        process_start_refused=True,
    )
    assert diagnosis is not None
    assert diagnosis.title == "Agent isn't signed in"


@pytest.mark.parametrize(
    ("exit_status", "output", "title"),
    [
        (
            127,
            "bash: claude: command not found\nresource temporarily unavailable",
            "Agent command not found",
        ),
        (
            1,
            "EAGAIN while reading the config\nNot logged in · Please run /login",
            "Agent isn't signed in",
        ),
    ],
)
def test_specific_pane_error_wins_over_an_earlier_process_limit_message(
    exit_status: int, output: str, title: str
) -> None:
    diagnosis = classify_terminal_failure(command="claude", exit_status=exit_status, output=output)
    assert diagnosis is not None
    assert diagnosis.title == title


@pytest.mark.parametrize(
    ("exit_status", "exit_signal", "title"),
    [
        (137, None, "The agent CLI was killed"),
        (None, "SIGKILL", "The agent CLI was killed"),
        (143, None, "The agent CLI was stopped from outside Omnigent"),
        (None, "SIGTERM", "The agent CLI was stopped from outside Omnigent"),
        (134, None, "The agent CLI crashed"),
        (None, "SIGABRT", "The agent CLI crashed"),
        (None, "SIGSEGV", "The agent CLI crashed"),
    ],
)
def test_classifies_signal_exits(
    exit_status: int | None, exit_signal: str | None, title: str
) -> None:
    diagnosis = classify_terminal_failure(
        command="claude", exit_status=exit_status, output="", exit_signal=exit_signal
    )
    assert diagnosis is not None
    assert diagnosis.title == title
    assert diagnosis.category is ErrorCategory.RUNNER


def test_none_inputs_do_not_raise() -> None:
    assert classify_terminal_failure(command=None, exit_status=None, output=None) is None


def test_command_path_is_matched_by_basename() -> None:
    # A full path shouldn't defeat the (currently command-agnostic) matchers.
    diagnosis = classify_terminal_failure(
        command="/usr/local/bin/claude",
        exit_status=1,
        output=_ROOT_REFUSAL_OUTPUT,
    )
    assert isinstance(diagnosis, FailureDiagnosis)


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        (
            "API Error: Request rejected (429) · REQUEST_LIMIT_EXCEEDED: Exceeded "
            "workspace input tokens per minute rate limit for databricks-test-model. "
            "Work with your Databricks account team to request a higher FMAPI rate limit tier."
        ),
        "API Error: Request rejected (429)",
        'API Error: 429 {"error": {"type": "rate_limit_error"}}',
        "REQUEST_LIMIT_EXCEEDED: request throttled",
        "Rate limit exceeded",
        "rate-limit reached for this model",
        "rate limited",
        "rate-limited",
        "rate_limited",
        "HTTP 429",
        "HTTP/1.1 429",
        "status_code: 429",
        "Too Many Requests",
        'API Error: 429 {"error": {"code": "insufficient_quota"}}',
        "HTTP 429: billing_hard_limit_reached",
        "API Error: 429: Your credit balance is too low to access the API.",
    ],
)
def test_classifies_native_429_and_rate_limit_errors(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "rate_limit_exceeded"


def test_classifies_disabled_model_endpoint() -> None:
    message = (
        "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 0."
    )
    assert classify_native_turn_error("native_turn_error", message) == "model_endpoint_disabled"
    assert turn_error_display_message("model_endpoint_disabled", message) == (
        "The selected model endpoint is disabled because its configured rate limit is 0."
    )


@pytest.mark.parametrize(
    "message",
    [
        "Please run /login · API Error: 401 Endpoint example-model has a rate limit set to 0.",
        "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 0.1",
        "API Error: 403 Permission denied",
        (
            "Quoted: Please run /login · API Error: 403 Endpoint example-model "
            "has a rate limit set to 0."
        ),
        "API Error: 403 Endpoint example-model has a rate limit set to 0.1",
        "API Error: 403 rate limit set to 0",
        "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 01",
    ],
)
def test_does_not_classify_unrelated_disabled_endpoint_text(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


@pytest.mark.parametrize(
    "message",
    [
        "An unexpected error occurred",
        "provider auth command `helper` timed out after 20000 ms",
        "Authentication request timed out",
        "Tool request timed out",
        "Fatal error: application network permission was revoked",
        "Fatal error: application network policy is unavailable",
        "HTTP 401: currently experiencing high demand, which may cause temporary errors",
        "API Error: Request rejected (401) · UNAUTHENTICATED",
        "API Error: Request rejected (403) · PERMISSION_DENIED",
        (
            "API Error: Request rejected (403) · PERMISSION_DENIED: "
            "See rate_limit_error troubleshooting"
        ),
        "API Error: 401 Unauthorized. Previous request: rate limit exceeded.",
        "HTTP/1.1 403: See rate_limit_exceeded troubleshooting",
        "There's an issue with the selected model. It may not exist.",
        "You've hit your usage limit.",
        "Error loading model-429",
        "Request rejected (4290)",
    ],
)
def test_preserves_other_native_turn_errors(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


@pytest.mark.parametrize("code", ["workspace_missing", "invalid_input"])
def test_rate_limit_text_does_not_override_specific_failure_codes(code: str) -> None:
    assert classify_native_turn_error(code, "HTTP 429: rate limit exceeded") == code


_CONTENT_LENGTH_REJECTION = (
    '{"error_code":"BAD_REQUEST","message":"Server received a request which '
    "exceeds maximum allowed content length. RequestSize(bytes): 33967957, "
    'Limit(bytes): 33554432"}'
)


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        _CONTENT_LENGTH_REJECTION,
        (
            "Server received a request which exceeds maximum allowed content "
            "length. RequestSize(bytes): 33967957, Limit(bytes): 33554432"
        ),
    ],
)
def test_classifies_content_length_cap_rejection_as_context_overflow(
    code: str, message: str
) -> None:
    assert classify_native_turn_error(code, message) == "context_length_exceeded"


def test_content_length_text_without_sizes_stays_generic() -> None:
    message = "Server received a request which exceeds maximum allowed content length."
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


@pytest.mark.parametrize("code", ["codex_reauth_required", "workspace_missing"])
def test_content_length_text_does_not_override_specific_failure_codes(code: str) -> None:
    assert classify_native_turn_error(code, _CONTENT_LENGTH_REJECTION) == code


_REQUEST_SIZE_LIMIT_REJECTION = (
    '{"error_code":"BAD_REQUEST","message":"The request size exceeds the maximum '
    'allowed limit of 33554432 bytes. Please reduce the request size and try again."}'
)


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
def test_classifies_request_size_limit_wording_as_context_overflow(code: str) -> None:
    assert classify_native_turn_error(code, _REQUEST_SIZE_LIMIT_REJECTION) == (
        "context_length_exceeded"
    )


def test_request_size_rejection_displays_the_remedy_not_the_raw_body() -> None:
    assert (
        turn_error_display_message("context_length_exceeded", _REQUEST_SIZE_LIMIT_REJECTION)
        == REQUEST_SIZE_OVERFLOW_GUIDANCE
    )
    assert "Compact the conversation" in REQUEST_SIZE_OVERFLOW_GUIDANCE
    assert "start a new session" in REQUEST_SIZE_OVERFLOW_GUIDANCE


def test_other_turn_error_text_is_displayed_unchanged() -> None:
    message = "Codex ran into a model rejection."
    assert turn_error_display_message("codex_turn_error", message) == message


def test_sized_request_size_rejection_keeps_its_text() -> None:
    sized = (
        "exceeds maximum allowed content length. RequestSize(bytes): 33967957, "
        "Limit(bytes): 33554432"
    )
    assert turn_error_display_message("context_length_exceeded", sized) == sized


@pytest.mark.parametrize(
    "code",
    # Budget detection runs before the early-return guard, so it applies to
    # codex_reauth_required (old runners) as well as the two generic codes.
    ["native_turn_error", "codex_turn_error", "codex_reauth_required"],
)
@pytest.mark.parametrize(
    "message",
    [
        # Realistic AI-gateway budget exhaustion message (budget name/id synthetic).
        (
            'unexpected status 403 Forbidden: {"error_code":"PERMISSION_DENIED","message":'
            '"Budget \\"test-budget\\" (00000000-0000-0000-0000-000000000001) has reached'
            " its limit of $100. To continue, contact an admin to increase the budget or"
            ' use a different budget."}'
        ),
        # Realistic budget message with the old re-auth hint appended by older runners.
        (
            'unexpected status 403 Forbidden: {"error_code":"PERMISSION_DENIED","message":'
            '"Budget \\"test-budget\\" (00000000-0000-0000-0000-000000000001) has reached'
            " its limit of $100. To continue, contact an admin to increase the budget or"
            ' use a different budget."}\n\n'
            "If this looks like an auth issue, running `codex login` may help."
        ),
        # Minimal form — just the key phrase.
        "Budget X has reached its limit of $0.",
        # Claude Code's retry row, cut to an 80-column pane before the key phrase.
        'API Error: 403 Budget "example-budget" (00000000-0000-…',
        # The same row in a narrow pane, cut to Claude Code's 10-column minimum.
        "API Error: 403 Budge…",
        "API Error: 403 Budget…",
        "API Error: 403 Budget …",
        # Disabled per-user rate limit (rate limit is set to 0).
        (
            'unexpected status 403 Forbidden: {"error_code":"PERMISSION_DENIED",'
            '"message":"rate limit is set to 0 for user test@example.com"}'
        ),
    ],
)
def test_classifies_budget_exhausted(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "budget_exhausted"


# Claude Code's constant for a response that ended with stop_reason "max_tokens".
_RAW_OUTPUT_LIMIT_ERROR = (
    "API Error: Claude's response exceeded the 32000 output token maximum. "
    "To configure this behavior, set the CLAUDE_CODE_MAX_OUTPUT_TOKENS "
    "environment variable."
)


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        _RAW_OUTPUT_LIMIT_ERROR,
        # The constant without its "API Error: " prefix, at a raised limit.
        "Claude’s response exceeded the 64,000 output token maximum.",
        # The forwarder's category-only fallback when the StopFailure hook
        # carries no error_details.
        "Claude Code ended the turn with an API error (max_output_tokens).",
    ],
)
def test_classifies_output_limit_exceeded(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "output_limit_exceeded"


@pytest.mark.parametrize(
    "message",
    [
        # Mentions the cap without a response having exceeded it.
        "The model supports a 32000 output token maximum.",
        "Output tokens: 32000",
        # A request-parameter complaint names the field, not a cut-off reply.
        "API Error: 400 max_output_tokens must be at most 32000",
        # An unrelated limit that happens to share the rewrite's opening words.
        "Terminal output limit reached while capturing logs",
        f'The terminal previously printed "{_RAW_OUTPUT_LIMIT_ERROR}".',
        "The guide explains why the response exceeded the model's maximum output length.",
        "```text\nClaude Code ended the turn with an API error (max_output_tokens).\n```",
    ],
)
def test_output_limit_wording_alone_is_not_the_limit_error(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


@pytest.mark.parametrize("code", ["workspace_missing", "codex_reauth_required"])
def test_output_limit_text_does_not_override_specific_failure_codes(code: str) -> None:
    assert classify_native_turn_error(code, _RAW_OUTPUT_LIMIT_ERROR) == code


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
def test_bridge_output_limit_guidance_is_classified(code: str) -> None:
    """The classifier keys on the bridge's rewrite, so the two must move together."""
    from omnigent.harnesses.claude_native.bridge import _OUTPUT_TOKEN_LIMIT_REPLACEMENT

    assert classify_native_turn_error(code, _OUTPUT_TOKEN_LIMIT_REPLACEMENT) == (
        "output_limit_exceeded"
    )


def test_forwarder_output_limit_fallback_is_classified() -> None:
    """The forwarder's category-only StopFailure detail must stay classifiable."""
    from omnigent.harnesses.claude_native import forwarder
    from omnigent.harnesses.claude_native.bridge import ClaudeHookRecord

    record = ClaudeHookRecord(
        event_cursor=5,
        byte_offset=100,
        event_name="StopFailure",
        failure_category="max_output_tokens",
    )
    detail = forwarder._stop_failure_detail(record, session_id="conv_test")

    assert detail is not None
    assert classify_native_turn_error("native_turn_error", detail) == "output_limit_exceeded"


def test_genuine_reauth_codex_reauth_required_is_preserved() -> None:
    """A real auth failure under codex_reauth_required must not be reclassified."""
    message = (
        "401 Unauthorized: your login has expired.\n\n"
        "If this looks like an auth issue, running `codex login` may help."
    )
    assert classify_native_turn_error("codex_reauth_required", message) == "codex_reauth_required"


@pytest.mark.parametrize(
    ("message", "cause"),
    [
        (
            'Failed to authenticate. API Error: 403 Budget "team budget" '
            "(00000000-0000-0000-0000-000000000001) has reached its limit of $0",
            "budget",
        ),
        (
            'API Error: 403 {"error_code":"PERMISSION_DENIED",'
            '"message":"rate limit is set to 0 for user test@example.com"}',
            "usage limit",
        ),
        (
            'Please run /login · API Error: 403 {"error_code":403,"message":"Source IP '
            'address: 203.0.113.7 is blocked by Databricks IP ACL for workspace: 1234"}',
            "IP access list",
        ),
    ],
)
def test_describes_gateway_policy_refusals_that_sign_in_cannot_clear(
    message: str, cause: str
) -> None:
    guidance = describe_gateway_policy_refusal(message)

    assert guidance is not None
    assert "signing in again won't fix this" in guidance.lower()
    assert cause in guidance


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("codex_turn_error", _PROVIDER_AUTH_OUTPUT),
        ("codex_reauth_required", _PROVIDER_AUTH_OUTPUT + _CODEX_LOGIN_HINT),
    ],
)
def test_classifies_codex_provider_auth_failure(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "codex_provider_auth_failed"


@pytest.mark.parametrize("code", ["native_turn_error", "workspace_missing"])
def test_provider_auth_text_does_not_override_other_codes(code: str) -> None:
    assert classify_native_turn_error(code, _PROVIDER_AUTH_OUTPUT) == code


@pytest.mark.parametrize(
    "message", [_PROVIDER_AUTH_OUTPUT, _PROVIDER_AUTH_OUTPUT + _CODEX_LOGIN_HINT]
)
def test_codex_provider_auth_diagnosis_names_the_command_to_sign_in(message: str) -> None:
    diagnosis = diagnose_codex_provider_auth_failure(message)

    assert diagnosis == FailureDiagnosis(
        title="Codex couldn't get a model provider token",
        cause=(
            "The model provider's token command `isaac` failed on the host: Error: Could not "
            "get an AI DevTools access token. Run `isaac` to log in and try again."
        ),
        remediation="Run `isaac` on the host to sign in again, then send your message again.",
    )


@pytest.mark.parametrize(
    "failure",
    [
        "OSError: [Errno 28] No space left on device: '/tmp/token-helper-example'",
        "OSError: [Errno 122] Disk quota exceeded: '/tmp/token-helper-example'",
    ],
)
@pytest.mark.parametrize("hint", ["", _CODEX_LOGIN_HINT])
def test_codex_provider_auth_diagnosis_explains_exhausted_storage(failure: str, hint: str) -> None:
    message = (
        "provider auth command `isaac` exited with status exit status: 1: "
        "Traceback (most recent call last):\n"
        '  File "/opt/token-helper/bootstrap.py", line 10, in create_venv\n'
        f"    tempfile.mkdtemp()\n{failure}{hint}"
    )

    diagnosis = diagnose_codex_provider_auth_failure(message)

    assert diagnosis == FailureDiagnosis(
        title="Host storage is full",
        cause=f"The model provider's token command `isaac` failed on the host: {failure}",
        remediation=(
            "Free space or inodes on the affected host filesystem, or raise its disk quota, "
            "then send your message again."
        ),
        category=ErrorCategory.HOST,
    )


@pytest.mark.parametrize(
    ("message", "cause", "remediation"),
    [
        (
            "provider auth command `sh` exited with status exit status: 1: Error: not logged in\n",
            "The model provider's token command failed on the host: Error: not logged in",
            "Sign in to the model provider again on the host, then send your message again.",
        ),
        (
            "provider auth command `/opt/bin/isaac` failed to start: "
            "No such file or directory (os error 2)",
            "The model provider's token command `/opt/bin/isaac` couldn't be started on the "
            "host: No such file or directory (os error 2)",
            "Check that `/opt/bin/isaac` is installed and on PATH on the host, then send your "
            "message again.",
        ),
        (
            "provider auth command `isaac` timed out after 5000ms",
            "The model provider's token command `isaac` timed out on the host.",
            "Run `isaac` on the host to sign in again, then send your message again.",
        ),
        (
            "provider auth command `isaac` produced an empty token",
            "The model provider's token command `isaac` returned no usable token.",
            "Run `isaac` on the host to sign in again, then send your message again.",
        ),
    ],
)
def test_codex_provider_auth_diagnosis_covers_each_codex_outcome(
    message: str, cause: str, remediation: str
) -> None:
    diagnosis = diagnose_codex_provider_auth_failure(message)

    assert diagnosis is not None
    assert (diagnosis.cause, diagnosis.remediation) == (cause, remediation)


def test_codex_provider_auth_diagnosis_fits_its_labels() -> None:
    message = (
        f"provider auth command `{'isaac' * 40}` exited with status exit status: 1: "
        f"Error: {'token refresh failed ' * 30}"
    )
    diagnosis = diagnose_codex_provider_auth_failure(message)

    assert diagnosis is not None
    for field in (diagnosis.title, diagnosis.cause, diagnosis.remediation):
        assert field is not None
        assert len(field) <= 256
    assert diagnosis.cause.endswith("…")


@pytest.mark.parametrize(
    "message",
    [
        'Please run /login · API Error: 401 {"error_code":"UNAUTHENTICATED",'
        '"message":"Invalid Token"}',
        "Login expired · Please run /login",
        "API Error: 403 Forbidden",
    ],
)
def test_genuine_auth_failures_are_not_gateway_policy_refusals(message: str) -> None:
    assert describe_gateway_policy_refusal(message) is None


@pytest.mark.parametrize(
    "message",
    ["", "401 Unauthorized: your login has expired.", "auth command `isaac` exited"],
)
def test_codex_provider_auth_diagnosis_ignores_unrelated_errors(message: str) -> None:
    assert diagnose_codex_provider_auth_failure(message) is None


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        "API Error: Server error mid-response. The response above may be incomplete.",
        "Connection lost mid-response. The response above may be incomplete.",
        "connection lost mid-response",
        "API Error: The response stopped arriving. The response above may be incomplete.",
        "API Error: 503 Service Unavailable",
        "HTTP 500 Internal Server Error",
        "HTTP/1.1 502 Bad Gateway",
        "status_code: 504 Gateway Timeout",
        "API Error: 529",
        "The model is overloaded. Please retry your request.",
        "Selected model is at capacity. Please try a different model.",
        # The gateway's cancelled upstream call: Claude Code retries 503s, never 499.
        _GATEWAY_499_OUTPUT,
        "API Error: 499",
        "API Error: Request rejected (499) · CANCELLED",
        'unexpected status 499 Client Closed Request: {"error_code": "CANCELLED","message":""}',
        '{"error_code":"CANCELLED","message":""}',
        "Request timed out",
        "We’re currently experiencing high demand, which may cause temporary errors.",
    ],
)
def test_classifies_transient_upstream_errors(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "transient_upstream_error"


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        # User interrupts and client-side aborts are not gateway failures.
        "API Error: Request was aborted.",
        "Request was aborted.",
        "[Request interrupted by user]",
        "[Request interrupted by user for tool use]",
        "The operation was aborted",
        "Turn cancelled by the user",
        "Interrupted by user",
        # Only a 3-digit 499 status or the CANCELLED envelope counts.
        "Request rejected (4990)",
        "API Error: 4991",
        'API Error: 400 {"error_code":"INVALID_PARAMETER_VALUE","message":"query cancelled"}',
        "The response stopped arriving.",
        "API Error: The response stopped arriving. Retry the tool.",
        "Quoted: API Error: The response stopped arriving. The response above may be incomplete.",
        "API Error: The response stopped arriving. The response above may be incomplete. "
        "Cancelled.",
        "API Error: 401 The response stopped arriving. The response above may be incomplete.",
        "API Error: 403 The response stopped arriving. The response above may be incomplete.",
    ],
)
def test_interrupts_and_aborts_are_not_transient(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == code


@pytest.mark.parametrize("code", ["workspace_missing", "codex_reauth_required"])
def test_transient_messages_do_not_override_specific_failure_codes(code: str) -> None:
    assert classify_native_turn_error(code, _GATEWAY_499_OUTPUT) == code
    assert classify_native_turn_error(code, "Request timed out") == code
    assert (
        classify_native_turn_error(
            code,
            "API Error: The response stopped arriving. The response above may be incomplete.",
        )
        == code
    )
    assert (
        classify_native_turn_error(
            code, "Selected model is at capacity. Please try a different model."
        )
        == code
    )
    assert (
        classify_native_turn_error(
            code, "We’re currently experiencing high demand, which may cause temporary errors."
        )
        == code
    )


@pytest.mark.parametrize(
    "message",
    [
        # Deterministic failures must keep the generic, non-retryable code.
        "prompt is too long: 250000 tokens > 200000 maximum",
        "API Error: 400 · context_length_exceeded: maximum context window reached",
        "There's an issue with the selected model. It may not exist.",
        "API Error: Request rejected (404) · model not found",
        "API Error: Request rejected (401) · UNAUTHENTICATED",
        "API Error: Request rejected (403) · PERMISSION_DENIED",
    ],
)
def test_deterministic_native_errors_are_not_transient(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


def test_429_still_classifies_as_rate_limit_not_transient() -> None:
    assert (
        classify_native_turn_error("native_turn_error", "API Error: 429") == "rate_limit_exceeded"
    )


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [
        _CLIENT_UPDATE_OUTPUT,
        "inner executor error: " + _CLIENT_UPDATE_OUTPUT,
        "Claude Code 2.1.263 does not support this model; version 2.1.280 or newer is required",
        "does not support this model; version 3.0.0 or newer is required",
    ],
)
def test_classifies_client_update_required(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "client_update_required"


@pytest.mark.parametrize(
    "message",
    [
        "API Error: 400 INVALID_PARAMETER_VALUE: This model does not support image input.",
        "Claude Code 2.1.217 does not support this feature; version 2.1.280 or newer is required",
        "There's an issue with the selected model. It may not exist.",
        "Node.js 22.13.0 or newer is required",
    ],
)
def test_other_unsupported_model_errors_are_not_client_update(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"
    assert diagnose_client_update_required(message) is None


@pytest.mark.parametrize("code", ["workspace_missing", "codex_reauth_required"])
@pytest.mark.parametrize("message", [_CLIENT_UPDATE_OUTPUT, _CONTENT_POLICY_REFUSAL_OUTPUTS[0]])
def test_cli_refusal_text_does_not_override_specific_failure_codes(
    code: str, message: str
) -> None:
    assert classify_native_turn_error(code, message) == code


def test_client_update_diagnosis_names_both_versions_and_the_fix() -> None:
    diagnosis = diagnose_client_update_required(_CLIENT_UPDATE_OUTPUT)

    assert diagnosis is not None
    assert diagnosis.title == "Claude Code needs an update"
    assert "2.1.217" in diagnosis.cause
    assert "version 2.1.280 or newer" in diagnosis.cause
    assert diagnosis.remediation is not None
    assert "`claude update`" in diagnosis.remediation
    assert "on the host" in diagnosis.remediation
    assert diagnosis.category is ErrorCategory.CONFIG


def test_client_update_diagnosis_without_installed_version_still_names_required() -> None:
    diagnosis = diagnose_client_update_required(
        "does not support this model; version 3.0.0 or newer is required"
    )

    assert diagnosis is not None
    assert diagnosis.cause == (
        "Claude Code on the host doesn't support this model; version 3.0.0 or newer is required."
    )


def test_client_update_diagnosis_ignores_unrelated_errors() -> None:
    assert diagnose_client_update_required(_GATEWAY_499_OUTPUT) is None
    assert diagnose_client_update_required("") is None


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize("message", _CONTENT_POLICY_REFUSAL_OUTPUTS)
def test_classifies_content_policy_refusal(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "content_policy_refusal"
    assert diagnose_content_policy_refusal(message) is not None


def test_content_policy_refusal_diagnosis_explains_the_block_and_recovery() -> None:
    diagnosis = diagnose_content_policy_refusal(_CONTENT_POLICY_REFUSAL_OUTPUTS[0])

    assert diagnosis is not None
    assert diagnosis.title == "The model's safeguards blocked this message"
    assert "stays in this session's history" in diagnosis.cause
    assert diagnosis.remediation is not None
    assert "Start a new session" in diagnosis.remediation
    assert diagnosis.category is ErrorCategory.UPSTREAM


@pytest.mark.parametrize(
    "message",
    [
        "I can't help with this request right now.",
        "API Error: 400 Usage policy violation detected in tool schema",
        "The reply said the prompt appears to violate our Usage Policy, so I rephrased it.",
        "The terminal printed 'safeguards flagged this message' on an earlier turn.",
        *(
            f'The terminal previously printed "{message}".'
            for message in _CONTENT_POLICY_REFUSAL_OUTPUTS
        ),
        *(f'"{message}"' for message in _CONTENT_POLICY_REFUSAL_OUTPUTS),
        *(f"```text\n{message}\n```" for message in _CONTENT_POLICY_REFUSAL_OUTPUTS),
        _GATEWAY_499_OUTPUT,
        "",
    ],
)
def test_other_errors_are_not_content_policy_refusals(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) != "content_policy_refusal"
    assert diagnose_content_policy_refusal(message) is None


# Claude Code's StopFailure text when the model provider rejects its credentials, as the
# runner relays it: the token helper failed, or the gateway refused the token it got.
_PROVIDER_AUTH_REJECTIONS = (
    "Your apiKeyHelper script is failing · This usually means you need to re-authenticate "
    "with your provider · Run /status to see the script's error output",
    "API Error: 401 Credential was not sent or was of an unsupported type for this API. "
    "[ReqId: 00000000-0000-0000-0000-000000000000]\n\nOmnigent stopped Claude Code from "
    "retrying this rejected request (attempt 3 of 10).",
    # The same row cut short by a narrow pane.
    "API Error: 401 Creden…\n\nOmnigent stopped Claude Code from retrying this rejected "
    "request (attempt 3 of 10).",
    "API Error: 401 Invalid Token",
    "Please run /login · API Error: 403 Invalid access token. [ReqId: 0]",
    "Claude Code ended the turn with an API error (authentication_failed).",
)
# A provider's request validation rejecting a field, as Claude Code relays it.
_PROVIDER_INVALID_REQUESTS = (
    "Invalid 'input[312].call_id': string too long. Expected a string with maximum length "
    "64, but got a string with length 1024 instead.",
    "default_model: Extra inputs are not permitted",
    '{"message":"store: Extra inputs are not permitted"}',
    "API Error: 400 messages.3.content.0.marks: Extra inputs are not permitted",
    "Claude Code ended the turn with an API error (invalid_request).",
)


@pytest.mark.parametrize("code", ["native_turn_error"])
@pytest.mark.parametrize("message", _PROVIDER_AUTH_REJECTIONS)
def test_classifies_provider_auth_rejection(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "provider_auth_failed"


@pytest.mark.parametrize("code", ["native_turn_error"])
@pytest.mark.parametrize("message", _PROVIDER_INVALID_REQUESTS)
def test_classifies_provider_invalid_request(code: str, message: str) -> None:
    assert classify_native_turn_error(code, message) == "provider_invalid_request"


@pytest.mark.parametrize("message", [_PROVIDER_AUTH_REJECTIONS[0], _PROVIDER_INVALID_REQUESTS[0]])
def test_provider_rejection_text_does_not_override_specific_codes(message: str) -> None:
    assert classify_native_turn_error("required_terminal_exited", message) == (
        "required_terminal_exited"
    )


@pytest.mark.parametrize(
    "message",
    [
        # Unrecognized auth and request errors keep the generic code.
        "API Error: 403 Source IP address: 192.0.2.1 is blocked by IP ACL for workspace: 1",
        "Not logged in · Please run /login",
        # Model prose quoting the errors.
        *(
            f'The terminal printed "{message}".'
            for message in (_PROVIDER_AUTH_REJECTIONS[0], _PROVIDER_INVALID_REQUESTS[0])
        ),
    ],
)
def test_other_errors_are_not_provider_rejections(message: str) -> None:
    assert classify_native_turn_error("native_turn_error", message) == "native_turn_error"


@pytest.mark.parametrize(
    "model", ["system.ai.gpt-6-1-sol", "openai/example-model", "future-model-id"]
)
def test_codex_model_rejection_explains_how_to_fix_configuration(model: str) -> None:
    message = f"The '{model}' model is not supported when using Codex with a ChatGPT account."
    diagnosis = diagnose_codex_model_rejection(message)

    assert diagnosis is not None
    assert diagnosis.title == "Model unavailable with ChatGPT login"
    assert diagnosis.cause == message
    assert diagnosis.remediation is not None
    assert "model picker or /model" in diagnosis.remediation
    assert "another provider, configure it for Codex" in diagnosis.remediation
    assert "start a new session" in diagnosis.remediation
    assert diagnosis.category is ErrorCategory.CONFIG
    assert classify_native_turn_error("codex_turn_error", message) == "codex_turn_error"


@pytest.mark.parametrize(
    "message",
    [
        "",
        "The model is not supported by this provider.",
        "Your ChatGPT account has hit its usage limit.",
        "401 Unauthorized: please log in to your ChatGPT account.",
        _CLIENT_UPDATE_OUTPUT,
    ],
)
def test_codex_model_rejection_ignores_unrelated_errors(message: str) -> None:
    assert diagnose_codex_model_rejection(message) is None


@pytest.mark.parametrize(
    "message",
    [
        "There's an issue with the selected model (anthropic/claude-opus-4-8). "
        "It may not exist or you may not have access to it.",
        "inner executor error: There's an issue with the selected model "
        "(openai/example-model). It may not exist or you may not have access to it.",
        "There's an issue with the selected model. It may not exist.",
        # Claude Code's StopFailure category when its hook carries no error text.
        "Claude Code ended the turn with an API error (model_not_found).",
        # Anthropic's not-found body, forwarded verbatim by Pi.
        'Pi model error: 404 {"type":"error","error":{"type":"not_found_error",'
        '"message":"model: anthropic/claude-opus-4-8"}}',
        '404 {"type":"error","error":{"type":"invalid_request_error",'
        '"message": "model: claude-opus-4-8"}}',
        # OpenAI's rejection of an unknown or inaccessible model id.
        '404 {"error":{"message":"The model `gpt-5-nano` does not exist or you do not have '
        'access to it.","type":"invalid_request_error","param":null,"code":"model_not_found"}}',
        '{"error":{"message":"unknown model","code":"model_not_found"}}',
        "The model `gpt-5-nano` does not exist or you do not have access to it.",
    ],
)
def test_model_unavailable_explains_how_to_recover(message: str) -> None:
    diagnosis = diagnose_model_unavailable(message)

    assert diagnosis is not None
    assert diagnosis.title == "Model unavailable"
    assert diagnosis.cause == message.strip()
    assert diagnosis.remediation is not None
    assert "model picker" in diagnosis.remediation
    assert "/model" in diagnosis.remediation
    assert "different model" in diagnosis.remediation
    assert "access this model" in diagnosis.remediation
    assert diagnosis.category is ErrorCategory.CONFIG


@pytest.mark.parametrize(
    "message",
    [
        "",
        # A plain 404 is not necessarily a model mismatch; leave it unlabeled.
        "API Error: Request rejected (404) · model not found",
        "API Error: Request rejected (401) · UNAUTHENTICATED",
        "API Error: Request rejected (403) · PERMISSION_DENIED",
        "API Error: 429 rate limit exceeded",
        "Claude Code ended the turn with an API error (invalid_request).",
        "The AI gateway refused this turn because a spending budget is exhausted.",
        "The 'future-model' model is not supported when using Codex with a ChatGPT account.",
        _CLIENT_UPDATE_OUTPUT,
        # A 404 that does not name a model (e.g. a wrong base URL path).
        'Pi model error: 404 {"type":"error","error":{"type":"not_found_error",'
        '"message":"Not Found"}}',
        # Other provider statuses mentioning the model stay unlabeled.
        'Pi model error: 401 {"type":"error","error":{"type":"authentication_error",'
        '"message":"invalid x-api-key"}}',
        'Pi model error: 400 {"type":"error","error":{"type":"invalid_request_error",'
        '"message":"model: claude-opus-4-8 does not support the messages API"}}',
        'Pi model error: 429 {"type":"error","error":{"type":"rate_limit_error",'
        '"message":"model: claude-opus-4-8 is rate limited"}}',
        # The same prose about another resource is not a model mismatch.
        "Project abc does not exist or you do not have access to it.",
    ],
)
def test_model_unavailable_ignores_unrelated_errors(message: str) -> None:
    assert diagnose_model_unavailable(message) is None


_COMPACTION_PREFIX = (
    "Codex compacts this conversation on the previous model, gpt-6-astra, "
    "before switching to gpt-6-1-sol"
)


@pytest.mark.parametrize(
    ("code", "title", "cause_start", "remediation_start", "category"),
    [
        (
            "budget_exhausted",
            "gpt-6-astra is over its AI gateway budget",
            "The AI gateway refused a compaction request on gpt-6-astra: its budget is exhausted.",
            "Fork this session",
            ErrorCategory.USER,
        ),
        (
            "codex_turn_error",
            "Codex can't compact on gpt-6-astra",
            "gpt-6-astra rejected a compaction request. Codex retries it every turn",
            "Fork this session",
            ErrorCategory.UPSTREAM,
        ),
        (
            "rate_limit_exceeded",
            "Codex can't compact on gpt-6-astra right now",
            f"{_COMPACTION_PREFIX}, and that model is temporarily unavailable.",
            "Retry later",
            ErrorCategory.UPSTREAM,
        ),
        (
            "transient_upstream_error",
            "Codex can't compact on gpt-6-astra right now",
            f"{_COMPACTION_PREFIX}, and that model is temporarily unavailable.",
            "Retry later",
            ErrorCategory.UPSTREAM,
        ),
    ],
)
def test_codex_compaction_model_failure_names_both_models_and_the_way_out(
    code: str, title: str, cause_start: str, remediation_start: str, category: ErrorCategory
) -> None:
    diagnosis = diagnose_codex_compaction_model_failure(
        code, compaction_model="system.ai.gpt-6-astra", selected_model="system.ai.gpt-6-1-sol"
    )

    assert diagnosis.title == title
    assert diagnosis.cause.startswith(cause_start)
    assert "gpt-6-1-sol" in diagnosis.cause
    assert diagnosis.remediation is not None
    assert diagnosis.remediation.startswith(remediation_start)
    assert "fork" in diagnosis.remediation.lower()
    assert "continue on gpt-6-1-sol" in diagnosis.remediation
    # Only a budget can be raised; the other failures clear on their own or not at all.
    assert ("raise that budget" in diagnosis.remediation) is (code == "budget_exhausted")
    assert diagnosis.category is category


@pytest.mark.parametrize("code", ["budget_exhausted", "codex_turn_error", "rate_limit_exceeded"])
def test_codex_compaction_model_failure_cause_fits_its_label(code: str) -> None:
    """A reloaded card keeps the whole cause, even for long model names."""
    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN

    diagnosis = diagnose_codex_compaction_model_failure(
        code,
        compaction_model=f"system.ai.{'p' * 40}",
        selected_model=f"system.ai.{'s' * 40}",
    )

    assert len(diagnosis.cause) <= LABEL_VALUE_MAX_LEN


def test_compaction_model_failure_code_survives_its_budget_text() -> None:
    """A reloaded card keeps the code whose budget text names the previous model's limit."""
    message = 'unexpected status 403 Forbidden: Budget "example" has reached its limit of $100.'

    assert classify_native_turn_error("codex_turn_error", message) == "budget_exhausted"
    assert (
        classify_native_turn_error("codex_compaction_model_failed", message)
        == "codex_compaction_model_failed"
    )


@pytest.mark.parametrize(
    ("code", "expected_substring"),
    [
        ("required_terminal_exited", "terminal exited"),
        ("terminal_launch_failed", "couldn't be started"),
        ("runner_error", "setting up the turn"),
        ("runner_disconnected", "host dropped"),
        ("connection_error", "connection"),
        ("context_length_exceeded", "context window"),
        ("rate_limit_exceeded", "You can retry this turn"),
        ("model_endpoint_disabled", "configured rate limit is 0"),
        ("transient_upstream_error", "temporary error"),
        ("client_update_required", "too old for the selected model"),
        ("content_policy_refusal", "safeguards refused this message"),
        ("budget_exhausted", "budget"),
        ("output_limit_exceeded", "output length"),
        ("databricks_sign_in_pending", "Databricks sign-in"),
        ("agent_startup_pending", "still starting"),
        ("codex_thread_not_started", "never ran"),
        ("host_process_limit", "ran out of processes"),
        ("gateway_cli_version_check_failed", "Databricks CLI version"),
        ("codex_compaction_model_failed", "previous model"),
        ("codex_provider_auth_failed", "model provider's sign-in command"),
        ("provider_auth_failed", "didn't accept the agent's credentials"),
        ("provider_invalid_request", "rejected a request as invalid"),
        ("harness_not_configured", "isn't set up on the host"),
        ("claude_prompt_pending", "answer a prompt"),
        ("claude_terminal_not_ready", "didn't become ready"),
    ],
)
def test_describe_failure_code_known(code: str, expected_substring: str) -> None:
    description = describe_failure_code(code)
    assert description is not None
    assert expected_substring in description


@pytest.mark.parametrize("code", [None, "", "some_unknown_code"])
def test_describe_failure_code_unknown(code: str | None) -> None:
    assert describe_failure_code(code) is None
