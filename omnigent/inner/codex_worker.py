"""Fail-closed launch preparation for the stdio Codex worker."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .credential_proxy import CODEX_GATEWAY_TOKEN_ENV, prepare_credential_proxy_runtime
from .datamodel import CredentialProxySpec, OSEnvSpec
from .egress.controller import EgressProxyHandle, apply_egress_env, start_egress_proxy
from .egress.rules import parse_rules
from .model_signer import SignerReadiness
from .os_env import _build_credential_proxy_parent_env, build_helper_env
from .sandbox import (
    cleanup_private_tmpdir,
    create_exec_launcher,
    create_private_tmpdir,
    get_backend,
    harness_sandbox_preparation,
    resolve_sandbox,
    validate_harness_sandbox,
    with_additional_read_roots,
    with_additional_write_roots,
    with_spawn_env_allowlist,
)

_FRAMEWORK_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_CODEX_NPM_PACKAGE = "@openai/codex"
_CODEX_PLATFORM_PACKAGE = re.compile(r"@openai/codex-[a-z0-9]+-[a-z0-9]+")
BROKERED_CODEX_AUTH_COMMAND = f'printf %s "${CODEX_GATEWAY_TOKEN_ENV}"'
BROKERED_CODEX_ENV = "OMNIGENT_CODEX_BROKERED_GATEWAY"
BROKERED_CODEX_ALLOWED_ENV = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "TERM",
        "PYTHONUTF8",
        "OPENAI_MAX_RETRIES",
        "OPENAI_TIMEOUT",
        BROKERED_CODEX_ENV,
    }
)
_BROKERED_AUTH_SECRET_ENV = frozenset(
    {
        "DATABRICKS_BEARER",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_CODEX_TOKEN",
        "DATABRICKS_TOKEN",
        "OPENAI_API_KEY",
    }
)


def _package_manifest(package_root: Path) -> dict[str, object]:
    try:
        manifest = json.loads((package_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _codex_install_roots(codex_path: str) -> list[Path]:
    """Return the directories holding Codex's resolved entry point and native runtime."""
    entry_point = Path(codex_path).resolve(strict=False)
    package_root = next((p for p in entry_point.parents if (p / "package.json").is_file()), None)
    manifest = _package_manifest(package_root) if package_root is not None else {}
    declared_bins = manifest.get("bin")
    declared_entry = declared_bins.get("codex") if isinstance(declared_bins, dict) else None
    if (
        package_root is None
        or manifest.get("name") != _CODEX_NPM_PACKAGE
        or not isinstance(declared_entry, str)
        or (package_root / declared_entry).resolve(strict=False) != entry_point
    ):
        return [entry_point.parent]
    roots = [package_root]
    platform_packages = manifest.get("optionalDependencies")
    if not isinstance(platform_packages, dict):
        return roots
    # Like Node, look for each platform package nested in or hoisted above the Codex package.
    search_dirs = [
        directory / "node_modules"
        for directory in (package_root, *package_root.parents)
        if directory.name != "node_modules"
    ]
    for platform_package in filter(_CODEX_PLATFORM_PACKAGE.fullmatch, platform_packages):
        for search_dir in search_dirs:
            candidate = (search_dir / platform_package).resolve(strict=False)
            if _package_manifest(candidate).get("name") in (_CODEX_NPM_PACKAGE, platform_package):
                roots.append(candidate)
                break
    return roots


@dataclass
class CodexWorkerLaunch:
    """Prepared worker executable and its owned launcher file."""

    launch_path: str
    sandboxed: bool
    allow_network: bool = True
    _owned_launcher: Path | None = None
    _egress_handle: EgressProxyHandle | None = None
    _egress_tmpdir: Path | None = None

    def close(self) -> None:
        """Release the generated launcher and generic egress relay."""
        launcher = self._owned_launcher
        self._owned_launcher = None
        if launcher is not None:
            with contextlib.suppress(OSError):
                launcher.unlink()
        handle = self._egress_handle
        self._egress_handle = None
        if handle is not None:
            handle.stop()
        tmpdir = self._egress_tmpdir
        self._egress_tmpdir = None
        cleanup_private_tmpdir(tmpdir)


