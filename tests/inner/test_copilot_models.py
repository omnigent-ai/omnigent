"""Tests for the Copilot account model list served to the launch picker."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import omnigent.onboarding.copilot_auth as copilot_auth
from omnigent.host.connect import HostModelOptionsFrame
from omnigent.inner import copilot_models
from tests.host.test_connect import _cleanup_host, _make_host_process


class _FakeClient:
    instances: list[_FakeClient] = []
    models: list[object] = []
    hang = False
    fail = False

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.stopped = False
        _FakeClient.instances.append(self)

    async def start(self) -> None:
        if _FakeClient.fail:
            raise RuntimeError("not authenticated")

    async def list_models(self) -> list[object]:
        if _FakeClient.hang:
            import asyncio

            await asyncio.sleep(60)
        return list(_FakeClient.models)

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture(autouse=True)
def _fake_sdk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _FakeClient.instances = []
    _FakeClient.models = [
        SimpleNamespace(id="gpt-5-mini", name="GPT-5 mini"),
        SimpleNamespace(id="claude-sonnet-4.5", name=""),
    ]
    _FakeClient.hang = False
    _FakeClient.fail = False
    module = types.ModuleType("copilot")
    module.CopilotClient = _FakeClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", module)
    monkeypatch.setattr(copilot_models, "_recent_failures", {})
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: None)
    monkeypatch.setattr(copilot_auth, "resolve_copilot_github_token", lambda config=None: None)
    monkeypatch.setattr(copilot_auth, "copilot_github_host", lambda config=None: None)


async def _rows() -> list[dict[str, object]] | None:
    rows, _error = await copilot_models.copilot_model_listing()
    return rows


async def test_rows_are_mapped_and_client_stopped() -> None:
    rows = await _rows()
    assert rows == [
        {"id": "gpt-5-mini", "model": "gpt-5-mini", "displayName": "GPT-5 mini"},
        {
            "id": "claude-sonnet-4.5",
            "model": "claude-sonnet-4.5",
            "displayName": "claude-sonnet-4.5",
        },
    ]
    assert [client.stopped for client in _FakeClient.instances] == [True]


async def test_second_call_is_served_from_the_catalog() -> None:
    await _rows()
    await _rows()
    assert len(_FakeClient.instances) == 1


async def test_failure_and_timeout_return_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeClient.fail = True
    assert await _rows() is None
    copilot_models._recent_failures.clear()
    _FakeClient.fail = False
    _FakeClient.hang = True
    monkeypatch.setattr(copilot_models, "LIST_MODELS_TIMEOUT_S", 0.05)
    assert await _rows() is None
    assert all(client.stopped for client in _FakeClient.instances)


async def test_missing_sdk_names_the_fix_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delitem(sys.modules, "copilot")
    monkeypatch.setattr(copilot_models.importlib.util, "find_spec", lambda _name: None)

    rows, reason = await copilot_models.copilot_model_listing()
    assert rows is None
    assert reason == copilot_models.MISSING_SDK_REASON
    assert "unavailable" not in caplog.text
    assert _FakeClient.instances == []


async def test_token_is_used_and_cli_login_passes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    await _rows()
    assert _FakeClient.instances[-1].kwargs["github_token"] is None
    monkeypatch.setenv("GH_TOKEN", "gho_secret")
    await _rows()
    assert _FakeClient.instances[-1].kwargs["github_token"] == "gho_secret"
    # Different credential source kind, different catalog key.
    assert len(_FakeClient.instances) == 2


async def test_fingerprint_ignores_token_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "gho_one")
    await _rows()
    monkeypatch.setenv("GH_TOKEN", "gho_two")
    await _rows()
    assert len(_FakeClient.instances) == 1


async def test_handler_serves_copilot_rows_and_fails_without_a_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host = _make_host_process()
    ok = await host._handle_model_options(
        HostModelOptionsFrame(request_id="r1", harness="copilot")
    )
    assert ok.status == "ok"
    assert [row["id"] for row in ok.models] == ["gpt-5-mini", "claude-sonnet-4.5"]
    assert ok.routable_models == ["gpt-5-mini", "claude-sonnet-4.5"]
    _FakeClient.models = []
    _FakeClient.fail = True
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "fresh-data"))
    failed = await host._handle_model_options(
        HostModelOptionsFrame(request_id="r2", harness="copilot")
    )
    assert failed.status == "failed"
    assert "listing failed" in (failed.error or "")
    _cleanup_host(host)


async def test_handler_serves_the_same_rows_for_copilot_native() -> None:
    host = _make_host_process()
    native = await host._handle_model_options(
        HostModelOptionsFrame(request_id="r1", harness="copilot-native")
    )
    assert native.status == "ok"
    assert [row["id"] for row in native.models] == ["gpt-5-mini", "claude-sonnet-4.5"]
    _cleanup_host(host)


async def test_rejected_credential_fails_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("GH_TOKEN", "gho_without_copilot")
    rejection = (
        "JSON-RPC Error -32603: Request models.list failed with message: GenericFailure, "
        '{"kind":"http","status":403,"statusText":"Forbidden",'
        '"body":"unauthorized: not authorized to use this Copilot feature\\n"}'
    )

    async def rejected(self: _FakeClient) -> list[object]:
        raise RuntimeError(rejection)

    monkeypatch.setattr(_FakeClient, "list_models", rejected)
    host = _make_host_process()
    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="r1", harness="copilot")
    )

    assert result.status == "failed"
    assert result.error == (
        "GitHub Copilot rejected the GitHub token from the environment or the gh CLI "
        "(HTTP 403: unauthorized: not authorized to use this Copilot feature). "
        + copilot_models._LOGIN_HINT
    )
    assert "Traceback" not in caplog.text
    _cleanup_host(host)


async def test_a_failed_listing_is_not_retried_until_it_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each probe starts the Copilot CLI, so a failing host must not pay it on every picker open.
    _FakeClient.fail = True
    assert await _rows() is None
    assert await _rows() is None
    assert len(_FakeClient.instances) == 1

    _FakeClient.fail = False
    monkeypatch.setattr(copilot_models, "FAILURE_RETRY_AFTER_S", 0.0)
    assert await _rows() is not None
    assert len(_FakeClient.instances) == 2
    assert copilot_models._recent_failures == {}


def test_rejection_reason_is_capped_and_redacts_tokens() -> None:
    body = "bad credential ghp_" + "a" * 36 + " Bearer abc.def " + "x" * 400
    error = RuntimeError(f'{{"status":401,"body":"{body}"}}')

    reason = copilot_models._rejection("ambient-token", error) or ""

    assert "ghp_" not in reason
    assert "abc.def" not in reason
    assert reason.count("[redacted]") == 2
    assert len(reason) < 200 + len(copilot_models._LOGIN_HINT) + 120


def test_auto_is_marked_as_the_default_model() -> None:
    # The picker labels a harness by its default model; Copilot's "auto" lets the service choose.
    models = [SimpleNamespace(id="auto", name="Auto"), SimpleNamespace(id="gpt-6-luna", name=None)]

    rows = copilot_models._rows(models)

    assert rows[0] == {"id": "auto", "model": "auto", "displayName": "Auto", "isDefault": True}
    assert "isDefault" not in rows[1]


def test_rows_carry_each_models_supported_efforts() -> None:
    # The launch picker offers only the efforts the selected model accepts.
    models = [
        SimpleNamespace(
            id="claude-opus-5",
            name="Claude Opus 5",
            supported_reasoning_efforts=["low", "medium", "high", "max"],
            default_reasoning_effort="high",
        ),
        SimpleNamespace(id="gpt-5-mini", name="GPT-5 mini", supported_reasoning_efforts=None),
    ]

    rows = copilot_models._rows(models)

    assert rows[0]["supportedReasoningEfforts"] == [
        {"reasoningEffort": "low"},
        {"reasoningEffort": "medium"},
        {"reasoningEffort": "high"},
        {"reasoningEffort": "max"},
    ]
    assert rows[0]["defaultReasoningEffort"] == "high"
    assert "supportedReasoningEfforts" not in rows[1]
    assert "defaultReasoningEffort" not in rows[1]
