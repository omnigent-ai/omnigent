"""Tests for :mod:`omnigent.onboarding.sandboxes.aca_sandbox` against a fake data plane."""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import httpx
import pytest

import omnigent.onboarding.sandboxes.aca_sandbox as aca_mod
from omnigent.onboarding.sandboxes.aca_sandbox import (
    API_VERSION,
    DEFAULT_AUTO_SUSPEND_S,
    TOKEN_SCOPE,
    AcaSandboxConfig,
    AcaSandboxLauncher,
)
from omnigent.onboarding.sandboxes.base import (
    DEFAULT_HOST_IMAGE,
    MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
    SandboxGoneError,
)

_PREFIX = "/subscriptions/sub-1/resourceGroups/rg-1/sandboxGroups/group-1"


@dataclass
class _Token:
    token: str


@dataclass
class _Credential:
    scopes: list[str] = field(default_factory=list)

    def get_token(self, scope: str) -> _Token:
        self.scopes.append(scope)
        return _Token("tok")


@dataclass
class _FakeDataPlane:
    """In-memory sandbox group answering the subset of the REST API the launcher uses."""

    sandboxes: dict[str, dict[str, Any]] = field(default_factory=dict)
    disk_images: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    exec_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    # States reported by successive GETs of a newly created or resumed sandbox.
    boot_states: list[str] = field(default_factory=lambda: ["Creating", "Running"])
    image_states: list[str] = field(default_factory=lambda: ["Importing", "Ready"])
    files: dict[str, bytes] = field(default_factory=dict)
    fail_status: dict[tuple[str, str], int] = field(default_factory=dict)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.params["api-version"] == API_VERSION
        assert request.headers["Authorization"] == "Bearer tok"
        path = request.url.path
        assert path.startswith(_PREFIX), path
        rest = path[len(_PREFIX) :]
        failure = self.fail_status.get((request.method, rest))
        if failure is not None:
            return httpx.Response(failure, text="boom")
        parts = rest.strip("/").split("/")
        if parts[0] == "diskimages":
            return self._disk_images(request, parts[1:])
        return self._sandboxes(request, parts[1:])

    def _disk_images(self, request: httpx.Request, parts: list[str]) -> httpx.Response:
        if request.method == "GET" and not parts:
            return httpx.Response(200, json={"value": list(self.disk_images.values())})
        if request.method == "POST":
            body = json.loads(request.content)
            image_id = f"img-{len(self.disk_images) + 1}"
            self.disk_images[image_id] = {
                "id": image_id,
                "labels": body["labels"],
                "source": body["source"],
                "status": {"state": "Importing"},
            }
            return httpx.Response(201, json=self.disk_images[image_id])
        image = self.disk_images[parts[0]]
        if self.image_states:
            image["status"] = {"state": self.image_states.pop(0)}
        return httpx.Response(200, json=image)

    def _sandboxes(self, request: httpx.Request, parts: list[str]) -> httpx.Response:
        if not parts:
            body = json.loads(request.content)
            sandbox_id = f"sb-{len(self.sandboxes) + 1}"
            self.sandboxes[sandbox_id] = {
                "id": sandbox_id,
                "state": "Creating",
                "body": body,
                "pending": list(self.boot_states),
            }
            return httpx.Response(201, json={"id": sandbox_id, "state": "Creating"})
        sandbox = self.sandboxes.get(parts[0])
        if sandbox is None:
            return httpx.Response(404, json={"error": {"code": "NotFound"}})
        action = parts[1] if len(parts) > 1 else None
        if request.method == "DELETE":
            del self.sandboxes[parts[0]]
            return httpx.Response(204)
        if request.method == "GET":
            if sandbox["pending"]:
                sandbox["state"] = sandbox["pending"].pop(0)
            return httpx.Response(200, json={"id": sandbox["id"], "state": sandbox["state"]})
        if action == "stop":
            sandbox["state"] = "Stopped"
            return httpx.Response(202)
        if action == "resume":
            sandbox["pending"] = ["Running"]
            return httpx.Response(202)
        if action == "files":
            self.files[request.url.params["path"]] = request.content
            return httpx.Response(200)
        assert action == "executeShellCommand"
        command = json.loads(request.content)["command"]
        for needle, result in self.exec_results.items():
            if needle in command:
                return httpx.Response(200, json=result)
        return httpx.Response(200, json={"exitCode": 0, "stdout": "", "stderr": ""})

    def execs(self) -> list[str]:
        """Inner shell commands of every exec, unwrapped from ``bash -lc``."""
        commands = []
        for request in self.requests:
            if request.url.path.endswith("/executeShellCommand"):
                wrapped = json.loads(request.content)["command"]
                commands.append(shlex.split(wrapped)[2])
        return commands


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aca_mod.time, "sleep", lambda _s: None)
    for name in (
        aca_mod.SUBSCRIPTION_ENV_VAR,
        aca_mod.DISK_IMAGE_ID_ENV_VAR,
        aca_mod.SANDBOX_ENV_PASSTHROUGH_ENV_VAR,
        aca_mod.HOST_IMAGE_ENV_VAR,
        MANAGED_KEEPALIVE_INTERVAL_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)