def prepare_codex_catalog_probe(
    *,
    codex_path: str,
    cwd: Path,
    codex_home: Path,
    os_env: OSEnvSpec | None,
    spawn_env_names: Sequence[str],
) -> CodexWorkerLaunch:
    """Prepare a network-denied launcher for ``codex debug models --bundled``."""
    if os_env is None or (os_env.sandbox is not None and os_env.sandbox.type == "none"):
        raise OSError("brokered Codex catalog probe requires an active sandbox")
    with harness_sandbox_preparation():
        policy = resolve_sandbox(os_env, cwd)
        if not policy.active:
            raise OSError("brokered Codex catalog probe requires an active sandbox")

        policy = with_additional_read_roots(
            policy, [*_codex_install_roots(codex_path), _FRAMEWORK_PACKAGE_ROOT]
        )
        policy = with_additional_write_roots(policy, [codex_home])
        policy = replace(
            policy,
            allow_network=False,
            egress_relay_port=None,
            egress_socket_path=None,
        )
        policy = with_spawn_env_allowlist(policy, spawn_env_names)
        backend = get_backend(policy.backend_type)
        # The launcher re-execs this interpreter and then execs Codex as its target.
        probe_argv = [sys.executable, "-c", "pass"]
        if backend.wrap_launcher_argv(probe_argv, policy, cwd, target=codex_path) == probe_argv:
            raise OSError(
                f"Sandbox backend {policy.backend_type!r} cannot contain the Codex catalog probe"
            )
        launcher = Path(create_exec_launcher(codex_path, policy, cwd=str(cwd)))
        return CodexWorkerLaunch(
            launch_path=str(launcher),
            sandboxed=True,
            allow_network=False,
            _owned_launcher=launcher,
        )


