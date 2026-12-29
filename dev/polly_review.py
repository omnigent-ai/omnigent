"""Run the unchanged Polly agent inside a disposable Linux process sandbox."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from omnigent.databricks_ai_gateway import ci_gateway_base_url, ci_request_tags
from omnigent.inner.credential_proxy import CredentialRewriteRule
from omnigent.inner.egress.controller import apply_egress_env, start_egress_proxy
from omnigent.inner.sandbox import SandboxPolicy, create_exec_launcher


def gateway_routes(base_url: str) -> tuple[str, list[str]]:
    """Allow only the model operations used by the native harnesses."""
    anthropic = urlsplit(ci_gateway_base_url(base_url, "anthropic"))
    codex = urlsplit(ci_gateway_base_url(base_url, "codex/v1"))
    if anthropic.port not in (None, 443):
        raise ValueError("The gateway must use TLS port 443")
    host = anthropic.hostname
    assert host is not None
    return host, [
        f"POST {host}{anthropic.path}/v1/messages",
        f"POST {host}{anthropic.path}/v1/messages?beta=true",
        f"POST {host}{anthropic.path}/v1/messages/count_tokens",
        f"POST {host}{anthropic.path}/v1/messages/count_tokens?beta=true",
        f"GET {host}{anthropic.path}/v1/models",
        f"GET {host}{anthropic.path}/v1/models?limit=1000",
        f"POST {host}{codex.path}/responses",
        f"GET {host}{codex.path}/models",
        f"GET {host}{codex.path}/models?client_version=*",
    ]


def model_request_guard(base_url: str) -> Callable[[str, str, int, str, bytes], bytes]:
    """The egress glob DSL treats '?' as a wildcard; pin literal query targets too."""
    hostname, routes = gateway_routes(base_url)
    allowed = {
        (route.split(" ", 1)[0], route.split(hostname, 1)[1])
        for route in routes
        if "*" not in route
    }

    metadata = urlsplit(ci_gateway_base_url(base_url, "codex/v1")).path + "/models"

    def validate(method: str, host: str, port: int, target: str, body: bytes) -> bytes:
        version_query = method == "GET" and re.fullmatch(
            re.escape(metadata + "?client_version=") + r"[0-9]+\.[0-9]+\.[0-9]+", target
        )
        if (
            host != hostname
            or port != 443
            or ((method, target) not in allowed and not version_query)
        ):
            raise PermissionError("Not an approved Polly model operation")
        return body

    return validate


def sandbox_environment(home: Path, base_url: str, synthetic: str) -> dict[str, str]:
    """Build an explicit environment; Actions control paths never enter the jail."""
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "LLM_API_KEY": synthetic,
        "DATABRICKS_BEARER": synthetic,
        "GATEWAY_BASE_URL": base_url,
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
    }
    for name in (
        "OMNIGENT_HEADLESS_TIMEOUT_S",
        "OMNIGENT_ANTHROPIC_MODEL",
        "OMNIGENT_ANTHROPIC_OPUS_MODEL",
        "OMNIGENT_OPENAI_MODEL",
    ):
        if name in os.environ:
            env[name] = os.environ[name]
    tags = ci_request_tags(strict=True)
    if not tags.get("pipeline"):
        raise ValueError("CI pipeline is required")
    env["OMNIGENT_CI_CONTEXT"] = json.dumps(tags)
    for name in (
        "OMNIGENT_ANTHROPIC_MODEL",
        "OMNIGENT_ANTHROPIC_OPUS_MODEL",
        "OMNIGENT_OPENAI_MODEL",
    ):
        if not env.get(name, "").strip():
            raise ValueError(f"Required model is missing: {name}")
    provider = {
        "kind": "gateway",
        "default": ["anthropic", "openai"],
        "anthropic": {
            "base_url": ci_gateway_base_url(base_url, "anthropic"),
            "api_key_ref": "env:LLM_API_KEY",
            "models": {
                "default": env["OMNIGENT_ANTHROPIC_MODEL"],
                "opus": env["OMNIGENT_ANTHROPIC_OPUS_MODEL"],
            },
        },
        "openai": {
            "base_url": ci_gateway_base_url(base_url, "codex/v1"),
            "api_key_ref": "env:LLM_API_KEY",
            "wire_api": "responses",
            "models": {"default": env["OMNIGENT_OPENAI_MODEL"]},
        },
    }
    (home / ".omnigent").mkdir(parents=True)
    (home / ".omnigent/config.yaml").write_text(
        json.dumps({"providers": {"databricks-gateway": provider}})
    )
    (home / ".databrickscfg").write_text(
        f"[default]\nhost = {base_url.removesuffix('/serving-endpoints')}\ntoken = {synthetic}\n"
    )
    return env


def harness_runtime() -> tuple[list[Path], list[str]]:
    """Expose installed CLI code, without mounting their host HOME or config."""
    roots: list[Path] = []
    bins: list[str] = [str(Path(sys.executable).parent)]
    for name in ("claude", "codex", "node"):
        binary = shutil.which(name)
        if binary is None:
            raise FileNotFoundError(f"Required Polly runtime is missing: {name}")
        path = Path(binary)
        resolved = path.resolve(strict=True)
        roots.extend([path, resolved])
        bins.append(str(path.parent))
        # npm launchers import sibling modules and bundled native executables.
        for parent in resolved.parents:
            if parent.name == "node_modules":
                roots.append(parent)
                break
    return roots, bins


@contextmanager
def contained_launcher(
    workspace: Path,
    home: Path,
    broker: Path,
    frozen: list[Path],
    env: dict[str, str],
    *,
    relay_port: int,
    socket_path: Path,
    runtime_roots: list[Path],
    logs: Path | None = None,
) -> Iterator[str]:
    """No host-proc fallback; mount only private state and immutable runtime code."""
    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[*frozen, *runtime_roots],
        write_roots=[workspace, home, broker, *([logs] if logs is not None else [])],
        write_files=[],
        allow_network=False,
        bind_host_proc=False,
        cwd_allow_hidden=["*"],
        cwd_hidden_scan_overflow="error",
        mask_scan_skip_roots=[broker],
        egress_relay_port=relay_port,
        egress_socket_path=str(socket_path),
        spawn_env_allowlist=list(env),
    )
    launcher = create_exec_launcher(sys.executable, policy, cwd=str(workspace))
    try:
        yield launcher
    finally:
        Path(launcher).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", required=True, type=Path)
    parser.add_argument("--diff", required=True, type=Path)
    parser.add_argument("--process-logs", required=True, type=Path)
    args = parser.parse_args()
    checkout = Path.cwd().resolve()
    base_url = os.environ["GATEWAY_BASE_URL"]
    host, rules = gateway_routes(base_url)
    runtime_roots, bins = harness_runtime()
    # Outside the disposable HOME so timeout/SIGKILL cannot erase diagnostics.
    logs = args.process_logs.absolute()
    logs.mkdir(mode=0o700)
    synthetic = "oa_cred_" + secrets.token_urlsafe(32)
    # This root itself is never mounted: only the disposable checkout/HOME and
    # broker capability are exposed. CA private keys stay in the host cache.
    with tempfile.TemporaryDirectory(prefix="polly-") as temporary:
        root = Path(temporary)
        workspace, home, broker = root / "checkout", root / "home", root / "broker"
        home.mkdir()
        broker.mkdir()
        subprocess.run(
            [
                "git",
                "clone",
                "--no-local",
                "--depth=1",
                "--no-checkout",
                str(checkout),
                str(workspace),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=120,
        )
        subprocess.run(
            ["git", "-C", str(workspace), "checkout", "--detach", "HEAD"],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=120,
        )
        env = sandbox_environment(home, base_url, synthetic)
        (home / ".omnigent/logs").symlink_to(logs, target_is_directory=True)
        env["PATH"] = os.pathsep.join([*bins, os.defpath])
        prompt = args.prompt.read_text()
        frozen = [args.diff.resolve(), args.prompt.resolve()]
        # Preserve the prompt's original absolute guidance paths as read-only
        # exceptions; the checkout and publishing scripts remain unreachable.
        for relative in (
            "docs/DATABASE_BEST_PRACTICES.md",
            "docs/EVENT_LOOP_BEST_PRACTICES.md",
            "dev/lint/lint_reference_policy.py",
        ):
            guidance_file = checkout / relative
            if guidance_file.exists():
                frozen.append(guidance_file)
        guidance = Path("/tmp/polly_database_best_practices.md")
        if guidance.exists():
            frozen.append(guidance)
        proxy = start_egress_proxy(
            rules=rules,
            tmpdir=broker,
            allow_private_destinations=False,
            require_auth=True,
            request_body_transform=model_request_guard(base_url),
            credential_rewrites=[
                CredentialRewriteRule(
                    host=host,
                    scheme="bearer",
                    real_secret=os.environ["LLM_API_KEY"],
                    synthetic=synthetic,
                    https_only=True,
                    required_tls_port=443,
                )
            ],
        )
        try:
            apply_egress_env(
                env,
                relay_port=proxy.relay_port,
                ca_bundle_path=proxy.ca_bundle_path,
                auth_token=proxy.auth_token,
            )
            with contained_launcher(
                workspace,
                home,
                broker,
                frozen,
                env,
                relay_port=proxy.relay_port,
                socket_path=proxy.socket_path,
                runtime_roots=runtime_roots,
                logs=logs,
            ) as launcher:
                result = subprocess.run(
                    [
                        launcher,
                        "-m",
                        "omnigent",
                        "run",
                        "examples/polly/",
                        "--harness",
                        os.environ["OMNIGENT_POLLY_HARNESS"],
                        "--model",
                        os.environ["OMNIGENT_POLLY_MODEL"],
                        "-p",
                        prompt,
                        "--no-session",
                    ],
                    cwd=workspace,
                    env=env,
                    close_fds=True,
                )
                raise SystemExit(result.returncode)
        finally:
            proxy.stop()


if __name__ == "__main__":
    main()
