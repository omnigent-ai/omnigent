"""Background title generation through isolated native Pi print mode."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.debug_logging import runner_primary_session_id
from omnigent.runner.background_titles.service import (
    BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS,
    BackgroundTitleContext,
    build_background_title_instructions,
)
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR

if TYPE_CHECKING:
    from omnigent.harnesses.pi_native.credentials import PiProviderConfig, _PiModelsConfig

_logger = logging.getLogger("omnigent.runner.background_titles.pi_native")


def _select_managed_model(
    provider: PiProviderConfig,
    rendered: _PiModelsConfig,
    selection: str | None,
) -> tuple[str, str]:
    """Resolve ``(provider_id, model_id)`` from a rendered managed Pi config."""
    from omnigent.harnesses.pi_native.credentials import (
        _default_model_provider_id,
        _split_pi_native_model_selection,
    )

    providers = rendered["providers"]
    selection_parts = (
        None if provider.inference_bound else _split_pi_native_model_selection(selection)
    )
    if selection_parts is not None:
        candidate_provider, candidate_model = selection_parts
        serving = [
            provider_id
            for provider_id, configured in providers.items()
            if any(model.get("id") == candidate_model for model in configured.get("models", []))
        ]
        if serving:
            provider_id = candidate_provider if candidate_provider in serving else serving[0]
            return provider_id, candidate_model
    return _default_model_provider_id(provider, rendered), provider.model


async def generate_background_title(context: BackgroundTitleContext) -> str | None:
    """Generate a title with an isolated native Pi print-mode process."""
    from click import ClickException

    from omnigent.harnesses.pi_native.auth_command import AUTH_DIR_ENV, AUTH_DIR_NAME
    from omnigent.harnesses.pi_native.bridge import pi_native_env_unset
    from omnigent.harnesses.pi_native.credentials import (
        PI_CODING_AGENT_DIR_ENV_VAR,
        pi_own_login_model_arg,
        resolve_pi_native_provider,
        write_pi_models_config,
    )
    from omnigent.harnesses.pi_native.main import resolve_pi_executable
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config
    from omnigent.inner import _proc
    from omnigent.inner.pi_gateway import pi_gateway_extension_args
    from omnigent.inner.terminal import terminal_pane_environment
    from omnigent.runner.native.orchestration import _pi_native_model_from_spec

    try:
        pi_command = await asyncio.to_thread(resolve_pi_executable)
    except ClickException:
        _logger.warning(
            "background native Pi title skipped: pi CLI not found",
            extra={"session_id": runner_primary_session_id()},
        )
        return None

    model = (
        context.title_model
        or context.model_override
        or _pi_native_model_from_spec(context.session_spec)
    )
    pi_binding = binding_for_harness(load_runtime_inference_config(), "pi-native")
    auth = context.session_spec.executor.auth if context.session_spec is not None else None
    try:
        if pi_binding is not None and auth is not None:
            provider = await asyncio.to_thread(resolve_pi_native_provider, model=model, auth=auth)
        else:
            provider = await asyncio.to_thread(resolve_pi_native_provider, model=model)
    except Exception:  # match the native terminal's provider fallback
        _logger.warning(
            "background native Pi title could not resolve provider config; "
            "falling back to Pi's native login",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        provider = None

    with tempfile.TemporaryDirectory(prefix="omnigent-pi-title-") as temp_dir:
        temp_root = Path(temp_dir)
        title_workdir = temp_root / "workspace"
        title_workdir.mkdir()

        env = terminal_pane_environment(
            inherit_env=True,
            env={},
            env_unset=pi_native_env_unset(os.environ),
        )

        provider_args: list[str] = []
        if provider is not None:
            agent_dir = temp_root / "pi-agent"
            rendered = provider.to_models_config(
                client_surface=context.spawn_env.get(CLIENT_SURFACE_ENV_VAR)
            )
            model_provider_id, selected_model = _select_managed_model(provider, rendered, model)
            await asyncio.to_thread(write_pi_models_config, agent_dir, provider, rendered)
            env[PI_CODING_AGENT_DIR_ENV_VAR] = str(agent_dir)
            if os.name == "posix" and any(
                config.get("apiKey", "").startswith("!")
                for config in rendered["providers"].values()
            ):
                env[AUTH_DIR_ENV] = str(agent_dir / AUTH_DIR_NAME)
            if provider.inference_bound:
                env["OMNIGENT_PI_INFERENCE_BOUND"] = "1"
            model_arg = (
                f"{model_provider_id}/{selected_model}"
                if "/" in selected_model
                else selected_model
            )
            provider_args.extend(["--provider", model_provider_id, "--model", model_arg])
            provider_args.extend(pi_gateway_extension_args(agent_dir, rendered))
        elif model:
            own_login_model = pi_own_login_model_arg(model)
            if own_login_model is not None:
                provider_args.extend(["--model", own_login_model])

        instructions = build_background_title_instructions(context.additional_instructions)
        args = [
            "-p",
            "--no-session",
            "--no-tools",
            "--no-extensions",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--no-mcp",
            "--offline",
            "--thinking",
            "low",
            *provider_args,
            "--system-prompt",
            instructions,
            "--append-system-prompt",
            "",
            "--",
            f"<user_message>\n{context.prompt}\n</user_message>",
        ]
        process = await asyncio.create_subprocess_exec(
            pi_command,
            *args,
            cwd=str(title_workdir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_proc.spawn_kwargs(),
        )
        try:
            async with asyncio.timeout(BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS):
                stdout, stderr = await process.communicate()
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                _proc.kill_tree(process)
            with contextlib.suppress(Exception):
                await process.wait()
            raise

        if process.returncode != 0:
            detail = stderr.decode(errors="replace").strip()
            _logger.warning(
                "background native Pi title failed returncode=%s detail=%s",
                process.returncode,
                detail[-1000:],
                extra={"session_id": runner_primary_session_id()},
            )
            return None
        title = stdout.decode(errors="replace").strip()
        return title or None
