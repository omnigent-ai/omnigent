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
5. **Approvals**: an admin policy can make genie ask before a command, file
   change, or MCP elicitation even under ``approvalPolicy: never``; those
   requests are shown as approval cards in the web UI and the answer is sent back.
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import AsyncIterator
from typing import Any

from omnigent._platform import resolve_cli_binary
from omnigent.inner.codex_executor import CodexElicitationHandler, CodexExecutor
from omnigent.inner.executor import ExecutorConfig, ExecutorEvent, Message, ToolSpec
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

# Env override for an explicit genie binary, mirroring codex's
# ``OMNIGENT_CODEX_PATH``. Set this when genie lives on a PATH the host daemon
# doesn't inherit.
_GENIE_PATH_ENV = "OMNIGENT_GENIE_PATH"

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


class GenieExecutor(CodexExecutor):
    """Drive the Genie Code CLI's ``app-server`` with genie's own configuration.

    Runs ``genie`` with a private ``GENIE_HOME`` seeded from the user's
    ``~/.genie``, and never sets a model, provider, or credential.
    """

    def __init__(self, **kwargs: Any) -> None:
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

    def _app_server_elicitation_handler(self) -> CodexElicitationHandler | None:
        return self._relay_approval

    async def _relay_approval(
        self, elicitation_id: str, params: ElicitationRequestParams
    ) -> ElicitationResult:
        """Show one genie approval request in the web UI; decline when no UI is attached."""
        handler = self._form_elicitation_handler
        if handler is None:
            return ElicitationResult(action="decline")
        if params.message.startswith("Codex "):
            params = params.model_copy(
                update={"message": "Genie " + params.message.removeprefix("Codex ")}
            )
        return await handler(elicitation_id, params)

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
