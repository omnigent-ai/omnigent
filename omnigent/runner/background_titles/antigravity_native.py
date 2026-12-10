"""Background title generation through isolated Antigravity (agy) print mode."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.debug_logging import runner_primary_session_id
from omnigent.errors import OmnigentError
from omnigent.runner.background_titles.service import (
    BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS,
    BackgroundTitleContext,
    build_background_title_instructions,
)
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR

if TYPE_CHECKING:
    from omnigent.spec.types import AgentSpec

_logger = logging.getLogger("omnigent.runner.background_titles.antigravity_native")


def _session_spec_model(spec: AgentSpec | None) -> str | None:
    """Return an explicit model configured on *spec*'s executor, if any."""
    if spec is None or spec.executor is None:
        return None
    model = spec.executor.model
    if isinstance(model, str) and model.strip():
        return model.strip()
    config = spec.executor.config
    if isinstance(config, dict):
        cfg_model = config.get("model")
        if isinstance(cfg_model, str) and cfg_model.strip():
            return cfg_model.strip()
    return None


def _resolve_agy_command(cwd: Path | None = None) -> str:
    """Resolve the configured or discovered ``agy`` executable path."""
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_command
    from omnigent.harnesses.antigravity_native.launch import agy_binary_path

    cfg = load_effective_config(workspace=cwd)
    configured = resolve_harness_command("antigravity-native", default="", explicit=None, cfg=cfg)
    if configured:
        return configured
    return agy_binary_path()


async def generate_background_title(context: BackgroundTitleContext) -> str | None:
    """Generate a title with an isolated ``agy --print`` process."""
    from omnigent.harnesses.antigravity_native.bridge import (
        MINIMAL_AGY_SETTINGS_OVERRIDES,
        agy_gemini_dir,
        agy_home_dir,
        ensure_agy_feedback_survey_disabled,
        seed_isolated_agy_home,
    )
    from omnigent.harnesses.antigravity_native.gateway import wrap_agy_gateway_launch
    from omnigent.harnesses.antigravity_native.launch import resolve_native_antigravity_launch
    from omnigent.inner import _proc

    requested_model = (
        context.title_model or context.model_override or _session_spec_model(context.session_spec)
    )
    try:
        agy_path = await asyncio.to_thread(_resolve_agy_command, context.cwd)
    except RuntimeError:
        _logger.warning(
            "background Antigravity title skipped: agy binary not found",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    try:
        launch = await asyncio.to_thread(resolve_native_antigravity_launch, model=requested_model)
    except OmnigentError:
        _logger.warning(
            "background Antigravity title could not resolve provider config",
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        return None

    with tempfile.TemporaryDirectory(
        prefix="omnigent-antigravity-title-",
        ignore_cleanup_errors=True,
    ) as temp_dir:
        temp_root = Path(temp_dir)
        bridge_dir = temp_root / "bridge"
        title_workdir = temp_root / "workspace"
        bridge_dir.mkdir(mode=0o700)
        title_workdir.mkdir()

        seed_env = await asyncio.to_thread(
            seed_isolated_agy_home,
            bridge_dir,
            trusted_workspace=title_workdir,
            minimal=True,
        )
        env = {**os.environ, **seed_env, **launch.extra_env}
        client_surface = context.spawn_env.get(CLIENT_SURFACE_ENV_VAR)
        if client_surface:
            env[CLIENT_SURFACE_ENV_VAR] = client_surface
        # Sync modelProvider in isolated settings.json before gateway wrapping so
        # API-key, Databricks gateway, and OAuth runs select the right backend.
        await asyncio.to_thread(
            ensure_agy_feedback_survey_disabled,
            agy_home_dir(bridge_dir),
            launch_env=env,
        )

        instructions = build_background_title_instructions(context.additional_instructions)
        prompt_text = (
            f"{instructions} Do not use tools.\n<user_message>\n{context.prompt}\n</user_message>"
        )
        argv = [
            agy_path,
            f"--gemini_dir={agy_gemini_dir(bridge_dir)}",
            "--output-format",
            "text",
            "--disable-slash-commands",
            "--sandbox",
            "--settings",
            json.dumps(MINIMAL_AGY_SETTINGS_OVERRIDES, sort_keys=True),
        ]
        if launch.model:
            argv.extend(("--model", launch.model))
        argv.extend(("-p", prompt_text))
        argv = wrap_agy_gateway_launch(argv, env)

        process = await asyncio.create_subprocess_exec(
            argv[0],
            *argv[1:],
            cwd=str(title_workdir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_proc.spawn_kwargs(),
        )
        _proc.remember_process_group(process)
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
                "background Antigravity title failed returncode=%s detail=%s",
                process.returncode,
                detail[-1000:],
                extra={"session_id": runner_primary_session_id()},
            )
            return None
        title = stdout.decode(errors="replace").strip()
        return title or None
