"""Environment for the subprocesses the runner starts itself (git, gh, glab, az).

These tools run in repositories that may be untrusted. A repo-local hook such as
``core.fsmonitor`` runs with the tool's environment, so the environment starts
from an allow-list rather than the runner's full environment. Runner auth
secrets are always removed.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

from omnigent.inner.agent_env import BASE_ALLOW_EXACT, BASE_ALLOW_PREFIXES
from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS

# Forge CLI tokens, passed only when a call needs them and the sandbox has not
# scrubbed them, e.g. a developer's own ``gh`` login outside a sandbox.
FORGE_TOKEN_ENV_NAMES: frozenset[str] = frozenset(
    {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST"}
)


def runner_subprocess_env(
    *,
    allow_exact: Iterable[str] = (),
    extra: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the environment for a runner-side tool subprocess.

    Keeps the base names and prefixes shared with the harness children (``PATH``,
    ``HOME``, proxy and CA settings, config directories), plus *allow_exact*.
    Runner auth secrets are always removed, even if a caller names them.

    :param allow_exact: Extra names this call needs, e.g. ``AZURE_CONFIG_DIR``.
    :param extra: Explicit variables added last, e.g. ``GIT_TERMINAL_PROMPT=0``.
    :param source: Environment to filter; defaults to ``os.environ``.
    :returns: A new environment mapping.
    """
    env_source = os.environ if source is None else source
    exact = BASE_ALLOW_EXACT | frozenset(allow_exact)
    env = {
        key: value
        for key, value in env_source.items()
        if key not in RUNNER_AUTH_SECRET_ENV_VARS
        and (key in exact or key.startswith(BASE_ALLOW_PREFIXES))
    }
    if extra:
        env.update(extra)
    return env
