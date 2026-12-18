"""Unit tests for omnigent.inner.credential_proxy.

These cover the parent-side runtime: secret resolution from
``env`` / ``file`` / ``command`` sources, the default swap-on-access
model (nothing injected into the sandbox), and the opt-in synthetic
placeholder minting for ``inject_env`` entries. The end-to-end swap /
injection through a real sandbox + proxy is covered in
``tests/inner/sandbox/test_egress_e2e.py``.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.credential_proxy import (
    CODEX_GATEWAY_TOKEN_ENV,
    SYNTHETIC_CREDENTIAL_PREFIX,
    CredentialProxyRuntime,
    CredentialSourceUnavailable,
    DatabricksProfileTokenProvider,
    _CachedProfileToken,
    _prepare_databricks_runtime,
    prepare_credential_proxy_runtime,
)
from omnigent.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
    DatabricksProfileBinding,
    DatabricksProxySpec,
)
from omnigent.inner.model_auth import ProviderAuthRequired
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

    def __init__(self, host: str, tokens: list[str]) -> None:
        self.host = host
        self._tokens = tokens
        self.authenticate_calls = 0

    def authenticate(self) -> dict[str, str]:
        idx = min(self.authenticate_calls, len(self._tokens) - 1)
        self.authenticate_calls += 1
        return {"Authorization": f"Bearer {self._tokens[idx]}"}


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
) -> CredentialProxySpec:
    source = CredentialSourceSpec(
        kind="databricks_profile",
        databricks_profile="security-profile",
        workspace_host=workspace_host,
    )
    return CredentialProxySpec(
        entries=[
            _bearer_entry("gateway.example.com", env_var=CODEX_GATEWAY_TOKEN_ENV, source=source)
        ]
    )


def _worker_policy(tmp_path: Path) -> SandboxPolicy:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return SandboxPolicy("linux_bwrap", True, [], [workspace], [], False)


def _jwt(expires_at: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expires_at}).encode()).rstrip(b"=")
    return f"header.{payload.decode()}.signature"


def _trust_profile_auth_helper(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[str | Exception]
) -> tuple[list[dict[str, object]], list[SandboxPolicy]]:
    """Stand in for the trusted profile auth helper, covered in test_model_auth."""
    executable = object()
    mints: list[dict[str, object]] = []
    validated: list[SandboxPolicy] = []

    async def mint_profile_token(**kwargs: object) -> str:
        mints.append(kwargs)
        outcome = outcomes[min(len(mints), len(outcomes)) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("omnigent.inner.model_auth._resolve_auth_executable", lambda: executable)
    monkeypatch.setattr("omnigent.inner.model_auth._pin_auth_python_runtime", lambda found: found)
    monkeypatch.setattr(
        "omnigent.inner.model_auth._validate_auth_runtime",
        lambda found, policy: validated.append(policy),
    )
    monkeypatch.setattr("omnigent.inner.model_auth.mint_profile_token", mint_profile_token)
    return mints, validated


def test_managed_gateway_source_mints_through_the_trusted_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Host-injected workspace selectors must not block managed auth; the
    # helper runs with a scrubbed environment instead.
    monkeypatch.setenv("DATABRICKS_WORKSPACE_ID", "1234567890")
    monkeypatch.setenv("DATABRICKS_TOKEN", "ambient-token")
    mints, validated = _trust_profile_auth_helper(monkeypatch, ["opaque-token"])
    policy = _worker_policy(tmp_path)
    spec = _managed_gateway_spec()

    with pytest.raises(ValueError, match="reserved for the managed Codex gateway"):
        prepare_credential_proxy_runtime(spec, parent_env={}, sandbox=policy)
    rule = prepare_credential_proxy_runtime(
        spec, parent_env={}, sandbox=policy, allow_managed_codex_gateway=True
    ).rewrites[0]

    # Minting is lazy; the helper is validated against the worker policy up front.
    assert mints == []
    assert validated == [policy]
    assert rule.real_secret is None
    assert rule.resolve_secret() == "opaque-token"
    assert rule.resolve_secret() == "opaque-token"
    assert len(mints) == 1
    assert mints[0]["host"] == "https://workspace.example.com"
    assert mints[0]["profile"] == "security-profile"


@pytest.mark.parametrize(
    "case,diagnostic",
    [
        ("untrusted-helper", "trusted profile authentication helper"),
        ("inactive-sandbox", "active sandbox policy"),
        ("http-workspace", "HTTPS origin"),
    ],
)
def test_managed_gateway_source_rejects_untrusted_setup_before_minting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str, diagnostic: str
) -> None:
    mints, _validated = _trust_profile_auth_helper(monkeypatch, ["token"])
    policy = _worker_policy(tmp_path)
    spec = _managed_gateway_spec()
    if case == "untrusted-helper":
        # A helper reachable through a sandbox write grant could run as the parent.
        def reject(_found: object, _policy: SandboxPolicy) -> None:
            raise ValueError("model auth executable must stay outside sandbox-writable paths")

        monkeypatch.setattr("omnigent.inner.model_auth._validate_auth_runtime", reject)
    elif case == "inactive-sandbox":
        policy = SandboxPolicy("none", False, None, [], [], True)
    else:
        spec = _managed_gateway_spec("http://workspace.example.com")

    with pytest.raises(OmnigentError, match=diagnostic):
        prepare_credential_proxy_runtime(
            spec, parent_env={}, sandbox=policy, allow_managed_codex_gateway=True
        )
    assert mints == []


def test_managed_gateway_helper_failure_refuses_without_replaying_a_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    auth_required = ProviderAuthRequired.for_authority(
        "https://workspace.example.com", "security-profile"
    )
    # A token inside its refresh margin forces the next request to mint again.
    mints, _validated = _trust_profile_auth_helper(
        monkeypatch, [_jwt(time.time() + 10), auth_required]
    )
    rule = prepare_credential_proxy_runtime(
        _managed_gateway_spec(),
        parent_env={},
        sandbox=_worker_policy(tmp_path),
        allow_managed_codex_gateway=True,
    ).rewrites[0]
    assert rule.resolve_secret().startswith("header.")

    with pytest.raises(CredentialSourceUnavailable) as failure:
        rule.resolve_secret()
    assert str(failure.value) == "Credential source unavailable"
    assert failure.value.operator_hint is not None
    assert failure.value.operator_hint == str(auth_required)
    assert len(mints) == 2


def test_cached_profile_token_reuses_until_its_bounded_expiry() -> None:
    clock = {"now": 1_000.0}
    tokens = iter([_jwt(1_120.0), "opaque-token"])
    minted: list[str] = []

    def mint() -> str:
        minted.append(next(tokens))
        return minted[-1]

    cached = _CachedProfileToken(mint, clock=lambda: clock["now"])

    assert cached() == _jwt(1_120.0)
    # Reused until 30 seconds before the token's own expiry.
    clock["now"] = 1_089.0
    assert cached() == _jwt(1_120.0)
    clock["now"] = 1_091.0
    assert cached() == "opaque-token"
    # An opaque token is reused for at most five minutes minus the margin.
    clock["now"] = 1_091.0 + 269.0
    assert cached() == "opaque-token"
    assert len(minted) == 2


def test_cached_profile_token_recovers_after_a_failed_refresh() -> None:
    clock = {"now": 1_000.0}
    outcomes: list[str | Exception] = ["first-token", RuntimeError("helper failed"), "next-token"]

    def mint() -> str:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    cached = _CachedProfileToken(mint, clock=lambda: clock["now"])
    assert cached() == "first-token"
    # Past the opaque-token reuse deadline, a failed mint is not papered over.
    clock["now"] = 1_000.0 + 271.0
    with pytest.raises(RuntimeError, match="helper failed"):
        cached()
    assert cached() == "next-token"
    assert outcomes == []


def test_cached_profile_token_coalesces_concurrent_refresh() -> None:
    started = threading.Event()
    release = threading.Event()
    minted: list[str] = []

    def slow_mint() -> str:
        started.set()
        assert release.wait(timeout=5)
        minted.append("shared-token")
        return "shared-token"

    cached = _CachedProfileToken(slow_mint, clock=lambda: 1_000.0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(cached)
        assert started.wait(timeout=5)
        # Later callers wait on the in-flight mint instead of starting their own.
        waiters = [pool.submit(cached) for _ in range(3)]
        release.set()
        results = [first.result(timeout=5), *(waiter.result(timeout=5) for waiter in waiters)]

    assert results == ["shared-token"] * 4
    assert minted == ["shared-token"]


def test_cached_profile_token_rejects_a_token_that_expires_while_minting() -> None:
    clock = {"now": 1_000.0}

    def slow_mint() -> str:
        # The helper finishes after the token it returns has already expired.
        clock["now"] = 1_010.0
        return _jwt(1_005.0)

    cached = _CachedProfileToken(slow_mint, clock=lambda: clock["now"])

    with pytest.raises(ValueError, match="credential is invalid"):
        cached()
    # Nothing was cached, so the next request mints again instead of reusing it.
    with pytest.raises(ValueError, match="credential is invalid"):
        cached()