def _launcher(plane: _FakeDataPlane, **config: Any) -> AcaSandboxLauncher:
    settings: dict[str, Any] = {
        "subscription_id": "sub-1",
        "resource_group": "rg-1",
        "sandbox_group": "group-1",
        "region": "westus3",
        **config,
    }
    return AcaSandboxLauncher(
        config=AcaSandboxConfig(**settings),
        credential=_Credential(),
        transport=httpx.MockTransport(plane.handler),
    )


def test_prepare_imports_the_host_image_once_then_reuses_it() -> None:
    plane = _FakeDataPlane()
    first = _launcher(plane)
    first.prepare()

    assert list(plane.disk_images) == ["img-1"]
    imported = plane.disk_images["img-1"]
    assert imported["source"] == {"kind": "registry", "imageUrl": DEFAULT_HOST_IMAGE}
    assert imported["status"]["state"] == "Ready"
    # ACA answers the import POST only after pulling the image, well past a normal read.
    (import_request,) = [r for r in plane.requests if r.method == "POST"]
    assert import_request.extensions["timeout"]["read"] >= 10 * 60

    second = _launcher(plane)
    second.prepare()
    assert list(plane.disk_images) == ["img-1"]
    assert second.provision("managed-1") == "sb-1"
    assert plane.sandboxes["sb-1"]["body"]["sourcesRef"] == {"diskImage": {"id": "img-1"}}


def test_prepare_reports_a_failed_import() -> None:
    plane = _FakeDataPlane(image_states=["Failed"])

    with pytest.raises(click.ClickException, match=r"import of .* failed"):
        _launcher(plane).prepare()


def test_configured_disk_image_skips_import_and_provision_sends_the_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_KEY", "secret-value")
    plane = _FakeDataPlane()
    egress = {"defaultAction": "Deny", "rules": [{"host": "llm.example.com"}]}
    launcher = _launcher(
        plane,
        disk_image_id="img-pinned",
        cpu_millicores=4000,
        memory_mib=8192,
        disk_gib=80,
        auto_suspend_s=3600,
        env=("LLM_KEY",),
        egress_policy=egress,
        vnet_connection="vnet-1",
    )
    launcher.prepare()
    sandbox_id = launcher.provision("Managed Host_1")

    assert plane.disk_images == {}
    body = plane.sandboxes[sandbox_id]["body"]
    assert body == {
        "sourcesRef": {"diskImage": {"id": "img-pinned"}},
        "resources": {"cpu": "4000m", "memory": "8192Mi", "disk": "80Gi"},
        "lifecycle": {"autoSuspendPolicy": {"enabled": True, "interval": 3600, "mode": "Memory"}},
        "labels": {"omnigent-host": "managed-host-1"},
        "environment": {"LLM_KEY": "secret-value"},
        "egressPolicy": egress,
        "vnetConnectionName": "vnet-1",
    }
    assert launcher._credential.scopes[0] == TOKEN_SCOPE


