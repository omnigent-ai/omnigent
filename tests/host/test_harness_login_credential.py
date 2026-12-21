"""Tests for host-side per-user harness-login materialization.

Models a generic server-launched execution host (shared host / remote
runner / managed sandbox): a launch token is present but ``IS_SANDBOX``
is not — materialization must not be sandbox-gated. A person's own host
(no launch token) must stay untouched.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from omnigent.host import harness_login_credential as hl
from omnigent.host.identity import HOST_TOKEN_ENV_VAR


class _Resp:
    def __init__(self, status_code: int, payload: dict | None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _broker(monkeypatch: pytest.MonkeyPatch, connected: dict[str, dict]) -> list[str]:
    """Patch the broker; *connected* maps cli -> payload extras. Returns URLs seen."""
    seen: list[str] = []

    def fake_get(url: str, headers: dict, timeout: float) -> _Resp:
        seen.append(url)
        assert headers["X-Omnigent-Host-Token"] == "launch-tok"
        cli = url.rsplit("/", 1)[-1]
        if cli not in connected:
            return _Resp(200, {"connected": False})
        return _Resp(200, {"connected": True, "provider": cli, **connected[cli]})

    monkeypatch.setattr(hl.httpx, "get", fake_get)
    return seen


@pytest.fixture
def host_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    home = tmp_path / "home"
    home.mkdir()
    return home, {HOST_TOKEN_ENV_VAR: "launch-tok", "HOME": str(home)}


def test_materializes_every_harness_on_generic_managed_host(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]]
) -> None:
    home, env = host_env
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    expiry = time.time() + 3600
    seen = _broker(
        monkeypatch,
        {
            "codex": {"token": "codex-tok", "expires_at": expiry},
        },
    )
    result = hl.configure_host_harness_logins(
        "https://omni.example/", "host-1", home=home, environ=env
    )
    assert result.materialized == ("codex",)
    assert {url.rsplit("/", 1)[-1] for url in seen} == set(hl.HARNESS_LOGIN_CLIS)
    assert all("/v1/hosts/host-1/credentials/" in url for url in seen)

    # Codex: runner env only.
    assert env["CODEX_ACCESS_TOKEN"] == "codex-tok"


def test_own_host_without_launch_token_is_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home)}
    seen = _broker(monkeypatch, {"codex": {"token": "codex-tok"}})
    result = hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    assert result.materialized == ()
    assert seen == []
    assert list(home.rglob("*")) == []
    assert "CODEX_ACCESS_TOKEN" not in env


def test_not_connected_leaves_ambient_config_alone(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]]
) -> None:
    home, env = host_env
    env["CODEX_ACCESS_TOKEN"] = "deployment-shared-tok"
    _broker(monkeypatch, {})
    result = hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    assert result.materialized == ()
    # Deployment fallback env is the operator's, never cleared by us.
    assert env["CODEX_ACCESS_TOKEN"] == "deployment-shared-tok"
    assert not (home / ".claude" / "settings.json").exists()
    assert not (home / ".gemini").exists()


def test_refresh_delay_uses_earliest_expiry_minus_margin() -> None:
    now = 1_000_000.0
    result = hl.MaterializationResult(
        materialized=("antigravity", "codex"),
        expires_at={"antigravity": now + 3600, "codex": now + 7200},
    )
    assert hl.refresh_delay_s(result, now=now) == hl._REFRESH_MAX_S  # 3300s, clamped
    soon = hl.MaterializationResult(expires_at={"antigravity": now + 900})
    assert hl.refresh_delay_s(soon, now=now) == 600.0
    overdue = hl.MaterializationResult(expires_at={"antigravity": now - 10})
    assert hl.refresh_delay_s(overdue, now=now) == hl._REFRESH_MIN_S
    assert hl.refresh_delay_s(hl.MaterializationResult(), now=now) == hl._REFRESH_MAX_S


def test_refresh_thread_disabled_without_launch_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    assert hl.start_host_harness_login_refresh("https://omni.example", "h") is None
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv(hl._REFRESH_INTERVAL_ENV_VAR, "0")
    assert hl.start_host_harness_login_refresh("https://omni.example", "h") is None
