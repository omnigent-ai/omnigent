"""Unit tests for omnigent.inner.credential_proxy.

These cover the parent-side runtime: secret resolution from
``env`` / ``file`` / ``command`` sources, the default swap-on-access
model (nothing injected into the sandbox), and the opt-in synthetic
placeholder minting for ``inject_env`` entries. The end-to-end swap /
injection through a real sandbox + proxy is covered in
``tests/inner/sandbox/test_egress_e2e.py``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.credential_proxy import (
    _DATABRICKS_AMBIENT_AUTH_ENV,
    CODEX_GATEWAY_TOKEN_ENV,
    SYNTHETIC_CREDENTIAL_PREFIX,
    CredentialProxyRuntime,
    CredentialSourceUnavailable,
    DatabricksProfileTokenProvider,
    _prepare_databricks_runtime,
    _run_bounded_cli_token_command,
    prepare_credential_proxy_runtime,
)
from omnigent.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
    DatabricksProfileBinding,
    DatabricksProxySpec,
)
from omnigent.inner.sandbox import SandboxPolicy


def _bearer_entry(
    host: str, *, env_var: str, source: CredentialSourceSpec
) -> CredentialProxyEntry:
    """
    Build a bearer-scheme entry that injects its placeholder into an env var.

    :param host: Bound host, e.g. ``"jira.example.com"``.
    :param env_var: Env var name to receive the synthetic, e.g. ``"JIRA"``.
    :param source: Secret source to resolve in the parent.
    :returns: A populated :class:`CredentialProxyEntry`.
    """
    return CredentialProxyEntry(
        host=host,
        scheme="bearer",
        source=source,
        inject_env=[env_var],
    )


def test_swap_on_access_entry_injects_nothing() -> None:
    """The default (no ``inject_env``) resolves the secret but injects nothing.

    This is the swap-on-access contract: the real secret reaches the
    proxy rewrite rule, but the sandbox env stays empty and no synthetic
    placeholder is minted (there is no placeholder to leak-guard because
    the sandbox never holds one). If injection regressed to always-on,
    ``helper_env_updates`` would be non-empty here; if minting regressed
    to always-on, ``rule.synthetic`` would be set.
    """
    spec = CredentialProxySpec(
        entries=[
            CredentialProxyEntry(
                host="github.com",
                scheme="basic",
                source=CredentialSourceSpec(kind="env", env="OA_SECRET"),
                username="x-access-token",
            )
        ]
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env={"OA_SECRET": "real-secret"})

    # Swap-on-access puts nothing in the sandbox env.
    assert runtime.helper_env_updates == {}
    assert len(runtime.rewrites) == 1
    rule = runtime.rewrites[0]
    # No env injection => no placeholder minted; the proxy injects the
    # real credential directly on a bound-host request.
    assert rule.synthetic is None
    assert rule.real_secret == "real-secret"
    assert rule.host == "github.com"
    assert rule.scheme == "basic"
    assert rule.username == "x-access-token"


def test_env_source_resolves_and_mints_synthetic() -> None:
    """An ``inject_env`` entry resolves the real secret and mints a placeholder.

    Proves the placeholder (not the real secret) lands in the helper env
    and that the rewrite rule carries the real secret for the proxy. If
    resolution broke, the rewrite rule's real_secret would be wrong; if
    minting broke, the synthetic would not carry the recognizable prefix.
    """
    spec = CredentialProxySpec(
        entries=[
            _bearer_entry(
                "jira.example.com",
                env_var="JIRA_TOKEN",
                source=CredentialSourceSpec(kind="env", env="OA_SECRET"),
            )
        ]
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env={"OA_SECRET": "real-jira-secret"})

    synthetic = runtime.helper_env_updates["JIRA_TOKEN"]
    # The sandbox only ever sees the synthetic placeholder, never the
    # real secret. If env injection regressed, the real secret would
    # leak into the helper env here.
    assert synthetic.startswith(SYNTHETIC_CREDENTIAL_PREFIX)
    assert "real-jira-secret" not in synthetic

    assert len(runtime.rewrites) == 1
    rule = runtime.rewrites[0]
    # The proxy rule pairs the exact placeholder the sandbox holds with
    # the real upstream secret — the swap only works if these match.
    assert rule.synthetic == synthetic
    assert rule.real_secret == "real-jira-secret"
    assert rule.host == "jira.example.com"
    assert rule.scheme == "bearer"


def test_shared_env_reuses_placeholder_across_hosts() -> None:
    source = CredentialSourceSpec(kind="env", env="CURSOR_SECRET")
    spec = CredentialProxySpec(
        entries=[
            _bearer_entry("api.cursor.com", env_var="CURSOR_API_KEY", source=source),
            _bearer_entry("api2.cursor.sh", env_var="CURSOR_API_KEY", source=source),
            _bearer_entry("agent.cursor.sh", env_var="CURSOR_API_KEY", source=source),
        ]
    )

    runtime = prepare_credential_proxy_runtime(
        spec, parent_env={"CURSOR_SECRET": "real-cursor-secret"}
    )

    synthetic = runtime.helper_env_updates["CURSOR_API_KEY"]
    assert synthetic.startswith(SYNTHETIC_CREDENTIAL_PREFIX)
    assert {rule.synthetic for rule in runtime.rewrites} == {synthetic}
    assert {rule.real_secret for rule in runtime.rewrites} == {"real-cursor-secret"}


def test_file_source_resolves_secret(tmp_path: Path) -> None:
    """A ``file`` source reads the secret from disk, stripped of whitespace.

    A failure here means the file contents didn't reach the rewrite rule,
    so the proxy would forward a wrong/blank credential upstream.
    """
    secret_file = tmp_path / "token.txt"
    secret_file.write_text("  file-secret\n", encoding="utf-8")
    spec = CredentialProxySpec(
        entries=[
            _bearer_entry(
                "api.example.com",
                env_var="API_TOKEN",
                source=CredentialSourceSpec(kind="file", path=str(secret_file)),
            )
        ]
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env={})
    # Trailing newline / leading spaces must be stripped so the upstream
    # gets exactly the token, not a token with embedded whitespace.
    assert runtime.rewrites[0].real_secret == "file-secret"


def test_command_source_resolves_secret() -> None:
    """A ``command`` source captures stdout as the secret.

    Uses a real subprocess (``python -c``) rather than a mock so the
    test exercises the actual ``subprocess.run`` path. If command
    resolution regressed (wrong stream, missing strip), the real_secret
    would not equal the printed value.
    """
    command = f"{sys.executable} -c \"print('cmd-secret')\""
    spec = CredentialProxySpec(
        entries=[
            _bearer_entry(
                "svc.example.com",
                env_var="SVC_TOKEN",
                source=CredentialSourceSpec(kind="command", command=command),
            )
        ]
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env=dict(os.environ))
    assert runtime.rewrites[0].real_secret == "cmd-secret"


@pytest.mark.parametrize(
    "source,parent_env,expected_fragment",
    [
        (CredentialSourceSpec(kind="env", env="MISSING"), {}, "missing or empty"),
        (CredentialSourceSpec(kind="file", path="/no/such/file"), {}, "does not exist"),
        (
            CredentialSourceSpec(kind="command", command="exit 7"),
            {},
            "exited 7",
        ),
    ],
)
def test_source_resolution_fails_loud(
    source: CredentialSourceSpec,
    parent_env: dict[str, str],
    expected_fragment: str,
) -> None:
    """Unresolvable sources raise rather than minting a blank placeholder.

    Fail-loud is the security property here: a silently-empty secret
    would let the sandbox authenticate as nobody (or, worse, mask a
    misconfiguration). Each case asserts the specific failure reason.
    """
    spec = CredentialProxySpec(
        entries=[_bearer_entry("h.example.com", env_var="T", source=source)]
    )
    with pytest.raises(ValueError, match=expected_fragment):
        prepare_credential_proxy_runtime(spec, parent_env=parent_env)


def test_gh_basic_shape_injects_env_for_api_host_only() -> None:
    """gh_basic injects GH env vars only for the API host; git is swap-on-access.

    Mirrors what the parser emits for ``gh_basic``: the API host gets
    ``GH_TOKEN``/``GITHUB_TOKEN`` injection (token scheme) because ``gh``
    won't call without a local token, while the git host authenticates
    purely via swap-on-access (basic scheme, nothing injected). A
    regression that injected the git host's credential, or dropped the
    API host's env injection, would break one of the two GitHub paths.
    """
    source = CredentialSourceSpec(kind="env", env="GH_PAT")
    spec = CredentialProxySpec(
        entries=[
            CredentialProxyEntry(
                host="github.com",
                scheme="basic",
                source=source,
                username="x-access-token",
            ),
            CredentialProxyEntry(
                host="api.github.com",
                scheme="token",
                source=source,
                inject_env=["GH_TOKEN", "GITHUB_TOKEN"],
            ),
        ]
    )
    runtime = prepare_credential_proxy_runtime(spec, parent_env={"GH_PAT": "ghp_real"})

    # Both gh env vars carry the *same* synthetic as the api.github.com
    # rewrite rule, so ``gh api`` sends a placeholder the proxy can swap.
    api_rule = next(r for r in runtime.rewrites if r.host == "api.github.com")
    assert runtime.helper_env_updates["GH_TOKEN"] == api_rule.synthetic
    assert runtime.helper_env_updates["GITHUB_TOKEN"] == api_rule.synthetic
    assert api_rule.scheme == "token"
    assert api_rule.real_secret == "ghp_real"

    # The git host is pure swap-on-access: nothing injected, no synthetic
    # minted. Only the API host's two gh env vars are present.
    git_rule = next(r for r in runtime.rewrites if r.host == "github.com")
    assert git_rule.scheme == "basic"
    assert git_rule.synthetic is None
    assert git_rule.real_secret == "ghp_real"
    assert set(runtime.helper_env_updates) == {"GH_TOKEN", "GITHUB_TOKEN"}


# ---------------------------------------------------------------------------
# databricks_cli
# ---------------------------------------------------------------------------


class _FakeConfig:
    """Stand-in for ``databricks.sdk.config.Config`` in provider tests."""

    def __init__(
        self, host: str, tokens: list[str | Exception], *, auth_type: str = "pat"
    ) -> None:
        self.host = host
        self.auth_type = auth_type
        self._tokens = tokens
        self.authenticate_calls = 0

    def authenticate(self) -> dict[str, str]:
        idx = min(self.authenticate_calls, len(self._tokens) - 1)
        self.authenticate_calls += 1
        outcome = self._tokens[idx]
        if isinstance(outcome, Exception):
            raise outcome
        return {"Authorization": f"Bearer {outcome}"}


def _clear_databricks_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _DATABRICKS_AMBIENT_AUTH_ENV:
        monkeypatch.delenv(name, raising=False)


def test_databricks_provider_resolves_host_and_refreshes() -> None:
    """The provider reads the host once and re-mints past the throttle window.

    Within the throttle window ``resolve()`` returns the cached token
    (one ``authenticate()`` call); once the window elapses it re-mints,
    which is what keeps a long session alive across OAuth expiry.
    """
    fake = _FakeConfig("https://ws.cloud.databricks.com/", ["tok-1", "tok-2"])
    clock = {"now": 0.0}
    provider = DatabricksProfileTokenProvider(
        "prof",
        refresh_interval=100.0,
        config_factory=lambda _p: fake,
        clock=lambda: clock["now"],
    )
    assert provider.hostname == "ws.cloud.databricks.com"
    assert provider.workspace_url == "https://ws.cloud.databricks.com"

    assert provider.resolve() == "tok-1"
    clock["now"] = 50.0  # still inside the window -> cached, no re-mint
    assert provider.resolve() == "tok-1"
    assert fake.authenticate_calls == 1
    clock["now"] = 150.0  # past the window -> re-mint
    assert provider.resolve() == "tok-2"
    assert fake.authenticate_calls == 2


def test_databricks_provider_requires_host() -> None:
    """A profile without a ``host`` fails loud rather than binding nothing."""
    with pytest.raises(OmnigentError, match="no 'host'"):
        DatabricksProfileTokenProvider("prof", config_factory=lambda _p: _FakeConfig("", []))


def test_databricks_provider_missing_sdk_fails_loud() -> None:
    """The default factory raises a clear error when the SDK is absent."""
    try:
        import databricks.sdk.config  # noqa: F401
    except ImportError:
        with pytest.raises(OmnigentError, match="requires the Databricks SDK"):
            DatabricksProfileTokenProvider("prof")
    else:
        pytest.skip("databricks SDK is installed; missing-SDK path not exercisable")


def test_databricks_runtime_materializes_placeholder_cfg() -> None:
    """Two profiles produce two host-bound rules + a placeholder cfg file.

    The materialized ``.databrickscfg`` must carry only ``oa_cred_*``
    placeholders (never a live token) and name each profile's real host,
    and the rewrites bind per host with a refreshing provider.
    """
    spec = DatabricksProxySpec(
        profiles=[
            DatabricksProfileBinding(profile="wsA"),
            DatabricksProfileBinding(profile="wsB"),
        ],
        default="wsA",
    )
    hosts = {
        "wsA": "https://a.cloud.databricks.com",
        "wsB": "https://b.cloud.databricks.com",
    }

    def factory(profile: str) -> DatabricksProfileTokenProvider:
        return DatabricksProfileTokenProvider(
            profile,
            config_factory=lambda _p, h=hosts[profile]: _FakeConfig(h, [f"live-{profile}"]),
        )

    runtime = CredentialProxyRuntime()
    _prepare_databricks_runtime(spec, runtime, provider_factory=factory)

    assert {r.host for r in runtime.rewrites} == {
        "a.cloud.databricks.com",
        "b.cloud.databricks.com",
    }
    for rule in runtime.rewrites:
        assert rule.scheme == "bearer"
        assert rule.synthetic and rule.synthetic.startswith(SYNTHETIC_CREDENTIAL_PREFIX)
        # The rule resolves the live token lazily via the provider.
        assert rule.resolve_secret().startswith("live-")

    assert runtime.helper_env_updates["DATABRICKS_CONFIG_PROFILE"] == "wsA"

    assert len(runtime.sandbox_files) == 1
    cfg = runtime.sandbox_files[0]
    assert cfg.env_var == "DATABRICKS_CONFIG_FILE"
    assert cfg.mode == 0o600
    assert "[wsA]" in cfg.content and "[wsB]" in cfg.content
    assert "host = https://a.cloud.databricks.com" in cfg.content
    # Placeholders only — no live token ever lands in the sandbox file.
    assert "live-wsA" not in cfg.content and "live-wsB" not in cfg.content
    assert cfg.content.count(SYNTHETIC_CREDENTIAL_PREFIX) == 2


def test_databricks_runtime_rejects_same_host_profiles() -> None:
    """Two profiles on the same workspace host collide in the host-keyed table."""
    spec = DatabricksProxySpec(
        profiles=[
            DatabricksProfileBinding(profile="p1"),
            DatabricksProfileBinding(profile="p2"),
        ]
    )

    def factory(profile: str) -> DatabricksProfileTokenProvider:
        return DatabricksProfileTokenProvider(
            profile,
            config_factory=lambda _p: _FakeConfig("https://same.cloud.databricks.com", ["t"]),
        )

    with pytest.raises(OmnigentError, match="resolve to workspace host"):
        _prepare_databricks_runtime(spec, CredentialProxyRuntime(), provider_factory=factory)


def _managed_gateway_spec(
    workspace_host: str = "https://workspace.example.com",
    *,
    profile: str = "security-profile",
) -> CredentialProxySpec:
    source = CredentialSourceSpec(
        kind="databricks_profile",
        databricks_profile=profile,
        workspace_host=workspace_host,
    )
    return CredentialProxySpec(
        entries=[
            _bearer_entry("gateway.example.com", env_var=CODEX_GATEWAY_TOKEN_ENV, source=source)
        ]
    )


def _write_profile(
    monkeypatch: pytest.MonkeyPatch, home: Path, body: str, *, profile: str = "security-profile"
) -> Path:
    monkeypatch.setenv("HOME", str(home))
    config_file = home / ".databrickscfg"
    config_file.write_text(f"[{profile}]\n{body}")
    return config_file


def _worker_policy(tmp_path: Path) -> SandboxPolicy:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return SandboxPolicy("linux_bwrap", True, [], [workspace], [], False)


def _fake_cli(directory: Path, content: bytes = b"\x7fELF\x02\x01\x01") -> Path:
    # Never executed: tests fake the SDK subprocess boundary.
    directory.mkdir(parents=True, exist_ok=True)
    cli = directory / "databricks"
    cli.write_bytes(content)
    cli.chmod(0o755)
    return cli


def _use_managed_provider(
    monkeypatch: pytest.MonkeyPatch, home: Path, fake: _FakeConfig
) -> list[tuple[str, str | None]]:
    """Fake only the SDK config boundary; managed construction stays production.

    The profile file mirrors the fake host and strategy so pre-SDK validation
    passes. Returns the ``(profile, auth_type)`` pairs the SDK was asked for.
    """
    _write_profile(monkeypatch, home, f"host = {fake.host}\nauth_type = {fake.auth_type}\n")
    requests: list[tuple[str, str | None]] = []

    def sdk_config(profile: str, *, auth_type: str | None = None) -> _FakeConfig:
        requests.append((profile, auth_type))
        return fake

    monkeypatch.setattr("omnigent.inner.credential_proxy._databricks_config", sdk_config)
    return requests


@pytest.mark.parametrize("auth_type", ["pat", "oauth-m2m"])
def test_gateway_databricks_source_delegates_every_request_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_type: str
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    # Each SDK call stands in for a token that expired inside a former cache window.
    fake = _FakeConfig(
        "https://workspace.example.com", ["token-1", "token-2"], auth_type=auth_type
    )
    sdk_requests = _use_managed_provider(monkeypatch, tmp_path, fake)
    spec = _managed_gateway_spec()

    with pytest.raises(ValueError, match="reserved for the managed Codex gateway"):
        prepare_credential_proxy_runtime(spec, parent_env={})
    rule = prepare_credential_proxy_runtime(
        spec, parent_env={}, allow_managed_codex_gateway=True
    ).rewrites[0]

    assert rule.real_secret is None
    assert rule.resolve_secret() == "token-1"
    assert rule.resolve_secret() == "token-2"
    assert fake.authenticate_calls == 2
    assert sdk_requests == [("security-profile", auth_type)]


@pytest.mark.parametrize(
    "profile_body",
    [
        "host = https://other.example.com\n",
        "host = https://workspace.example.com:0\n",
        # Browser login caches credentials outside the protected profile files.
        "host = https://workspace.example.com\nauth_type = external-browser\n",
        "host = https://workspace.example.com\nauth_type = azure-cli\n",
        # Like the SDK, a named profile does not inherit [DEFAULT] fields.
        "\n[DEFAULT]\nhost = https://workspace.example.com\ntoken = default-token\n",
    ],
    ids=["other-workspace", "port-zero", "external-browser", "azure-cli", "no-default-inherit"],
)
def test_gateway_databricks_source_rejects_profile_before_sdk_authentication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile_body: str
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    _write_profile(monkeypatch, tmp_path, profile_body)
    # SDK config construction authenticates, so neither it nor a CLI may run.
    monkeypatch.setattr(
        "omnigent.inner.credential_proxy._databricks_config",
        Mock(side_effect=AssertionError("SDK config must not be built")),
    )
    monkeypatch.setattr(
        "omnigent.inner.credential_proxy.DatabricksProfileTokenProvider",
        Mock(side_effect=AssertionError("provider must not be built")),
    )

    with pytest.raises(OmnigentError, match=r"configured workspace|supports only"):
        prepare_credential_proxy_runtime(
            _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
        )


@pytest.mark.parametrize("profile", ["security-profile", "DEFAULT"])
def test_gateway_databricks_pat_profile_authenticates_through_sdk(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: str
) -> None:
    sdk_config = pytest.importorskip("databricks.sdk.config")
    _clear_databricks_auth_env(monkeypatch)
    # Host metadata discovery is network I/O unrelated to strategy selection.
    monkeypatch.setattr(sdk_config.Config, "_resolve_host_metadata", lambda _self: None)
    _write_profile(
        monkeypatch,
        tmp_path,
        "host = https://workspace.example.com\ntoken = profile-token\n",
        profile=profile,
    )

    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(profile=profile), parent_env={}, allow_managed_codex_gateway=True
    ).rewrites[0]

    assert rule.resolve_secret() == "profile-token"


def test_gateway_databricks_sdk_config_failure_hides_sdk_detail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sdk_config = pytest.importorskip("databricks.sdk.config")
    _clear_databricks_auth_env(monkeypatch)
    monkeypatch.setattr(sdk_config.Config, "_resolve_host_metadata", lambda _self: None)
    # An explicit PAT strategy without a token fails inside SDK config construction.
    _write_profile(
        monkeypatch, tmp_path, "host = https://workspace.example.com\nauth_type = pat\n"
    )

    with pytest.raises(OmnigentError, match="Cannot load Databricks profile") as failure:
        prepare_credential_proxy_runtime(
            _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
        )
    # The SDK message echoes the resolved config; only generic guidance remains.
    assert "cannot configure default credentials" not in "".join(
        traceback.format_exception(failure.value)
    )
    assert "databricks auth login --profile security-profile" in str(failure.value)


_SUPPORTED_CLI = {"Major": 0, "Minor": 250, "Patch": 0}
_FUTURE = "2999-01-01T00:00:00"


@pytest.mark.parametrize(
    "cli_version,expiry,token_type",
    [
        (_SUPPORTED_CLI, _FUTURE, "Bearer"),
        ({"Major": 0, "Minor": 200, "Patch": 0}, _FUTURE, "Bearer"),
        (None, _FUTURE, "Bearer"),
        # Older CLIs can hand back a stale cached token.
        (_SUPPORTED_CLI, "2000-01-01T00:00:00", "Bearer"),
        (_SUPPORTED_CLI, _FUTURE, "MAC"),
    ],
    ids=[
        "profile-supported",
        "profile-unsupported",
        "detection-failed",
        "expired-token",
        "non-bearer",
    ],
)
def test_gateway_databricks_cli_auth_stays_pinned_to_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cli_version: dict[str, int] | None,
    expiry: str,
    token_type: str,
) -> None:
    credentials_provider = pytest.importorskip("databricks.sdk.credentials_provider")
    _clear_databricks_auth_env(monkeypatch)
    commands: list[list[str]] = []

    def run_cli(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(list(argv))
        if argv[1] == "version":
            if cli_version is None:
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 0, json.dumps(cli_version).encode(), b"")
        payload = {"access_token": "cli-token", "token_type": token_type, "expiry": expiry}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(credentials_provider, "_run_subprocess", run_cli)
    # The SDK's own CLI strategy may fall back to --host, so it must never run.
    monkeypatch.setattr(
        "omnigent.inner.credential_proxy._databricks_config",
        Mock(side_effect=AssertionError("SDK config must not be built")),
    )
    # The SDK caches version probes per CLI path; tmp_path is unique per case.
    cli_path = str(_fake_cli(tmp_path / "bin").resolve())
    _write_profile(
        monkeypatch,
        tmp_path,
        "host = https://workspace.example.com\nauth_type = databricks-cli\n"
        f"databricks_cli_path = {cli_path}\n",
    )
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(),
        parent_env={},
        sandbox=_worker_policy(tmp_path),
        allow_managed_codex_gateway=True,
    ).rewrites[0]
    assert commands == []

    supported = cli_version == _SUPPORTED_CLI
    if supported and expiry == _FUTURE and token_type == "Bearer":
        assert rule.resolve_secret() == "cli-token"
    else:
        # Without --profile support the CLI could pick another same-host profile.
        with pytest.raises(CredentialSourceUnavailable):
            rule.resolve_secret()
    token_commands = [argv for argv in commands if argv[1] == "auth"]
    expected = [[cli_path, "auth", "token", "--profile", "security-profile"]]
    assert token_commands == (expected if supported else [])


def test_gateway_databricks_cli_token_command_is_bounded_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    credentials_provider = pytest.importorskip("databricks.sdk.credentials_provider")
    _clear_databricks_auth_env(monkeypatch)
    token_timeouts: list[object] = []
    hang_next_token_command = True

    def run_cli(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal hang_next_token_command
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, 0, json.dumps(_SUPPORTED_CLI).encode(), b"")
        token_timeouts.append(kwargs.get("timeout"))
        if hang_next_token_command:
            hang_next_token_command = False
            raise subprocess.TimeoutExpired(argv, float(kwargs["timeout"]))  # type: ignore[arg-type]
        payload = {"access_token": "cli-token", "token_type": "Bearer", "expiry": _FUTURE}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(credentials_provider, "_run_subprocess", run_cli)
    cli = _fake_cli(tmp_path / "bin")
    _write_profile(
        monkeypatch,
        tmp_path,
        "host = https://workspace.example.com\nauth_type = databricks-cli\n"
        f"databricks_cli_path = {cli}\n",
    )
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(),
        parent_env={},
        sandbox=_worker_policy(tmp_path),
        allow_managed_codex_gateway=True,
    ).rewrites[0]

    # A hung CLI fails this request instead of holding the provider lock forever.
    with pytest.raises(CredentialSourceUnavailable) as failure:
        rule.resolve_secret()
    assert "timed out" not in str(failure.value)
    assert rule.resolve_secret() == "cli-token"
    assert token_timeouts == [30, 30]


def test_bounded_cli_token_command_kills_and_reaps_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("databricks.sdk.credentials_provider")
    monkeypatch.setattr("omnigent.inner.credential_proxy._COMMAND_SOURCE_TIMEOUT_SECONDS", 0.5)
    pid_file = tmp_path / "pid"
    script = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(60)"
    )

    with pytest.raises(OSError, match="timed out"):
        _run_bounded_cli_token_command([sys.executable, "-c", script])

    # The child is killed and reaped, so its pid no longer exists.
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.parametrize(
    "cli_location,diagnostic",
    [
        ("workspace", "trusted executable outside sandbox-writable"),
        # A trusted wrapper whose interpreter (or PATH lookup) the agent controls.
        ("wrapper-writable-interpreter", "native `databricks` executable"),
        ("wrapper-env-lookup", "native `databricks` executable"),
        ("inactive-sandbox", "active sandbox policy"),
    ],
)
def test_gateway_databricks_cli_in_sandbox_writable_path_is_rejected_before_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cli_location: str, diagnostic: str
) -> None:
    credentials_provider = pytest.importorskip("databricks.sdk.credentials_provider")
    _clear_databricks_auth_env(monkeypatch)
    run_cli = Mock(side_effect=AssertionError("CLI must not run"))
    monkeypatch.setattr(credentials_provider, "_run_subprocess", run_cli)
    policy = _worker_policy(tmp_path)
    writable_bin = policy.write_roots[0] / ".venv" / "bin"
    if cli_location == "workspace":
        # The agent could replace a workspace-installed CLI that the parent then runs.
        cli = _fake_cli(writable_bin)
    elif cli_location == "wrapper-writable-interpreter":
        interpreter = _fake_cli(writable_bin)
        cli = _fake_cli(tmp_path / "bin", f"#!{interpreter}\n".encode())
    elif cli_location == "wrapper-env-lookup":
        monkeypatch.setenv("PATH", f"{writable_bin}{os.pathsep}{os.environ['PATH']}")
        cli = _fake_cli(tmp_path / "bin", b"#!/usr/bin/env python3\n")
    else:
        cli = _fake_cli(tmp_path / "bin")
        policy = replace(policy, active=False)
    _write_profile(
        monkeypatch,
        tmp_path,
        "host = https://workspace.example.com\nauth_type = databricks-cli\n"
        f"databricks_cli_path = {cli}\n",
    )

    with pytest.raises(OmnigentError, match=re.escape(diagnostic)):
        prepare_credential_proxy_runtime(
            _managed_gateway_spec(),
            parent_env={},
            sandbox=policy,
            allow_managed_codex_gateway=True,
        )
    run_cli.assert_not_called()


def test_gateway_databricks_cli_replaced_after_preparation_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    credentials_provider = pytest.importorskip("databricks.sdk.credentials_provider")
    _clear_databricks_auth_env(monkeypatch)
    commands: list[list[str]] = []

    def run_cli(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(list(argv))
        if argv[1] == "version":
            version = {"Major": 0, "Minor": 250, "Patch": 0}
            return subprocess.CompletedProcess(argv, 0, json.dumps(version).encode(), b"")
        payload = {
            "access_token": "cli-token",
            "token_type": "Bearer",
            "expiry": "2999-01-01T00:00:00",
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")

    monkeypatch.setattr(credentials_provider, "_run_subprocess", run_cli)
    cli = _fake_cli(tmp_path / "bin")
    _write_profile(
        monkeypatch,
        tmp_path,
        "host = https://workspace.example.com\nauth_type = databricks-cli\n"
        f"databricks_cli_path = {cli}\n",
    )
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(),
        parent_env={},
        sandbox=_worker_policy(tmp_path),
        allow_managed_codex_gateway=True,
    ).rewrites[0]
    assert rule.resolve_secret() == "cli-token"
    calls_before_swap = len(commands)

    # A replacement at the validated path, even one reusing the freed inode
    # number, must not run with the real credentials.
    cli.unlink()
    _fake_cli(tmp_path / "bin", b"\x7fELF\x02\x01\x01\x00replacement")
    with pytest.raises(CredentialSourceUnavailable):
        rule.resolve_secret()
    assert len(commands) == calls_before_swap


# Independent representatives of each selector family; the SDK drift tests
# below guard completeness against the installed SDK.
@pytest.mark.parametrize(
    "ambient_name",
    [
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ARM_CLIENT_SECRET",
        "AZURE_CONFIG_DIR",
        "CLOUDSDK_CONFIG",
        "DATABRICKS_AUTH_TYPE",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_CONFIG_FILE",
        "DATABRICKS_GROUP_ID",
        "DATABRICKS_HOST",
        "DATABRICKS_OIDC_TOKEN",
        "DATABRICKS_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CREDENTIALS",
        "SERVING_CREDENTIALS_DIR",
        "SYSTEM_ACCESSTOKEN",
    ],
)
def test_gateway_databricks_source_rejects_ambient_credentials(
    monkeypatch: pytest.MonkeyPatch, ambient_name: str
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    monkeypatch.setenv(ambient_name, "ambient-value")
    factory = Mock()
    monkeypatch.setattr("omnigent.inner.credential_proxy.DatabricksProfileTokenProvider", factory)

    with pytest.raises(OmnigentError, match=ambient_name):
        prepare_credential_proxy_runtime(
            _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
        )
    factory.assert_not_called()


def test_gateway_databricks_ambient_blocklist_tracks_sdk_auth_fields() -> None:
    sdk_config = pytest.importorskip("databricks.sdk.config")
    Config, ConfigAttribute = sdk_config.Config, sdk_config.ConfigAttribute

    # Every other environment-backed SDK field must be classified as ambient
    # auth, so a new SDK selector fails here until it is reviewed.
    non_auth_fields = {
        "cluster_id",
        "warehouse_id",
        "serverless_compute_id",
        "debug_truncate_bytes",
        "rate_limit",
        "disable_async_token_refresh",
        "disable_experimental_files_api_client",
        "disable_oauth_refresh_token",
    }
    sdk_auth_env = {
        env_name
        for name, attribute in vars(Config).items()
        if isinstance(attribute, ConfigAttribute) and name not in non_auth_fields
        # The SDK reads aliases as well as the primary variable.
        for env_name in (attribute.env, *(getattr(attribute, "env_aliases", None) or ()))
        if env_name is not None
    }

    assert {"DATABRICKS_GROUP_ID", "DATABRICKS_OIDC_TOKEN_FILE"} <= sdk_auth_env
    assert sdk_auth_env <= _DATABRICKS_AMBIENT_AUTH_ENV


def test_gateway_databricks_ambient_blocklist_tracks_sdk_strategy_environment() -> None:
    credentials_provider = pytest.importorskip("databricks.sdk.credentials_provider")
    import inspect
    import re

    from databricks.sdk import oidc_token_supplier

    # Strategies also read environment directly; only these names are not
    # authority selectors (search path, or Azure DevOps metadata that is
    # ignored without SYSTEM_ACCESSTOKEN).
    non_selectors = {
        "PATH",
        "SYSTEM_HOSTTYPE",
        "SYSTEM_JOBID",
        "SYSTEM_PLANID",
        "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
        "SYSTEM_TEAMPROJECTID",
    }
    source = inspect.getsource(credentials_provider) + inspect.getsource(oidc_token_supplier)
    strategy_env = set(re.findall(r"(?:environ(?:\.get\(|\[)|getenv\()[\"']([A-Z0-9_]+)", source))

    assert "SERVING_CREDENTIALS_DIR" in strategy_env
    assert strategy_env - non_selectors <= _DATABRICKS_AMBIENT_AUTH_ENV


def test_gateway_databricks_source_allows_matching_selected_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "security-profile")
    _use_managed_provider(
        monkeypatch, tmp_path, _FakeConfig("https://workspace.example.com", ["token"])
    )

    runtime = prepare_credential_proxy_runtime(
        _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
    )
    assert runtime.rewrites[0].resolve_secret() == "token"


def test_databricks_provider_keeps_supported_ambient_config_selectors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sdk_config = pytest.importorskip("databricks.sdk.config")
    _clear_databricks_auth_env(monkeypatch)
    # Host metadata discovery is network I/O unrelated to profile selection.
    monkeypatch.setattr(sdk_config.Config, "_resolve_host_metadata", lambda _self: None)
    config_file = tmp_path / "databrickscfg"
    config_file.write_text(
        "[security-profile]\nhost = https://workspace.example.com\ntoken = security-token\n"
        "[other-profile]\nhost = https://other.example.com\ntoken = other-token\n"
    )
    # Shared consumers (databricks_cli bindings, native Antigravity) select a
    # config file and an explicit profile independently of the ambient profile.
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "other-profile")

    provider = DatabricksProfileTokenProvider("security-profile")

    assert provider.workspace_url == "https://workspace.example.com"
    assert provider.resolve() == "security-token"


def test_databricks_provider_coalesces_concurrent_refresh() -> None:
    fake = _FakeConfig("https://workspace.example.com", ["token-1", "token-2"])
    clock = {"now": 0.0}
    provider = DatabricksProfileTokenProvider(
        "security-profile",
        refresh_interval=10.0,
        config_factory=lambda _profile: fake,
        clock=lambda: clock["now"],
    )
    assert provider.resolve() == "token-1"
    clock["now"] = 11.0
    ready = Barrier(8)

    def resolve_together(_index: int) -> str:
        ready.wait()
        return provider.resolve()

    with ThreadPoolExecutor(max_workers=8) as executor:
        tokens = list(executor.map(resolve_together, range(8)))

    assert tokens == ["token-2"] * 8
    assert fake.authenticate_calls == 2


def test_gateway_databricks_source_rejects_ambient_override_after_successful_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    fake = _FakeConfig("https://workspace.example.com", ["token"])
    _use_managed_provider(monkeypatch, tmp_path, fake)
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
    ).rewrites[0]
    assert rule.resolve_secret() == "token"

    # The SDK may still hold that token, but it must not be used once an
    # ambient selector appears.
    monkeypatch.setenv("DATABRICKS_GROUP_ID", "ambient-group")
    with pytest.raises(CredentialSourceUnavailable) as failure:
        rule.resolve_secret()
    assert failure.value.operator_hint is not None
    assert "DATABRICKS_GROUP_ID" in failure.value.operator_hint
    assert fake.authenticate_calls == 1


def test_gateway_databricks_source_rejects_profile_rebound_to_another_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    fake = _FakeConfig("https://workspace.example.com", ["workspace-token", "other-token"])
    _use_managed_provider(monkeypatch, tmp_path, fake)
    config_file = tmp_path / ".databrickscfg"
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
    ).rewrites[0]
    assert rule.resolve_secret() == "workspace-token"

    # CLI-backed refresh selects by profile name, so the next mint targets the
    # rebound workspace even though the SDK config still holds the old host.
    config_file.write_text("[security-profile]\nhost = https://other.example.com\n")
    with pytest.raises(CredentialSourceUnavailable) as failure:
        rule.resolve_secret()
    assert failure.value.operator_hint is not None
    assert "no longer targets configured workspace" in failure.value.operator_hint
    assert fake.authenticate_calls == 2


def test_gateway_databricks_profile_load_failure_hides_credential_file_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    # configparser reports the whole malformed line, which here holds a secret.
    (tmp_path / ".databrickscfg").write_text(
        "[security-profile]\nhost = https://workspace.example.com\nsynthetic-secret-line\n"
    )

    with pytest.raises(OmnigentError, match="Cannot load Databricks profile") as failure:
        prepare_credential_proxy_runtime(
            _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
        )
    diagnostics = "".join(traceback.format_exception(failure.value))
    assert "synthetic-secret-line" not in diagnostics
    assert "databricks auth login --profile security-profile" in str(failure.value)


@pytest.mark.parametrize(
    "outcomes",
    [
        [RuntimeError("login required: sdk-detail")],
        ["initial-token", RuntimeError("login required: sdk-detail")],
    ],
    ids=["initial-failure", "failure-after-success"],
)
def test_gateway_databricks_auth_failure_refuses_without_sdk_detail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcomes: list[str | Exception]
) -> None:
    _clear_databricks_auth_env(monkeypatch)
    # Failures come from the SDK config boundary through the production wrapper.
    fake = _FakeConfig("https://workspace.example.com", outcomes)
    _use_managed_provider(monkeypatch, tmp_path, fake)
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(), parent_env={}, allow_managed_codex_gateway=True
    ).rewrites[0]

    if len(outcomes) == 2:
        assert rule.resolve_secret() == "initial-token"
    # A failed refresh never replays the earlier bearer.
    with pytest.raises(CredentialSourceUnavailable) as failure:
        rule.resolve_secret()
    assert failure.value.operator_hint is not None
    assert "databricks auth login --profile security-profile" in failure.value.operator_hint
    assert "sdk-detail" not in str(failure.value)
    assert "sdk-detail" not in failure.value.operator_hint
    assert fake.authenticate_calls == len(outcomes)