def test_token_scope_is_configurable() -> None:
    plane = _FakeDataPlane()
    credential = _Credential()
    launcher = AcaSandboxLauncher(
        config=AcaSandboxConfig(
            subscription_id="sub-1",
            resource_group="rg-1",
            sandbox_group="group-1",
            region="westus3",
            disk_image_id="img-1",
            token_scope="https://management.azuredevcompute.io/.default",
        ),
        credential=credential,
        transport=httpx.MockTransport(plane.handler),
    )

    launcher.provision("managed-1")
    assert set(credential.scopes) == {"https://management.azuredevcompute.io/.default"}


def test_provision_deletes_a_sandbox_that_fails_to_start() -> None:
    plane = _FakeDataPlane(boot_states=["Creating", "StopFailed"])
    launcher = _launcher(plane, disk_image_id="img-1")

    with pytest.raises(click.ClickException, match="stopfailed"):
        launcher.provision("managed-1")
    assert plane.sandboxes == {}


@pytest.mark.parametrize("reserved", ["OMNIGENT_HOST_TOKEN", "OMNIGENT_HOST_ID"])
def test_env_passthrough_rejects_launch_identity_names(
    monkeypatch: pytest.MonkeyPatch, reserved: str
) -> None:
    monkeypatch.setenv(reserved, "x")

    with pytest.raises(click.ClickException, match="reserved"):
        _launcher(_FakeDataPlane(), disk_image_id="img-1", env=(reserved,)).prepare()


def test_env_passthrough_requires_the_variable_to_be_set() -> None:
    with pytest.raises(click.ClickException, match="not set"):
        _launcher(_FakeDataPlane(), disk_image_id="img-1", env=("MISSING_VAR_X",)).prepare()


def test_prepare_rejects_an_auto_suspend_shorter_than_two_keepalives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MANAGED_KEEPALIVE_INTERVAL_ENV_VAR, "600")

    with pytest.raises(click.ClickException, match="at least 1200s"):
        _launcher(_FakeDataPlane(), disk_image_id="img-1", auto_suspend_s=1199).prepare()
    _launcher(_FakeDataPlane(), disk_image_id="img-1", auto_suspend_s=1200).prepare()
    assert DEFAULT_AUTO_SUSPEND_S >= 1200


def test_prepare_names_missing_required_settings() -> None:
    launcher = AcaSandboxLauncher(
        config=AcaSandboxConfig(subscription_id="sub-1"), credential=_Credential()
    )

    with pytest.raises(click.ClickException, match=r"sandbox\.aca\.resource_group"):
        launcher.prepare()


def test_settings_fall_back_to_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(aca_mod.SUBSCRIPTION_ENV_VAR, "sub-1")
    monkeypatch.setenv(aca_mod.RESOURCE_GROUP_ENV_VAR, "rg-1")
    monkeypatch.setenv(aca_mod.SANDBOX_GROUP_ENV_VAR, "group-1")
    monkeypatch.setenv(aca_mod.REGION_ENV_VAR, "westus3")
    monkeypatch.setenv(aca_mod.DISK_IMAGE_ID_ENV_VAR, "img-env")
    plane = _FakeDataPlane()
    launcher = AcaSandboxLauncher(
        credential=_Credential(), transport=httpx.MockTransport(plane.handler)
    )

    launcher.prepare()
    launcher.provision("managed-1")

    assert plane.requests[0].url.host == "management.westus3.azuredevcompute.io"
    assert plane.sandboxes["sb-1"]["body"]["sourcesRef"]["diskImage"]["id"] == "img-env"


def test_run_wraps_commands_and_raises_on_failure_when_checked() -> None:
    plane = _FakeDataPlane(
        exec_results={"exit 3": {"exitCode": 3, "stdout": "out", "stderr": "bad thing"}}
    )
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")

    result = launcher.run(sandbox_id, "echo 'hi there'; exit 3", check=False)
    assert (result.returncode, result.stdout, result.stderr) == (3, "out", "bad thing")
    assert plane.execs() == ["echo 'hi there'; exit 3"]
    with pytest.raises(click.ClickException, match=r"(?s)exit 3.*bad thing"):
        launcher.run(sandbox_id, "exit 3")


def test_run_against_a_deleted_sandbox_is_gone() -> None:
    with pytest.raises(SandboxGoneError):
        _launcher(_FakeDataPlane(), disk_image_id="img-1").run("sb-missing", "true")


