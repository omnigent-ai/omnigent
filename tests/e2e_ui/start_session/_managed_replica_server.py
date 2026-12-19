"""Real server replicas and a transparent, slice-keyed ingress for UI regressions.

Only the sandbox provider is local: it starts the real host CLI instead of a
cloud VM. Session creation, host/runner tunnels, dispatch, persistence and SSE
all use production code in separate processes. The ingress records traffic
without manufacturing API responses or stream events.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import StreamingResponse

from omnigent.onboarding.sandboxes.base import SandboxHostLauncher
from omnigent.onboarding.sandboxes.types import RepoWorkspace

SLICE_KEY = "x-databricks-omnigent-slice-key"
# Startup probes that always carry the browser's own key, never a host's.
_CLIENT_KEY_PATHS = frozenset({"/v1/info", "/v1/me"})
_HOP_HEADERS = {"host", "connection", "keep-alive", "transfer-encoding"}


def terminate(process: subprocess.Popen[bytes]) -> None:
    """Stop only a process group created by this test."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


class LocalManagedHost(SandboxHostLauncher):
    """Replace cloud allocation with a gated local host subprocess."""

    provider: ClassVar[str] = "modal"

    def __init__(
        self, root: Path, *, keyed_url: str, unkeyed_url: str, host_config: Path | None = None
    ) -> None:
        self.root = root
        self.keyed_url = keyed_url
        self.unkeyed_url = unkeyed_url
        # User config.yaml each sandbox host starts with, as a sandbox image would ship it.
        self.host_config = host_config
        self.gate = threading.Event()
        self.provisioning = threading.Event()
        # Set to make the next provision fail like a cloud allocation error.
        self.fail_provision = False
        self.processes: dict[str, subprocess.Popen[bytes]] = {}

    def prepare(self) -> None:
        pass

    def provision(self, name: str) -> str:
        self.provisioning.set()
        assert self.gate.wait(timeout=120), "browser never released sandbox provisioning"
        if self.fail_provision:
            raise RuntimeError("injected sandbox allocation failure")
        return name

    def start_host(
        self,
        sandbox_id: str,
        *,
        token: str,
        host_id: str,
        host_name: str,
        server_url: str,
        repos: Sequence[RepoWorkspace] = (),
        host_config: dict[str, object] | None = None,
        on_stage: Callable[[str], None] | None = None,
    ) -> str:
        assert not repos
        host = (host_config or {}).get("host")
        keyed = isinstance(host, dict) and host.get("slice_key_enabled") is True
        # Stands in for the ingress routing the host's tunnel by its key: a host
        # keyed by its id reaches B, an unkeyed one the default replica.
        url = self.keyed_url if keyed else self.unkeyed_url
        host_root = self.root / "sandboxes" / sandbox_id
        host_root.mkdir(parents=True, exist_ok=True)
        workspace = host_root / "workspace"
        workspace.mkdir(exist_ok=True)
        if self.host_config is not None:
            (host_root / "config").mkdir(exist_ok=True)
            (host_root / "config" / "config.yaml").write_text(self.host_config.read_text())
        if on_stage:
            on_stage("starting")
        with (host_root / "host.log").open("w") as log:
            self.processes[sandbox_id] = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "omnigent",
                    "host",
                    "--server",
                    url,
                    "--non-interactive",
                ],
                env={
                    **os.environ,
                    "OMNIGENT_CONFIG_HOME": str(host_root / "config"),
                    "OMNIGENT_DATA_DIR": str(host_root / "data"),
                    "OMNIGENT_HOST_ID": host_id,
                    "OMNIGENT_HOST_NAME": host_name,
                    "OMNIGENT_HOST_TOKEN": token,
                },
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        return str(workspace)

    def terminate(self, sandbox_id: str) -> None:
        ids = [sandbox_id] if sandbox_id else list(self.processes)
        for identifier in ids:
            process = self.processes.pop(identifier, None)
            if process is not None:
                terminate(process)


def replica_app(
    root: Path,
    replica: str,
    *,
    keyed_url: str,
    unkeyed_url: str,
    host_config: Path | None = None,
) -> tuple[FastAPI, LocalManagedHost]:
    """Build the product app with shared durable stores, never shared registries."""
    from omnigent.runtime import init
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import create_auth_provider
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.mcp_registry import build_mcp_registry_from_env
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    uri = f"sqlite:///{root / 'replicas.db'}"
    artifacts = LocalArtifactStore(str(root / "artifacts"))
    agents = SqlAlchemyAgentStore(uri)
    conversations = SqlAlchemyConversationStore(uri)
    files = SqlAlchemyFileStore(uri)
    cache = AgentCache(artifact_store=artifacts, cache_dir=root / f"cache-{replica}")
    init(
        agent_store=agents,
        conversation_store=conversations,
        file_store=files,
        artifact_store=artifacts,
        agent_cache=cache,
    )
    launcher = LocalManagedHost(
        root, keyed_url=keyed_url, unkeyed_url=unkeyed_url, host_config=host_config
    )
    control = APIRouter()

    @control.post("/provision/release")
    async def release() -> dict[str, bool]:
        launcher.gate.set()
        return {"released": True}

    @control.post("/provision/fail")
    async def fail_provision() -> dict[str, bool]:
        launcher.fail_provision = True
        return {"failing": True}

    @control.post("/host/stop")
    async def stop_host() -> dict[str, bool]:
        launcher.gate.set()
        await asyncio.to_thread(launcher.terminate, "")
        return {"stopped": True}

    @control.get("/state")
    async def state(host_id: str = "") -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "provisioning": launcher.provisioning.is_set(),
            "host_local": bool(host_id and app.state.host_registry.get(host_id)),
        }

    app = create_app(
        agent_store=agents,
        conversation_store=conversations,
        file_store=files,
        artifact_store=artifacts,
        agent_cache=cache,
        host_store=HostStore(uri),
        auth_provider=create_auth_provider(),
        permission_store=SqlAlchemyPermissionStore(uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
        project_store=SqlAlchemyProjectStore(uri),
        extra_routers=[(control, "/__test", ["test-control"])],
        mcp_registry=build_mcp_registry_from_env(uri),
        sandbox_config=ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url=unkeyed_url,
                token_ttl_s=3600,
                provider=launcher.provider,
                launcher_factory=lambda: launcher,
            )
        ),
    )

    return app, launcher


