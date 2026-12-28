"""Tests for the built-in Cloudflare Containers sandbox provider."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import httpx
import pytest

from omnigent.onboarding.sandboxes.cloudflare import (
    CloudflareControlError,
    CloudflareSandboxLauncher,
)
from omnigent.onboarding.sandboxes.types import RepoWorkspace

_SANDBOX_ID = "cf-" + "a" * 32


def _launcher(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    **kwargs: object,
) -> CloudflareSandboxLauncher:
    monkeypatch.setenv("CLOUDFLARE_SANDBOX_API_TOKEN", "controller-secret")
    options: dict[str, object] = {
        "controller_url": "https://sandbox.example.workers.dev/",
        "_transport": httpx.MockTransport(handler),
    }
    options.update(kwargs)
    return CloudflareSandboxLauncher(**options)  # type: ignore[arg-type]


def _json(request: httpx.Request) -> dict[str, object]:
    value = json.loads(request.content)
    assert isinstance(value, dict)
    return value


def _start(launcher: CloudflareSandboxLauncher, **kwargs: object) -> str:
    options: dict[str, object] = {
        "token": "launch-secret",
        "host_id": "host_0123456789abcdef0123456789abcdef",
        "host_name": "managed-1",
        "server_url": "https://omnigent.example.com",
    }
    options.update(kwargs)
    return launcher.start_host(_SANDBOX_ID, **options)  # type: ignore[arg-type]


def test_capabilities_are_managed_only() -> None:
    capabilities = CloudflareSandboxLauncher().capabilities

    assert capabilities.managed_launch is True
    assert capabilities.programmatic_terminate is True
    assert capabilities.cli_bootstrap is False
    assert capabilities.resume_stopped is False


def test_prepare_checks_the_controller_with_the_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    _launcher(monkeypatch, handler).prepare()

    assert str(seen[0].url) == "https://sandbox.example.workers.dev/healthz"
    assert seen[0].headers["Authorization"] == "Bearer controller-secret"
    assert seen[0].headers["User-Agent"] == "omnigent-cloudflare-sandbox"


def test_prepare_requires_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = _launcher(monkeypatch, lambda _request: httpx.Response(200, json={"ok": True}))
    monkeypatch.delenv("CLOUDFLARE_SANDBOX_API_TOKEN")

    with pytest.raises(CloudflareControlError, match="CLOUDFLARE_SANDBOX_API_TOKEN"):
        launcher.prepare()


def test_requests_require_a_controller_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUDFLARE_SANDBOX_CONTROLLER_URL", raising=False)
    launcher = CloudflareSandboxLauncher()

    with pytest.raises(CloudflareControlError, match="controller_url"):
        launcher.prepare()


def test_controller_url_falls_back_to_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDFLARE_SANDBOX_CONTROLLER_URL", "https://env.example.workers.dev")

    assert CloudflareSandboxLauncher().controller_url == "https://env.example.workers.dev"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"controller_url": "http://sandbox.example.workers.dev"},
        {"controller_url": "https://user:pw@sandbox.example.workers.dev"},
        {"controller_url": "https://sandbox.example.workers.dev?x=1"},
        {"controller_url": "https://sandbox.example.workers.dev:99999"},
        {"api_token_env": "NOT-AN-ENV"},
        {"request_timeout_s": 0},
        {"request_timeout_s": True},
        {"env": ["NOT-AN-ENV"]},
        {"env": ["DUPLICATE", "DUPLICATE"]},
        {"env": ["OMNIGENT_HOST_TOKEN"]},
    ],
)
def test_invalid_configuration_is_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="Cloudflare"):
        CloudflareSandboxLauncher(**kwargs)  # type: ignore[arg-type]


def test_plain_http_is_allowed_for_a_local_controller() -> None:
    launcher = CloudflareSandboxLauncher(controller_url="http://localhost:8787")

    assert launcher.controller_url == "http://localhost:8787"


def test_provision_reserves_an_id_it_chose(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"status": "reserved"})

    sandbox_id = _launcher(monkeypatch, handler).provision("omnigent-host")

    assert sandbox_id.startswith("cf-") and len(sandbox_id) == 35
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/v1/sandboxes"
    assert _json(seen[0]) == {"sandbox_id": sandbox_id}


def test_start_host_sends_the_launch_and_returns_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "model-secret")
    seen: list[httpx.Request] = []
    stages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202, json={"workspace": "/sandbox/workspace/api"})

    launcher = _launcher(monkeypatch, handler, env=["OPENAI_API_KEY"])
    workspace = _start(
        launcher,
        repos=[
            RepoWorkspace(url="https://github.com/org/api.git", branch="main", repo_name="api")
        ],
        host_config={"host": {"slice_key_enabled": True}},
        on_stage=stages.append,
    )

    assert workspace == "/sandbox/workspace/api"
    assert stages == ["cloning", "starting"]
    assert seen[0].url.path == f"/v1/sandboxes/{_SANDBOX_ID}/start"
    assert _json(seen[0]) == {
        "host_id": "host_0123456789abcdef0123456789abcdef",
        "host_name": "managed-1",
        "server_url": "https://omnigent.example.com",
        "launch_token": "launch-secret",
        "env": {"OPENAI_API_KEY": "model-secret"},
        "host_config": {"host": {"slice_key_enabled": True}},
        "repo": {"url": "https://github.com/org/api.git", "branch": "main", "name": "api"},
    }


def test_start_host_without_a_repo_reports_only_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stages: list[str] = []
    launcher = _launcher(
        monkeypatch, lambda _request: httpx.Response(202, json={"workspace": "/sandbox/workspace"})
    )

    assert _start(launcher, on_stage=stages.append) == "/sandbox/workspace"
    assert stages == ["starting"]


def test_start_host_rejects_several_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = _launcher(monkeypatch, lambda _request: pytest.fail("no request expected"))
    repo = RepoWorkspace(url="https://github.com/org/api.git", branch=None, repo_name="api")

    with pytest.raises(CloudflareControlError, match="at most one repository"):
        _start(launcher, repos=[repo, repo])


def test_start_host_names_missing_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MISSING_MODEL_API_KEY", raising=False)
    launcher = _launcher(
        monkeypatch,
        lambda _request: pytest.fail("no request expected"),
        env=["MISSING_MODEL_API_KEY"],
    )

    with pytest.raises(CloudflareControlError, match="MISSING_MODEL_API_KEY"):
        _start(launcher)


def test_start_host_requires_a_workspace_in_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = _launcher(monkeypatch, lambda _request: httpx.Response(202, json={}))

    with pytest.raises(CloudflareControlError, match="workspace"):
        _start(launcher)


def test_errors_never_carry_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "model-secret")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "rejected launch-secret / model-secret / controller-secret"},
        )

    launcher = _launcher(monkeypatch, handler, env=["OPENAI_API_KEY"])

    with pytest.raises(CloudflareControlError) as caught:
        _start(launcher)

    message = caught.value.message
    assert "HTTP 400" in message
    assert caught.value.status_code == 400
    for secret in ("launch-secret", "model-secret", "controller-secret"):
        assert secret not in message


def test_transport_failures_are_reported_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused for controller-secret", request=request)

    launcher = _launcher(monkeypatch, handler)

    with pytest.raises(CloudflareControlError, match="request failed") as caught:
        launcher.prepare()
    assert "controller-secret" not in caught.value.message


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(200, json={"running": True}), True),
        (httpx.Response(200, json={"running": False}), False),
        (httpx.Response(200, json={}), None),
        (httpx.Response(503, json={"error": "unavailable"}), None),
    ],
)
def test_is_running_never_raises(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response, expected: bool | None
) -> None:
    launcher = _launcher(monkeypatch, lambda _request: response)

    assert launcher.is_running(_SANDBOX_ID) is expected


def test_keep_alive_pushes_the_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"running": True, "status": "running"})

    with caplog.at_level(logging.WARNING):
        assert _launcher(monkeypatch, handler).keep_alive(_SANDBOX_ID) is True

    assert seen[0].method == "POST"
    assert seen[0].url.path == f"/v1/sandboxes/{_SANDBOX_ID}/keepalive"
    assert caplog.records == []


@pytest.mark.parametrize(
    ("response", "logged"),
    [
        (httpx.Response(200, json={"running": False, "status": "stopped"}), "is not running"),
        (httpx.Response(500, json={"error": "boom controller-secret"}), "HTTP 500: boom"),
    ],
)
def test_keep_alive_logs_why_it_failed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    response: httpx.Response,
    logged: str,
) -> None:
    launcher = _launcher(monkeypatch, lambda _request: response)

    with caplog.at_level(logging.WARNING):
        assert launcher.keep_alive(_SANDBOX_ID) is False

    assert _SANDBOX_ID in caplog.text
    assert logged in caplog.text
    assert "controller-secret" not in caplog.text


def test_terminate_treats_an_absent_sandbox_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404, json={"error": "not found"})

    _launcher(monkeypatch, handler).terminate(_SANDBOX_ID)

    assert seen[0].method == "DELETE"
    assert seen[0].url.path == f"/v1/sandboxes/{_SANDBOX_ID}"


def test_terminate_raises_when_the_container_was_not_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = _launcher(
        monkeypatch,
        lambda _request: httpx.Response(503, json={"error": "container destroy failed"}),
    )

    with pytest.raises(CloudflareControlError, match="destroy failed"):
        launcher.terminate(_SANDBOX_ID)


@pytest.mark.parametrize(
    "sandbox_id",
    ["", "cf-short", "cf-" + "A" * 32, "../" + "a" * 32, "cf-" + "a" * 32 + "/start"],
)
def test_invalid_sandbox_ids_never_reach_the_controller(
    monkeypatch: pytest.MonkeyPatch, sandbox_id: str
) -> None:
    launcher = _launcher(monkeypatch, lambda _request: pytest.fail("no request expected"))

    with pytest.raises(CloudflareControlError, match="invalid Cloudflare sandbox ID"):
        launcher.terminate(sandbox_id)
    assert launcher.is_running(sandbox_id) is None
    assert launcher.keep_alive(sandbox_id) is False


def test_failure_hint_explains_the_controller_state(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = _launcher(
        monkeypatch,
        lambda _request: httpx.Response(
            200,
            json={"status": "failed", "reason": "container exited with an error"},
        ),
    )

    hint = launcher.host_online_failure_hint(_SANDBOX_ID)

    assert hint == (
        "The Cloudflare container failed before its host connected "
        "(container exited with an error)."
    )


def test_failure_hint_is_none_when_the_controller_cannot_say(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unknown = _launcher(monkeypatch, lambda _request: httpx.Response(200, json={"status": "odd"}))
    down = _launcher(monkeypatch, lambda _request: httpx.Response(500, json={}))

    assert unknown.host_online_failure_hint(_SANDBOX_ID) is None
    assert down.host_online_failure_hint(_SANDBOX_ID) is None