def prepare_codex_worker(
    *,
    codex_path: str,
    cwd: Path,
    codex_home: Path,
    skills_dir: Path | None = None,
    os_env: OSEnvSpec | None,
    spawn_env_names: Sequence[str],
    signer_readiness: SignerReadiness | None = None,
    worker_env: MutableMapping[str, str] | None = None,
) -> CodexWorkerLaunch:
    """Prepare a contained worker or propagate the containment failure."""
    brokered_gateway = worker_env is not None and worker_env.get(BROKERED_CODEX_ENV) == "1"
    if os_env is not None:
        with harness_sandbox_preparation():
            validate_harness_sandbox(
                os_env,
                "Codex",
                cwd=cwd,
                supports_egress_rules=True,
                supports_credential_proxy=brokered_gateway,
            )
    if os_env is None or (os_env.sandbox is not None and os_env.sandbox.type == "none"):
        if signer_readiness is not None or brokered_gateway:
            raise OSError("brokered Codex worker requires an active sandbox")
        return CodexWorkerLaunch(launch_path=codex_path, sandboxed=False)
    sandbox_spec = os_env.sandbox
    if signer_readiness is not None and sandbox_spec is not None and sandbox_spec.egress_rules:
        raise ValueError(
            "signer-backed Codex does not support os_env.sandbox.egress_rules; "
            "brokered sessions are model-only"
        )

    with harness_sandbox_preparation():
        policy = resolve_sandbox(os_env, cwd)
        if not policy.active:
            raise OSError("Codex worker requires an active sandbox for the requested policy")

    if signer_readiness is not None and worker_env is None:
        raise ValueError("signer-backed Codex worker requires an owned worker environment")
    egress_rules = (
        list(sandbox_spec.egress_rules or [])
        if signer_readiness is None and sandbox_spec is not None
        else []
    )
    if egress_rules and worker_env is None:
        raise ValueError("egress-filtered Codex worker requires an owned worker environment")
    broker_proxy: CredentialProxySpec | None = None
    if brokered_gateway:
        if sandbox_spec is None or sandbox_spec.credential_proxy is None or not egress_rules:
            raise ValueError("brokered Codex gateway requires credential_proxy and egress rules")
        bindings = [
            entry
            for entry in sandbox_spec.credential_proxy.entries
            if CODEX_GATEWAY_TOKEN_ENV in entry.inject_env
        ]
        if (
            len(bindings) != 1
            or bindings[0].scheme != "bearer"
            or bindings[0].inject_env != [CODEX_GATEWAY_TOKEN_ENV]
        ):
            raise ValueError("brokered Codex gateway requires one bearer token binding")
        source = bindings[0].source
        if source.kind not in ("file", "unix_socket") or source.refresh_interval_seconds is None:
            raise ValueError("brokered Codex gateway requires a renewable file/socket source")
        host_rules = [
            rule for rule in parse_rules(egress_rules) if rule._host_matches(bindings[0].host)
        ]
        if len(host_rules) != 1 or (
            host_rules[0].host_pattern != bindings[0].host
            or host_rules[0].methods != frozenset({"POST"})
            or not host_rules[0].path_pattern.endswith("/responses")
            or "*" in host_rules[0].path_pattern
        ):
            raise ValueError("brokered Codex gateway requires one exact POST Responses route")
        broker_proxy = CredentialProxySpec(entries=bindings)

    with harness_sandbox_preparation():
        policy = with_additional_read_roots(
            policy, [*_codex_install_roots(codex_path), _FRAMEWORK_PACKAGE_ROOT]
        )
        if skills_dir is not None:
            policy = with_additional_read_roots(policy, [skills_dir])
        policy = with_additional_write_roots(policy, [codex_home])
        if signer_readiness is not None:
            if signer_readiness.ca_bundle_path.parent != signer_readiness.socket_path.parent:
                raise ValueError("signer relay and public CA must share one public directory")
            policy = with_additional_read_roots(policy, [signer_readiness.ca_bundle_path.parent])

    staged_env = dict(worker_env) if worker_env is not None else None
    if brokered_gateway and staged_env is not None:
        for key in tuple(staged_env):
            if key not in BROKERED_CODEX_ALLOWED_ENV:
                staged_env.pop(key, None)
        staged_env["HOME"] = str(codex_home)
        staged_env["CODEX_HOME"] = str(codex_home)
        staged_env["CFFIXED_USER_HOME"] = str(codex_home)
        staged_env["CODEX_SQLITE_HOME"] = str(codex_home)
        for name in ("TMPDIR", "TMP", "TEMP"):
            staged_env[name] = str(codex_home)
    if signer_readiness is not None:
        assert staged_env is not None
        for key in _BROKERED_AUTH_SECRET_ENV:
            staged_env.pop(key, None)
        for key in ("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            staged_env.pop(key, None)
        apply_egress_env(
            staged_env,
            relay_port=signer_readiness.relay_port,
            ca_bundle_path=signer_readiness.ca_bundle_path,
            auth_token=None,
        )
        staged_env["OPENAI_API_KEY"] = signer_readiness.placeholder
        # Model traffic is enabled only through the trusted signer relay.
        policy = replace(
            policy,
            allow_network=False,
            egress_relay_port=signer_readiness.relay_port,
            egress_socket_path=str(signer_readiness.socket_path),
        )

    with harness_sandbox_preparation():
        backend = get_backend(policy.backend_type)
        probe_argv = [sys.executable, "-c", "pass"]
        wrapped_argv = backend.wrap_launcher_argv(
            probe_argv,
            policy,
            cwd,
            target=codex_path,
        )
        if wrapped_argv == probe_argv:
            raise OSError(
                f"Sandbox backend {policy.backend_type!r} cannot contain the Codex worker at spawn"
            )

    egress_handle: EgressProxyHandle | None = None
    egress_tmpdir: Path | None = None
    launcher: Path | None = None
    try:
        if egress_rules:
            assert staged_env is not None
            assert sandbox_spec is not None
            for key in ("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
                staged_env.pop(key, None)
            with harness_sandbox_preparation():
                egress_tmpdir = create_private_tmpdir()
                policy = with_additional_write_roots(policy, [egress_tmpdir])
            credential_runtime = None
            if brokered_gateway:
                assert broker_proxy is not None
                parent_env = _build_credential_proxy_parent_env(
                    helper_env=build_helper_env(os.environ, policy),
                    parent_env=os.environ,
                    spec=broker_proxy,
                )
                credential_runtime = prepare_credential_proxy_runtime(
                    broker_proxy,
                    parent_env=parent_env,
                    sandbox=policy,
                    cwd=cwd,
                )
                if CODEX_GATEWAY_TOKEN_ENV not in credential_runtime.helper_env_updates:
                    raise ValueError("brokered Codex gateway token placeholder is unavailable")
                staged_env.update(credential_runtime.helper_env_updates)
            with harness_sandbox_preparation():
                egress_handle = start_egress_proxy(
                    rules=egress_rules,
                    tmpdir=egress_tmpdir,
                    allow_private_destinations=sandbox_spec.egress_allow_private_destinations,
                    require_auth=brokered_gateway,
                    credential_rewrites=(
                        credential_runtime.rewrites if credential_runtime is not None else None
                    ),
                )
                apply_egress_env(
                    staged_env,
                    relay_port=egress_handle.relay_port,
                    ca_bundle_path=egress_handle.ca_bundle_path,
                    auth_token=egress_handle.auth_token if brokered_gateway else None,
                )
                policy = replace(
                    policy,
                    allow_network=False,
                    egress_relay_port=egress_handle.relay_port,
                    egress_socket_path=str(egress_handle.socket_path),
                )

        # Compute this after proxy variables are staged so the sandbox does
        # not prune HTTP_PROXY or the CA bundle variables at exec time.
        with harness_sandbox_preparation():
            policy = with_spawn_env_allowlist(
                policy,
                list(staged_env) if staged_env is not None else spawn_env_names,
            )
            launcher = Path(create_exec_launcher(codex_path, policy, cwd=str(cwd)))

        if staged_env is not None and worker_env is not None:
            worker_env.clear()
            worker_env.update(staged_env)
        return CodexWorkerLaunch(
            launch_path=str(launcher),
            sandboxed=True,
            allow_network=policy.allow_network,
            _owned_launcher=launcher,
            _egress_handle=egress_handle,
            _egress_tmpdir=egress_tmpdir,
        )
    except BaseException:
        if launcher is not None:
            with contextlib.suppress(OSError):
                launcher.unlink()
        if egress_handle is not None:
            egress_handle.stop()
        cleanup_private_tmpdir(egress_tmpdir)
        raise