def ingress_app(replica_a: str, replica_b: str, *, strip_host_id: bool = False) -> FastAPI:
    """
    Forward host-keyed traffic to B and everything else to A, including SSE.

    The browser keys every request; its own random key, learned from its startup
    probes, stands for the client's replica, which here is A.

    With *strip_host_id*, a managed create loses its ``host_id`` and key, as
    one from a client that doesn't choose the id (the SDK, Slack).
    """
    exchanges: list[dict[str, Any]] = []
    client_keys: set[str] = set()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30, read=None), trust_env=False
        ) as client:
            app.state.upstream = client
            yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/__test/network")
    async def network() -> list[dict[str, Any]]:
        return exchanges

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def forward(request: Request, path: str) -> StreamingResponse:
        key = request.headers.get(SLICE_KEY)
        if key and request.url.path in _CLIENT_KEY_PATHS:
            client_keys.add(key)
        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k not in _HOP_HEADERS}
        if strip_host_id and request.method == "POST" and request.url.path == "/v1/sessions":
            content_type = request.headers.get("content-type", "")
            if content_type.startswith("multipart/form-data"):
                # A create carrying attachments sends its JSON as the
                # ``metadata`` part; re-encode the form without the id.
                form = await request.form()
                create = json.loads(str(form["metadata"]))
                create.pop("host_id", None)
                files = [
                    ("initial_files", (part.filename, await part.read(), part.content_type))
                    for part in form.getlist("initial_files")
                    if not isinstance(part, str)
                ]
                encoded = httpx.Request(
                    "POST", replica_a, data={"metadata": json.dumps(create)}, files=files
                )
                body = encoded.read()
                content_type = encoded.headers["content-type"]
            else:
                create = json.loads(body)
                create.pop("host_id", None)
                body = json.dumps(create).encode()
            key = None
            headers = {
                k: v
                for k, v in headers.items()
                if k.lower() not in {SLICE_KEY, "content-length", "content-type"}
            }
            headers["content-type"] = content_type
        host_keyed = bool(key) and key not in client_keys
        target = replica_b if host_keyed else replica_a
        record: dict[str, Any] = {
            "path": request.url.path,
            "method": request.method,
            "key": key,
            "replica": "b" if host_keyed else "a",
            "request": body.decode(errors="replace"),
            "status": None,
            "body": "",
            "closed": False,
        }
        exchanges.append(record)
        client = app.state.upstream
        upstream = await client.send(
            client.build_request(
                request.method,
                f"{target}/{path}",
                params=request.query_params,
                headers=headers,
                content=body,
            ),
            stream=True,
        )
        record["status"] = upstream.status_code

        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    record["body"] += chunk.decode(errors="replace")
                    yield chunk
            finally:
                record["closed"] = True
                await upstream.aclose()

        return StreamingResponse(
            chunks(),
            status_code=upstream.status_code,
            headers={k: v for k, v in upstream.headers.items() if k not in _HOP_HEADERS},
        )

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["a", "b", "ingress"])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--replica-a", required=True)
    parser.add_argument("--replica-b", required=True)
    parser.add_argument("--strip-host-id", action="store_true")
    # A sandbox host that keys by its id regardless of the launch (one whose
    # omnigent predates the per-launch setting, on a sharded mount).
    parser.add_argument("--legacy-host", action="store_true")
    # Shortens how long a message waits on an in-flight launch, so a test can
    # outlast it without holding provisioning for minutes.
    parser.add_argument("--message-launch-wait-s", type=float)
    # Shortens how long a submitted first message waits for its transcript receipt.
    parser.add_argument("--receipt-timeout-s", type=float)
    # A config.yaml under --root that each sandbox host starts with.
    parser.add_argument("--host-config", type=Path)
    args = parser.parse_args()
    if args.message_launch_wait_s is not None:
        import omnigent.server.managed_hosts as managed_hosts

        managed_hosts.MANAGED_LAUNCH_RENDEZVOUS_TIMEOUT_S = args.message_launch_wait_s
    if args.receipt_timeout_s is not None:
        import omnigent.server.startup_inputs as startup_inputs

        startup_inputs._RECEIPT_TIMEOUT_S = args.receipt_timeout_s
    launcher = None
    if args.role == "ingress":
        app = ingress_app(args.replica_a, args.replica_b, strip_host_id=args.strip_host_id)
    else:
        app, launcher = replica_app(
            args.root,
            args.role,
            keyed_url=args.replica_b,
            unkeyed_url=args.replica_b if args.legacy_host else args.replica_a,
            host_config=args.root / args.host_config if args.host_config else None,
        )
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")
    finally:
        if launcher is not None:
            launcher.gate.set()
            launcher.terminate("")


if __name__ == "__main__":
    main()
