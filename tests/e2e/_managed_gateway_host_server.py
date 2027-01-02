"""Local managed sandbox whose owner has Databricks connected, for gateway launches.

Only cloud allocation and the owner's stored Databricks link are substituted:
the broker vends a fixed placeholder bearer for a local workspace. Registration,
the credential broker route, the host's connect flow, runner launch, the native
Claude Code terminal and model traffic are real.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from tests._helpers.live_server import terminate_process

PROVIDER = "test-gateway-host"
WORKSPACE_ENV = "OMNIGENT_E2E_WORKSPACE_URL"
ROOT_ENV = "OMNIGENT_E2E_GATEWAY_ROOT"
HOST_ENV_PREFIX = "OMNIGENT_E2E_HOST_ENV_"
# A placeholder, not a real credential: the local workspace accepts any bearer.
PLACEHOLDER_BEARER = "placeholder-broker-bearer"


class _LocalSandbox(SandboxHostLauncher):
    provider = PROVIDER

    def __init__(self, root: Path) -> None:
        self.root = root
        self.host: subprocess.Popen | None = None

    def prepare(self) -> None:
        pass

    def provision(self, name: str) -> str:
        (self.root / "workspace").mkdir(exist_ok=True)
        return name

    def start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        **kwargs,
    ) -> str:
        workspace = self.root / "workspace"
        # The host gets only the test's allowlisted environment, as a sandbox would.
        env = {
            key.removeprefix(HOST_ENV_PREFIX): value
            for key, value in os.environ.items()
            if key.startswith(HOST_ENV_PREFIX)
        }
        env.update(
            {
                HOST_ID_ENV_VAR: host_id,
                HOST_NAME_ENV_VAR: host_name,
                HOST_TOKEN_ENV_VAR: token,
                "IS_SANDBOX": "1",
            }
        )
        with (self.root / "host.log").open("ab") as log:
            self.host = subprocess.Popen(
                [sys.executable, "-m", "omnigent.host._daemon_entry", "--server", server_url],
                env=env,
                cwd=workspace,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        return str(workspace)

    def terminate(self, sandbox_id: str) -> None:
        terminate_process(self.host)


async def _connected_owner(user_id: str, **_kwargs) -> dict[str, object]:
    return {"token": PLACEHOLDER_BEARER, "workspace_host": os.environ[WORKSPACE_ENV]}


def main() -> None:
    import omnigent.server.app as server_app
    import omnigent.server.databricks_identity as databricks_identity
    from omnigent.cli import main as cli_main

    root = Path(os.environ[ROOT_ENV])
    launcher = _LocalSandbox(root)
    port = sys.argv[sys.argv.index("--port") + 1]
    deployment = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url=f"http://127.0.0.1:{port}",
            launcher_factory=lambda: launcher,
            provider=launcher.provider,
            token_ttl_s=3600,
        )
    )
    # The broker route binds its resolvers when the app is built.
    databricks_identity.resolve_databricks_credential = _connected_owner
    real_create_app = server_app.create_app

    def create_app(*args, **kwargs):
        kwargs["sandbox_config"] = deployment
        app = real_create_app(*args, **kwargs)
        # Stands in for the owner's stored Databricks link.
        app.state.databricks_store = object()
        return app

    server_app.create_app = create_app
    try:
        cli_main()
    finally:
        launcher.terminate("test")


if __name__ == "__main__":
    main()
