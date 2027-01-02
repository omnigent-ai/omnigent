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
import omnigent.server.feature_flags as feature_flags_mod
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
from omnigent.server.feature_flags import Feature, FeatureFlags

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
    fail_body: str = "boom"
    # Each disk-image list page links to another; models a group too large to scan.
    endless_image_pages: bool = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.params["api-version"] == API_VERSION
        assert request.headers["Authorization"] == "Bearer tok"
        path = request.url.path
        assert path.startswith(_PREFIX), path
        rest = path[len(_PREFIX) :]
        failure = self.fail_status.get((request.method, rest))
        if failure is not None:
            return httpx.Response(failure, text=self.fail_body)
        parts = rest.strip("/").split("/")
        if parts[0] == "diskimages":
            return self._disk_images(request, parts[1:])
        return self._sandboxes(request, parts[1:])

    def _disk_images(self, request: httpx.Request, parts: list[str]) -> httpx.Response:
        if request.method == "GET" and not parts:
            if self.endless_image_pages:
                page = int(request.url.params.get("page", "0"))
                return httpx.Response(
                    200,
                    json={
                        "value": [{"id": f"other-{page}", "labels": {}}],
                        "nextLink": f"https://aca.example.com/diskimages?page={page + 1}",
                    },
                )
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
        image = self.disk_images.get(parts[0])
        if image is None:
            return httpx.Response(404, json={"error": {"code": "NotFound"}})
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


def _set_feature(monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> None:
    flags = FeatureFlags(frozenset({Feature.ACA_SANDBOXES}) if enabled else frozenset())
    monkeypatch.setattr(feature_flags_mod, "_serving_feature_flags", lambda: flags)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """No sleeps, no inherited ACA settings or caches, and the feature on."""
    monkeypatch.setattr(aca_mod.time, "sleep", lambda _s: None)
    env_vars = [
        value
        for name, value in vars(aca_mod).items()
        if name.endswith("_ENV_VAR") and isinstance(value, str)
    ]
    assert aca_mod.TOKEN_SCOPE_ENV_VAR in env_vars
    for name in [*env_vars, MANAGED_KEEPALIVE_INTERVAL_ENV_VAR]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(aca_mod, "_resolved_disk_images", {})
    monkeypatch.setattr(aca_mod, "_shared_credentials", {})
    _set_feature(monkeypatch, enabled=True)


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

    # A later launch reads the image it resolved before, with no list.
    seen = len(plane.requests)
    second = _launcher(plane)
    second.prepare()
    assert [(r.method, r.url.path[len(_PREFIX) :]) for r in plane.requests[seen:]] == [
        ("GET", "/diskimages/img-1")
    ]
    assert second.provision("managed-1") == "sb-1"
    assert plane.sandboxes["sb-1"]["body"]["sourcesRef"] == {"diskImage": {"id": "img-1"}}

    # An image ACA expired is looked up again and re-imported.
    del plane.disk_images["img-1"]
    plane.image_states = ["Ready"]
    _launcher(plane).prepare()
    imports = [
        r for r in plane.requests if r.method == "POST" and r.url.path.endswith("/diskimages")
    ]
    assert len(imports) == 2 and plane.disk_images["img-1"]["status"]["state"] == "Ready"

    failing = _FakeDataPlane(image_states=["Failed"])
    with pytest.raises(click.ClickException, match=r"import of .* failed"):
        _launcher(failing).prepare()


def test_disk_image_search_is_bounded_and_names_the_setting() -> None:
    plane = _FakeDataPlane(endless_image_pages=True)

    with pytest.raises(click.ClickException, match=r"sandbox\.aca\.disk_image_id"):
        _launcher(plane).prepare()

    assert len(plane.requests) == aca_mod._MAX_DISK_IMAGE_PAGES
    assert plane.disk_images == {}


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


@pytest.mark.parametrize(
    "fail_body",
    [
        # ACA's structured error, with the value JSON-escaped inside it.
        json.dumps({"error": {"code": "BadRequest", "message": 'bad env "sec\\ret" value'}}),
        # Free text that escapes the value and puts a copy across the cut.
        'env "sec\\\\ret" ' + "x" * (aca_mod._ERROR_SNIPPET_CHARS - 20) + "sec\\ret tail",
    ],
    ids=["structured", "text"],
)
def test_creation_errors_never_echo_passthrough_values(
    monkeypatch: pytest.MonkeyPatch, fail_body: str
) -> None:
    monkeypatch.setenv("LLM_KEY", "sec\\ret")
    plane = _FakeDataPlane(fail_body=fail_body)
    plane.fail_status[("POST", "/sandboxes")] = 400
    launcher = _launcher(plane, disk_image_id="img-1", env=("LLM_KEY",))

    with pytest.raises(click.ClickException) as raised:
        launcher.provision("managed-1")

    message = raised.value.message
    assert "HTTP 400" in message and "[redacted]" in message
    assert "sec" not in message.replace("[redacted]", "")


def test_provision_deletes_a_sandbox_that_fails_to_start() -> None:
    plane = _FakeDataPlane(boot_states=["Creating", "StopFailed"])
    launcher = _launcher(plane, disk_image_id="img-1")

    with pytest.raises(click.ClickException, match="stopfailed"):
        launcher.provision("managed-1")
    assert plane.sandboxes == {}


def test_env_passthrough_refuses_reserved_and_unset_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_HOST_TOKEN", "x")

    with pytest.raises(click.ClickException, match="reserved"):
        _launcher(_FakeDataPlane(), disk_image_id="img-1", env=("OMNIGENT_HOST_TOKEN",)).prepare()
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


def test_settings_fall_back_to_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    plane = _FakeDataPlane()
    credential = _Credential()

    def launcher() -> AcaSandboxLauncher:
        return AcaSandboxLauncher(
            credential=credential, transport=httpx.MockTransport(plane.handler)
        )

    monkeypatch.setenv(aca_mod.SUBSCRIPTION_ENV_VAR, "sub-1")
    with pytest.raises(click.ClickException, match=r"sandbox\.aca\.resource_group"):
        launcher().prepare()

    monkeypatch.setenv(aca_mod.RESOURCE_GROUP_ENV_VAR, "rg-1")
    monkeypatch.setenv(aca_mod.SANDBOX_GROUP_ENV_VAR, "group-1")
    monkeypatch.setenv(aca_mod.REGION_ENV_VAR, "westus3")
    monkeypatch.setenv(aca_mod.DISK_IMAGE_ID_ENV_VAR, "img-env")
    monkeypatch.setenv(
        aca_mod.TOKEN_SCOPE_ENV_VAR, "https://management.azuredevcompute.io/.default"
    )
    configured = launcher()
    configured.prepare()
    configured.provision("managed-1")

    assert plane.requests[0].url.host == "management.westus3.azuredevcompute.io"
    assert plane.sandboxes["sb-1"]["body"]["sourcesRef"]["diskImage"]["id"] == "img-env"
    assert set(credential.scopes) == {"https://management.azuredevcompute.io/.default"}


def test_launchers_share_one_credential_per_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str | None] = []

    def fake_load(client_id: str | None) -> _Credential:
        built.append(client_id)
        return _Credential()

    monkeypatch.setattr(aca_mod, "_load_credential", fake_load)
    plane = _FakeDataPlane()
    for _ in range(3):
        launcher = AcaSandboxLauncher(
            config=AcaSandboxConfig(
                subscription_id="sub-1",
                resource_group="rg-1",
                sandbox_group="group-1",
                region="westus3",
                identity_client_id="client-1",
            ),
            transport=httpx.MockTransport(plane.handler),
        )
        launcher.is_running("sb-missing")

    assert built == ["client-1"]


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