def test_put_writes_bytes_with_create_dirs(tmp_path: Path) -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")
    local = tmp_path / "w.tgz"
    local.write_bytes(b"\x00payload")

    launcher.put(sandbox_id, local, "/tmp/a/w.tgz")

    assert plane.files == {"/tmp/a/w.tgz": b"\x00payload"}
    upload = plane.requests[-1]
    assert upload.url.params["createDirs"] == "true"
    assert upload.headers["Content-Type"] == "application/octet-stream"


def test_start_host_stops_a_preserved_host_and_keeps_the_token_out_of_the_env() -> None:
    plane = _FakeDataPlane(exec_results={"printf %s": {"exitCode": 0, "stdout": "/root"}})
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")

    workspace = launcher.start_host(
        sandbox_id,
        token="launch-secret",
        host_id="host_1",
        host_name="managed-1",
        server_url="https://omnigent.example.com",
    )

    assert workspace == "/root/workspace"
    commands = plane.execs()
    assert "preserved omnigent host" in commands[0]
    assert "omnigent host --server https://omnigent.example.com" in commands[-1]
    assert "launch-secret" in commands[-1]
    assert "launch-secret" not in json.dumps(plane.sandboxes[sandbox_id]["body"])


def test_stop_resume_and_is_running_follow_the_sandbox_state() -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")
    assert launcher.is_running(sandbox_id) is True

    launcher.stop(sandbox_id)
    launcher.stop(sandbox_id)
    assert [r.url.path.rsplit("/", 1)[-1] for r in plane.requests].count("stop") == 1
    assert launcher.is_running(sandbox_id) is False

    launcher.resume(sandbox_id)
    assert launcher.is_running(sandbox_id) is True
    launcher.resume(sandbox_id)
    assert [r.url.path.rsplit("/", 1)[-1] for r in plane.requests].count("resume") == 1


def test_auto_suspended_idle_sandbox_resumes() -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")
    plane.sandboxes[sandbox_id]["state"] = "Idle"

    assert launcher.is_running(sandbox_id) is False
    launcher.resume(sandbox_id)
    assert plane.sandboxes[sandbox_id]["state"] == "Running"


def test_missing_sandbox_is_gone_for_resume_and_stop_and_deleted_for_terminate() -> None:
    launcher = _launcher(_FakeDataPlane(), disk_image_id="img-1")

    with pytest.raises(SandboxGoneError):
        launcher.resume("sb-missing")
    with pytest.raises(SandboxGoneError):
        launcher.stop("sb-missing")
    assert launcher.is_running("sb-missing") is False
    launcher.terminate("sb-missing")


def test_keep_alive_execs_and_soft_fails() -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")

    assert launcher.keep_alive(sandbox_id) is True
    assert plane.execs() == ["true"]
    plane.fail_status[("POST", f"/sandboxes/{sandbox_id}/executeShellCommand")] = 500
    assert launcher.keep_alive(sandbox_id) is False


def test_throttled_reads_are_retried() -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")
    calls = {"n": 0}
    original = plane.handler

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and calls["n"] == 0:
            calls["n"] += 1
            return httpx.Response(429, headers={"Retry-After": "1"})
        return original(request)

    launcher._aca()._http._transport = httpx.MockTransport(flaky)
    assert launcher.is_running(sandbox_id) is True


def test_forbidden_errors_name_the_required_role() -> None:
    plane = _FakeDataPlane()
    plane.fail_status[("POST", "/sandboxes")] = 403

    with pytest.raises(click.ClickException, match="SandboxGroup Data Owner"):
        _launcher(plane, disk_image_id="img-1").provision("managed-1")


def test_capabilities_are_managed_launch_with_resume() -> None:
    capabilities = AcaSandboxLauncher().capabilities

    assert capabilities.managed_launch and capabilities.resume_stopped
    assert capabilities.snapshot_restore and capabilities.git_clone_options
    assert not capabilities.cli_bootstrap
    assert not capabilities.resume_preserves_host


def test_config_rejects_unknown_keys_and_bad_env_names() -> None:
    with pytest.raises(ValueError, match="extra"):
        AcaSandboxConfig(subscription="sub-1")  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="pattern"):
        AcaSandboxConfig(env=("BAD-NAME",))
