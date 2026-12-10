"""Declarative catalog of builtin ACP CLI harnesses.

One row here is one first-class harness backed by a vendor CLI that speaks the
Agent Client Protocol on stdio (the ``goose acp`` / ``qwen --acp`` family).
Rows are pure data; every registration a row needs derives from this table:

- registry entries (validity, module routing, aliases, picker label,
  capabilities, install spec, install keys): ``omnigent/harness_plugins.py``
- readiness: the generic install-key gate in
  ``omnigent/onboarding/harness_readiness.py`` (binary on PATH)
- setup steps and one-click installability:
  ``omnigent/onboarding/harness_install.py``
- spawn env: :func:`omnigent.runtime.workflow._build_acp_cli_spawn_env`
- dispatch: ``_build_spawn_env_from_spec`` in ``omnigent/runner/app.py``
- live e2e matrix exclusion:
  ``tests/e2e/omnigent/test_run_harness_without_agent_e2e.py``

Every row runs through the shared generic wrap
(``omnigent/inner/acp_harness.py``) and :class:`~omnigent.inner.acp_executor.
AcpExecutor` — the same code path a user-configured ``acp:<slug>`` agent uses.
To promote a new ACP-speaking vendor CLI to a builtin harness, add one row and
its docs; do not add a new inner module, registry entries, or a per-harness
spawn-env builder. Rows own their auth and model selection (``OWN_AUTH``): no
Omnigent credential or model override is wired, so a ``/model`` pick is
rejected up front rather than silently dropped.

The generic ACP spawn env is deny-by-default. Each row declares the variable
names its CLI needs in ``env_passthrough``. Spec declarations and the host owner's
``OMNIGENT_RUNNER_ENV_PASSTHROUGH`` can also grant specific names; unrelated
provider variables stay filtered. Vendors that read stored credentials from
disk (Devin, Grok's OAuth login) need no environment grant.

This module stays import-light (stdlib + :mod:`omnigent.harness_install_spec`)
so the registry, onboarding, and runner layers can all read it without cycles.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass

from omnigent.harness_install_spec import HarnessInstallSpec


@dataclass(frozen=True)
class AcpCliHarness:
    """One builtin ACP CLI harness, declared as pure data.

    :param install: Install + auth metadata (display label, binary, optional
        npm package or install hint, vendor login command). The ``binary`` is
        also the readiness gate and the spawn command's argv[0].
    :param args: Argv appended after the binary to start the CLI's ACP stdio
        server, e.g. ``("--acp",)`` or ``("agent", "stdio")``.
    :param aliases: Accepted alternate spellings, canonicalized to the row key.
    :param omnigent_mcp: Whether to offer Omnigent's MCP server in
        ``session/new``. Some vendor CLIs don't yet support session-scoped
        MCP and ignore ``mcpServers``, configuring MCP out of band instead
        (e.g. jcode reads ``~/.jcode/mcp.json``); set ``False`` for those so
        the server isn't advertised.
    :param env_passthrough: Environment variable *names* the vendor CLI reads
        for its own auth, e.g. ``("XAI_API_KEY",)``. The ACP spawn env is
        deny-by-default, so a key the row's ``auth_hint`` advertises is
        dropped before the CLI starts unless it is named here.
    :param forwards_model: Whether the spec's model reaches the CLI. Set it for a
        CLI that selects models over ACP (``session/set_model``); rows without it
        run the vendor's own default model.
    """

    install: HarnessInstallSpec
    args: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    omnigent_mcp: bool = True
    env_passthrough: tuple[str, ...] = ()
    forwards_model: bool = False

    @property
    def label(self) -> str:
        """Picker/display label, e.g. ``"Grok Build"``."""
        return self.install.display

    @property
    def binary(self) -> str:
        """The vendor CLI binary name, e.g. ``"grok"``."""
        return self.install.binary

    @property
    def login_command(self) -> str | None:
        """The vendor login command to show in setup steps, or ``None``."""
        if self.install.login_args is None:
            return None
        return shlex.join([self.binary, *self.install.login_args])


# Keyed by canonical harness id. Keep keys sorted; each row's registrations
# derive from here (see the module docstring for the full list).
ACP_CLI_HARNESSES: dict[str, AcpCliHarness] = {
    # Antigravity (Google's ``agy`` CLI) drives ``agy acp`` as a chat-only harness,
    # beside the ``antigravity-native`` TUI. Its wrap
    # (``omnigent.inner.antigravity_acp``) resolves the same Gemini setup as the
    # native harness, and falls back to agy's own Google sign-in.
    "antigravity-acp": AcpCliHarness(
        install=HarnessInstallSpec(
            "Antigravity ACP",
            "agy",
            None,
            login_args=("acp", "--login"),
            install_hint="curl -fsSL https://antigravity.google/cli/install.sh | bash",
            auth_hint=(
                "run `agy acp --login` (Google account), or add a Gemini API key or "
                "Databricks profile under omni setup → Antigravity"
            ),
            min_version="1.5.2",
        ),
        args=("acp",),
        aliases=("agy-acp",),
        forwards_model=True,
    ),
    # Grok Build (xAI's ``grok`` CLI) drives ``grok agent stdio``. Ships via a
    # curl installer (not npm) and authenticates through its own ``grok login``
    # (xAI OAuth, device-code capable) or ``XAI_API_KEY``; Omnigent stores no
    # credential.
    "grok": AcpCliHarness(
        install=HarnessInstallSpec(
            "Grok Build",
            "grok",
            None,
            login_args=("login", "--device-auth"),
            install_hint="curl -fsSL https://x.ai/cli/install.sh | bash",
            auth_hint=(
                "run `grok login --device-auth` (xAI OAuth) or forward XAI_API_KEY "
                "with `OMNIGENT_RUNNER_ENV_PASSTHROUGH=XAI_API_KEY`"
            ),
        ),
        args=("agent", "stdio"),
        aliases=("grok-build",),
        env_passthrough=("XAI_API_KEY",),
    ),
    # jcode (https://jcode.sh) drives ``jcode acp``. Ships via a curl
    # installer (not npm) and owns its provider/model config in
    # ``~/.jcode/config.toml``; Omnigent stores no credential. Its ACP server
    # ignores ``mcpServers`` in ``session/new`` (session-scoped MCP isn't
    # supported; MCP is configured in ``~/.jcode/mcp.json``), so the Omnigent
    # MCP server is not offered.
    "jcode": AcpCliHarness(
        install=HarnessInstallSpec(
            "Jcode",
            "jcode",
            None,
            install_hint="curl -fsSL https://jcode.sh/install | bash",
            auth_hint="configure a provider in ~/.jcode/config.toml",
        ),
        args=("acp",),
        omnigent_mcp=False,
    ),
}