@pytest.mark.parametrize("suspended_by", ["stop", "Idle"])
def test_stop_resume_and_is_running_follow_the_sandbox_state(suspended_by: str) -> None:
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    sandbox_id = launcher.provision("managed-1")
    assert launcher.is_running(sandbox_id) is True

    if suspended_by == "stop":
        launcher.stop(sandbox_id)
        launcher.stop(sandbox_id)
        assert [r.url.path.rsplit("/", 1)[-1] for r in plane.requests].count("stop") == 1
    else:
        # ACA's own idle suspend.
        plane.sandboxes[sandbox_id]["state"] = suspended_by
    assert launcher.is_running(sandbox_id) is False

    launcher.resume(sandbox_id)
    assert launcher.is_running(sandbox_id) is True
    launcher.resume(sandbox_id)
    assert [r.url.path.rsplit("/", 1)[-1] for r in plane.requests].count("resume") == 1


def test_missing_sandbox_is_gone_and_terminate_treats_it_as_deleted() -> None:
    launcher = _launcher(_FakeDataPlane(), disk_image_id="img-1")

    for operation in (launcher.resume, launcher.stop, lambda sid: launcher.run(sid, "true")):
        with pytest.raises(SandboxGoneError):
            operation("sb-missing")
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


def test_feature_gate_is_read_live_and_keeps_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    plane = _FakeDataPlane()
    credential = _Credential()
    launcher = AcaSandboxLauncher(
        config=AcaSandboxConfig(
            subscription_id="sub-1",
            resource_group="rg-1",
            sandbox_group="group-1",
            region="westus3",
        ),
        credential=credential,
        transport=httpx.MockTransport(plane.handler),
    )
    _set_feature(monkeypatch, enabled=False)

    for refused in (launcher.prepare, lambda: launcher.provision("managed-1")):
        with pytest.raises(click.ClickException, match="aca_sandboxes"):
            refused()
    assert launcher.keep_alive("sb-1") is False
    assert plane.requests == [] and credential.scopes == []

    _set_feature(monkeypatch, enabled=True)
    launcher.prepare()
    sandbox_id = launcher.provision("managed-1")
    assert launcher.keep_alive(sandbox_id) is True

    # Turning it off stops the next refresh; stopping and deleting still work.
    _set_feature(monkeypatch, enabled=False)
    seen = len(plane.requests)
    assert launcher.keep_alive(sandbox_id) is False
    with pytest.raises(click.ClickException, match="aca_sandboxes"):
        launcher.resume(sandbox_id)
    assert len(plane.requests) == seen
    launcher.stop(sandbox_id)
    launcher.terminate(sandbox_id)
    assert plane.sandboxes == {}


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


@pytest.mark.parametrize(
    ("operation", "path", "status"),
    [
        ("create", "/sandboxes", 503),
        ("create", "/sandboxes", 403),
        ("exec", "/sandboxes/sb-1/executeShellCommand", 503),
        ("resume", "/sandboxes/sb-1/resume", 503),
    ],
)
def test_failed_writes_are_sent_once(operation: str, path: str, status: int) -> None:
    """A create, exec or resume that may have happened is never repeated."""
    plane = _FakeDataPlane()
    launcher = _launcher(plane, disk_image_id="img-1")
    if operation != "create":
        launcher.provision("managed-1")
        launcher.stop("sb-1")
    plane.fail_status[("POST", path)] = status

    with pytest.raises(click.ClickException) as raised:
        if operation == "create":
            launcher.provision("managed-1")
        elif operation == "exec":
            launcher.run("sb-1", "true")
        else:
            launcher.resume("sb-1")

    sent = [r for r in plane.requests if r.method == "POST" and r.url.path == _PREFIX + path]
    assert len(sent) == 1
    if status == 403:
        assert "SandboxGroup Data Owner" in raised.value.message
