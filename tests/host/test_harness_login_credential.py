"""Tests for host-side per-user harness-login materialization.

Models a generic server-launched execution host (shared host / remote
runner / managed sandbox): a launch token is present but ``IS_SANDBOX``
is not — materialization must not be sandbox-gated. A person's own host
(no launch token) must stay untouched.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import httpx
import pytest
import yaml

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
            "claude": {"token": "claude-tok", "expires_at": expiry},
            "antigravity": {"token": "agy-tok", "expires_at": expiry},
            "copilot": {"token": "github_pat_example"},
        },
    )
    result = hl.configure_host_harness_logins(
        "https://omni.example/", "host-1", home=home, environ=env
    )
    assert result.materialized == ("codex", "claude", "antigravity", "copilot")
    assert {url.rsplit("/", 1)[-1] for url in seen} == set(hl.HARNESS_LOGIN_CLIS)
    assert all("/v1/hosts/host-1/credentials/" in url for url in seen)

    # Codex/Copilot: runner env only; Copilot never leaks into GH vars.
    assert env["CODEX_ACCESS_TOKEN"] == "codex-tok"
    assert env["COPILOT_GITHUB_TOKEN"] == "github_pat_example"
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env

    # Antigravity: access-only token file, 0600, no refresh token anywhere.
    agy_path = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    assert stat.S_IMODE(agy_path.stat().st_mode) == 0o600
    agy = json.loads(agy_path.read_text())
    assert agy["auth_method"] == "oauth"
    assert agy["token"]["access_token"] == "agy-tok"
    assert "refresh_token" not in agy_path.read_text()

    # Claude: apiKeyHelper installed, token itself nowhere on disk.
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert "harness_login_credential token claude" in settings["apiKeyHelper"]
    assert settings["env"]["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"] == "900000"
    for path in home.rglob("*"):
        if path.is_file():
            assert "claude-tok" not in path.read_text(errors="ignore")
            assert "refresh" not in path.read_text(errors="ignore")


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


def test_disconnect_removes_only_our_material(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]]
) -> None:
    home, env = host_env
    _broker(
        monkeypatch,
        {"claude": {"token": "claude-tok"}, "antigravity": {"token": "agy-tok"}},
    )
    hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    agy_path = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    assert agy_path.exists()

    _broker(monkeypatch, {})  # owner disconnected both
    hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert "apiKeyHelper" not in settings
    assert not agy_path.exists()


def test_transient_broker_fault_keeps_existing_material(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]]
) -> None:
    home, env = host_env
    _broker(monkeypatch, {"antigravity": {"token": "agy-tok"}})
    hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    agy_path = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"

    def failing_get(url: str, headers: dict, timeout: float) -> _Resp:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(hl.httpx, "get", failing_get)
    monkeypatch.setattr(hl, "_RETRY_BACKOFF_S", ())
    result = hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    assert result.materialized == ()
    assert agy_path.exists()  # ambiguous probe never strips a live login


def test_existing_user_api_key_helper_is_never_clobbered(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]]
) -> None:
    home, env = host_env
    settings_path = home / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"apiKeyHelper": "my-gateway-helper", "theme": "dark"}))
    _broker(monkeypatch, {"claude": {"token": "claude-tok"}})
    result = hl.configure_host_harness_logins("https://omni.example", "h", home=home, environ=env)
    assert result.materialized == ()
    settings = json.loads(settings_path.read_text())
    assert settings == {"apiKeyHelper": "my-gateway-helper", "theme": "dark"}


def test_locked_family_is_not_materialized(
    monkeypatch: pytest.MonkeyPatch, host_env: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    home, env = host_env
    # Rendered per-owner config: anthropic locked to the gateway default,
    # openai claimed by the owner's codex subscription.
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "litellm": {"kind": "gateway", "default": ["anthropic"]},
                    "claude-enterprise": {"kind": "subscription", "cli": "claude"},
                    "codex-enterprise": {
                        "kind": "subscription",
                        "cli": "codex",
                        "default": ["openai"],
                    },
                }
            }
        )
    )
    _broker(
        monkeypatch,
        {"claude": {"token": "claude-tok"}, "codex": {"token": "codex-tok"}},
    )
    result = hl.configure_host_harness_logins(
        "https://omni.example", "h", home=home, environ=env, config_path=config_path
    )
    assert result.materialized == ("codex",)
    assert not (home / ".claude" / "settings.json").exists()


def test_claude_helper_main_fetches_fresh_token_from_broker(
    monkeypatch: pytest.MonkeyPatch,
    host_env: tuple[Path, dict[str, str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, env = host_env
    _broker(monkeypatch, {"claude": {"token": "claude-tok-1"}})
    hl.configure_host_harness_logins("https://omni.example", "host-9", home=home, environ=env)
    sidecar = home / ".omnigent" / "harness-login-broker.json"
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert "claude-tok-1" not in sidecar.read_text()

    capsys.readouterr()  # drain host-startup logging
    # Server refreshed the token; the helper re-vends, nothing was cached.
    _broker(monkeypatch, {"claude": {"token": "claude-tok-2"}})
    assert hl.main(["token", "claude", "--coords", str(sidecar)]) == 0
    assert capsys.readouterr().out == "claude-tok-2\n"

    _broker(monkeypatch, {})  # disconnected: helper prints nothing
    assert hl.main(["token", "claude", "--coords", str(sidecar)]) == 0
    assert capsys.readouterr().out == ""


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


def test_runner_env_forwards_copilot_token_but_not_gh_vars() -> None:
    from omnigent.host.connect import HARNESS_CREDENTIAL_ENV_VARS, _build_runner_env

    assert "COPILOT_GITHUB_TOKEN" in HARNESS_CREDENTIAL_ENV_VARS
    env = _build_runner_env(
        {
            "COPILOT_GITHUB_TOKEN": "github_pat_example",
            "CODEX_ACCESS_TOKEN": "codex-tok",
            "GH_TOKEN": "ambient-gh",
            "GITHUB_TOKEN": "ambient-github",
            "PATH": os.environ.get("PATH", "/usr/bin"),
        },
        server_url="https://omni.example",
        runner_id="runner_1",
        binding_token="bind",
        workspace="/tmp",
        parent_pid=1,
        initial_auth_token=None,
    )
    assert env["COPILOT_GITHUB_TOKEN"] == "github_pat_example"
    assert env["CODEX_ACCESS_TOKEN"] == "codex-tok"
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
