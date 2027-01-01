"""Background title generation through isolated Claude Code print mode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile

from omnigent.debug_logging import runner_primary_session_id
from omnigent.runner.background_titles.service import (
    BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS,
    BackgroundTitleContext,
    build_background_title_instructions,
)
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR

_logger = logging.getLogger("omnigent.runner.background_titles.claude_native")


async def generate_background_title(context: BackgroundTitleContext) -> str | None:
    """Generate a title with an isolated Claude Code print-mode process."""
    from omnigent._platform import resolve_cli_binary
    from omnigent.claude_launcher import resolve_claude_launch
    from omnigent.harnesses.claude_native.bridge import (
        ClaudeNativeHookInterpreterMismatchError,
        validate_claude_hook_interpreter_compatibility,
    )
    from omnigent.harnesses.claude_native.main import (
        build_native_claude_terminal_env,
        resolve_native_claude_config,
    )
    from omnigent.runner.native.orchestration import _claude_terminal_env_unset

    try:
        claude_config = await asyncio.to_thread(resolve_native_claude_config, spec=None)
    except Exception:  # match the native terminal's auth fallback
        _logger.warning(
            "background Claude Code title could not resolve provider config; "
            "falling back to Claude Code's native login",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        claude_config = None
    effective_model = (
        context.title_model
        or context.spawn_env.get("HARNESS_CLAUDE_SDK_MODEL")
        or context.model_override
        or (claude_config.model if claude_config is not None else None)
    )
    if claude_config is not None and claude_config.require_model and not effective_model:
        # This route rejects the CLI's own default model, so the title could only fail.
        _logger.info(
            "background Claude Code title skipped: the gateway route has no served model",
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    args = [
        "--safe-mode",
        "--system-prompt",
        build_background_title_instructions(context.additional_instructions),
        "-p",
        f"<user_message>\n{context.prompt}\n</user_message>",
        "--tools",
        "",
        # The helper runs outside the session sandbox: never load the workspace's project or
        # local settings, whose credential helpers and env would run or apply on the host.
        "--setting-sources",
        "user",
        "--output-format",
        "text",
        "--no-session-persistence",
        "--effort",
        "low",
    ]
    if effective_model:
        args.extend(("--model", effective_model))
    settings: dict[str, object] = {}
    if claude_config is not None:
        if claude_config.api_key_helper:
            settings["apiKeyHelper"] = claude_config.api_key_helper
        if claude_config.model_overrides:
            settings["modelOverrides"] = claude_config.model_overrides
    if settings:
        args.extend(("--settings", json.dumps(settings)))

    command, launch_args = resolve_claude_launch("claude", args)
    if command == "claude":
        # Mirrors the check in _auto_create_claude_terminal: this bare
        # "claude" is resolved against this process's PATH by
        # create_subprocess_exec's env=... below, so validate the same
        # binary that will actually run. Degrades to a skipped title
        # (like the config-resolution fallback above) rather than raising,
        # since a background title is best-effort, not session-critical.
        resolved_claude = resolve_cli_binary("claude")
        if resolved_claude is not None:
            try:
                validate_claude_hook_interpreter_compatibility(resolved_claude)
            except ClaudeNativeHookInterpreterMismatchError:
                _logger.warning(
                    "background Claude Code title skipped: %s is Windows-native "
                    "under WSL and cannot run Omnigent's hook command",
                    resolved_claude,
                )
                return None
    # The helper is not the runner: keep the runner's control-plane credentials out of it.
    env = strip_runner_auth_secrets(os.environ)
    env.update(
        build_native_claude_terminal_env(
            claude_config, client_surface=context.spawn_env.get(CLIENT_SURFACE_ENV_VAR)
        )
    )
    for name in _claude_terminal_env_unset(claude_config):
        env.pop(name, None)

    # A fresh directory, not context.cwd: the session workspace is tenant-authored content and
    # this process is not sandboxed.
    with tempfile.TemporaryDirectory(prefix="omnigent-claude-title-") as title_cwd:
        process = await asyncio.create_subprocess_exec(
            command,
            *launch_args,
            cwd=title_cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS):
                stdout, stderr = await process.communicate()
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
            raise

    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        _logger.warning(
            "background Claude Code title failed returncode=%s detail=%s",
            process.returncode,
            detail[-1000:],
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return stdout.decode(errors="replace").strip()
