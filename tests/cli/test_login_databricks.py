"""Tests for ``omnigent login`` against Databricks-fronted servers.

Covers the two Databricks deployment shapes the login probe detects:

- Databricks Apps (the edge 302s unauthenticated requests to the
  workspace OIDC authorize endpoint), and
- workspace-hosted omnigent (the API proxy answers 401 with a
  ``WWW-Authenticate: Bearer realm="DatabricksRealm"`` challenge),

plus the guard rails: the ``databricks`` extra gate, the
``databricks auth login`` fallback when no cached grant resolves, the
app-rejects-token failure, and non-interference with accounts mode.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import click
import httpx
import pytest
from click.testing import CliRunner

import omnigent.cli as cli_mod

cli_group = cli_mod.cli

_APPS_URL = "https://myapp-1234.aws.databricksapps.com"
_WORKSPACE = "https://example.databricks.com"
# The login pins ``--profile`` to the workspace's first DNS label.
_PROFILE = "example"
_APPS_REDIRECT = f"{_WORKSPACE}/oidc/oauth2/v2.0/authorize?client_id=abc&response_type=code"
_WORKSPACE_API_URL = f"{_WORKSPACE}/api/2.0/omnigent"


@dataclass
class _FakeHttpx:
    """Scripted ``httpx.get`` replacement returning real Responses.

    :param responses: Queue of responses returned in call order.
    :param requests: URLs and Authorization headers seen, in order.
    """

    responses: list[httpx.Response]
    requests: list[dict[str, str | None]] = field(default_factory=list)

    def get(self, url: str, **kwargs: object) -> httpx.Response:
        """Pop and return the next scripted response.

        :param url: The requested URL.
        :param kwargs: httpx.get kwargs (headers, timeout).
        :returns: The next scripted :class:`httpx.Response`.
        """
        headers = kwargs.get("headers")
        auth = headers.get("Authorization") if isinstance(headers, dict) else None
        verifier = headers.get("X-Omnigent-Code-Verifier") if isinstance(headers, dict) else None
        self.requests.append(
            {
                "url": url,
                "authorization": auth,
                "params": kwargs.get("params"),
                "verifier": verifier,
            }
        )
        return self.responses.pop(0)


def _response(
    status: int,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> httpx.Response:
    """Build a real httpx.Response for the scripted transport.

    :param status: HTTP status code, e.g. ``302``.
    :param headers: Response headers, e.g. ``{"location": "https://..."}``.
    :param body: Optional JSON body.
    :returns: A real :class:`httpx.Response` (so header/json parsing in
        production runs for real).
    """
    return httpx.Response(
        status,
        headers=headers or {},
        content=json.dumps(body).encode() if body is not None else b"",
        request=httpx.Request("GET", "https://probe.invalid/v1/me"),
    )


@pytest.fixture(autouse=True)
def token_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect auth_tokens.json and the global config to a temp dir.

    Logging in stores an auth record (auth_tokens.json, same seam as
    test_cli_auth) and, on success, persists the just-logged-in server as
    the user-level default (config.yaml, via OMNIGENT_CONFIG_HOME). Both
    are redirected here so tests never touch the developer's real
    ``~/.omnigent``.

    :param tmp_path: Pytest temp directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The temp directory path.
    """
    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    return tmp_path


@dataclass
class _FakeLoginProcess:
    """Stand-in for the ``databricks auth login`` ``Popen`` handle.

    - ``stalls``: ``wait`` calls that time out before it exits with ``returncode``.
    - ``raise_on_wait``: raised by each ``wait`` until the process is signalled.
    - ``after_terminate``: after SIGTERM it exits, ignores the signal, or its wait is interrupted.
    - ``events``: waits and signals, in order.
    """

    stalls: int = 0
    returncode: int = 0
    raise_on_wait: type[BaseException] | None = None
    after_terminate: Literal["exit", "ignore", "interrupt"] = "exit"
    wait_timeouts: list[float | None] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    terminated: bool = False
    killed: bool = False
    args: tuple[str, ...] = ("databricks", "auth", "login")

    def __enter__(self) -> _FakeLoginProcess:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        self.events.append("wait")
        if self.killed or (self.terminated and self.after_terminate == "exit"):
            return self.returncode
        if self.terminated and self.after_terminate == "interrupt":
            raise KeyboardInterrupt
        if not self.terminated and self.raise_on_wait is not None:
            raise self.raise_on_wait()
        if not self.terminated and len(self.wait_timeouts) > self.stalls:
            return self.returncode
        raise subprocess.TimeoutExpired("databricks auth login", timeout or 0)

    def terminate(self) -> None:
        self.terminated = True
        self.events.append("terminate")

    def kill(self) -> None:
        self.killed = True
        self.events.append("kill")


def _patch_login_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake_httpx: _FakeHttpx,
    sdk_installed: bool = True,
    cached_tokens: list[str | None] | None = None,
    host_needs_selector: bool = False,
    default_workspace_id: str | None = None,
    auth_info_org_ids: list[str | None] | None = None,
    login_process: _FakeLoginProcess | None = None,
    ssh_session: bool = False,
    callback_forwarded: bool = False,
) -> list[str]:
    """Patch the login command's collaborators for a scripted run.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param fake_httpx: Scripted httpx.get replacement.
    :param sdk_installed: What ``databricks_sdk_installed()`` reports.
    :param cached_tokens: Successive workspace auth token
        results, e.g. ``[None, "tok"]`` for "no cached grant, then a
        token after ``databricks auth login`` runs". Defaults to a
        cached token on first try.
    :param host_needs_selector: What ``_databricks_host_needs_org_selector``
        reports for the discovery-metadata check. Defaults to ``False`` so tests
        never touch the real ``/.well-known/databricks-config`` endpoint.
    :param default_workspace_id: What ``_databricks_default_workspace_id``
        returns — the workspace the CLI recorded for the host. Defaults to
        ``None`` so tests never read the developer's real ``~/.databrickscfg``.
    :param auth_info_org_ids: When given, collects the ``org_id`` each
        workspace auth lookup was asked for.
    :param login_process: The handle ``databricks auth login`` runs as.
        Defaults to one that exits 0 on the first ``wait``.
    :param ssh_session: Whether the command runs inside an SSH session
        (``SSH_CONNECTION`` set). The SSH vars are cleared otherwise so a
        developer's own SSH shell can't leak into the assertions.
    :param callback_forwarded: Whether the sandbox bootstrap drives this login and
        forwards the callback port itself (``OMNIGENT_LOGIN_CALLBACK_FORWARDED`` set).
    :returns: A list capturing each ``subprocess.Popen`` argv (the
        ``databricks auth login`` invocations).
    """

    monkeypatch.setattr(httpx, "get", fake_httpx.get)
    # URL normalization has its own probe + dedicated tests; identity here
    # keeps each login test's scripted response sequence aligned with the
    # login body's own requests.
    monkeypatch.setattr(cli_mod, "_workspace_api_server_url", lambda server: server)
    # Discovery-metadata + cfg reads are offline by default; account-host tests opt in.
    monkeypatch.setattr(
        cli_mod, "_databricks_host_needs_org_selector", lambda workspace_host: host_needs_selector
    )
    monkeypatch.setattr(
        cli_mod, "_databricks_default_workspace_id", lambda workspace_host: default_workspace_id
    )
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.databricks_sdk_installed",
        lambda: sdk_installed,
    )
    tokens = list(cached_tokens if cached_tokens is not None else ["tok-cached"])

    def _auth_info(
        workspace_host: str, org_id: str | None = None
    ) -> cli_mod._DatabricksWorkspaceAuthInfo | None:
        if auth_info_org_ids is not None:
            auth_info_org_ids.append(org_id)
        token = tokens.pop(0)
        if token is None:
            return None
        return cli_mod._DatabricksWorkspaceAuthInfo(token=token, profile_name=None)

    monkeypatch.setattr(cli_mod, "_databricks_workspace_auth_info", _auth_info)

    login_calls: list[str] = []
    process = login_process if login_process is not None else _FakeLoginProcess()
    real_popen = cli_mod.subprocess.Popen

    def _fake_popen(argv: object, *args: object, **kwargs: object) -> object:
        # Patching ``cli_mod.subprocess`` swaps ``Popen`` on the module itself
        # (``subprocess.run`` goes through it too), so background threads land
        # here as well. Anything that is not the databricks CLI gets the real one.
        program = argv[0] if isinstance(argv, (list, tuple)) else str(argv)
        if Path(program).name != "databricks":
            return real_popen(argv, *args, **kwargs)  # type: ignore[call-overload]
        login_calls.append(" ".join(argv[1:]))  # type: ignore[index]  # drop the binary path
        return process

    monkeypatch.setattr(cli_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    for name in (
        "SSH_CONNECTION",
        "SSH_CLIENT",
        "SSH_TTY",
        cli_mod._BROWSER_LOGIN_CALLBACK_FORWARDED_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    if ssh_session:
        monkeypatch.setenv("SSH_CONNECTION", "203.0.113.5 50022 198.51.100.7 22")
    if callback_forwarded:
        monkeypatch.setenv(cli_mod._BROWSER_LOGIN_CALLBACK_FORWARDED_ENV, "1")
    return login_calls


def test_login_apps_redirect_stores_pointer_record(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """An Apps 302-to-OIDC probe logs in via the workspace and stores a record.

    The record (not a bearer) is what later commands resolve to fresh
    workspace tokens — this is the core of the no-profile Apps CUJ.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    # The pointer record names the workspace parsed from the redirect —
    # a miss means the auth chain would fall back to ambient credentials.
    assert load_databricks_workspace_host(_APPS_URL) == _WORKSPACE
    # The verify call carried the minted workspace bearer to the app.
    assert fake.requests[-1]["authorization"] == "Bearer tok-cached"
    assert "alice@example.com" in result.output


def test_login_workspace_hosted_401_uses_url_host(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A DatabricksRealm 401 (workspace API path) logs in to the URL's host.

    Hosted omnigent lives at ``https://<workspace>/api/2.0/omnigent`` —
    the workspace IS the server host, and the record must key on the full
    server URL (path included).
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
                body={"error_code": 401, "message": "Credential was not sent"},
            ),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", _WORKSPACE_API_URL])

    assert result.exit_code == 0, result.output
    # Keyed by the full server URL (with the /api/2.0/omnigent path) and
    # pointing at the workspace host without the path.
    assert load_databricks_workspace_host(_WORKSPACE_API_URL) == _WORKSPACE


def test_login_account_host_inherits_cli_selected_workspace(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """An account-acting host without ?o= inherits the workspace the CLI recorded.

    Discovery metadata identifies an account-level login host as account-acting (an
    ``account_id`` but no ``workspace_id``). The ``databricks auth login`` flow
    still resolves a workspace and records its id in the profile; the login reads
    it back and routes the account token to it (``params o=…``), succeeding
    unattended — and records the inherited id for later commands.
    """
    from omnigent.cli_auth import load_databricks_org_id, load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
                body={"error_code": 401, "message": "Credential was not sent"},
            ),
            # Verify carrying the inherited selector: the workspace accepts it.
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        host_needs_selector=True,
        default_workspace_id="4242424242424242",
    )

    result = CliRunner().invoke(cli_group, ["login", _WORKSPACE_API_URL])

    assert result.exit_code == 0, result.output
    # The inherited workspace routed the verify probe and was recorded.
    assert fake.requests[-1]["params"] == {"o": "4242424242424242"}
    assert "4242424242424242" in result.output
    assert load_databricks_org_id(_WORKSPACE_API_URL) == "4242424242424242"
    assert load_databricks_workspace_host(_WORKSPACE_API_URL) == _WORKSPACE


def test_login_workspace_hosted_uses_cli_workspace_id_without_metadata(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Workspace-hosted login can route with only the CLI profile workspace id."""
    from omnigent.cli_auth import load_databricks_org_id, load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
                body={"error_code": 401, "message": "Credential was not sent"},
            ),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        host_needs_selector=False,
        default_workspace_id="4242424242424242",
    )

    result = CliRunner().invoke(cli_group, ["login", _WORKSPACE_API_URL])

    assert result.exit_code == 0, result.output
    assert fake.requests[-1]["params"] == {"o": "4242424242424242"}
    assert load_databricks_org_id(_WORKSPACE_API_URL) == "4242424242424242"
    assert load_databricks_workspace_host(_WORKSPACE_API_URL) == _WORKSPACE


@pytest.mark.parametrize(
    ("account_id", "workspace_id", "expected"),
    [
        ("acc-1", None, True),  # account-acting host fronting many workspaces
        ("acc-1", "4242424242424242", False),  # single workspace names its own id
        (None, None, False),  # older regional host: inconclusive, don't block
    ],
)
def test_databricks_host_needs_org_selector_reads_discovery_metadata(
    monkeypatch: pytest.MonkeyPatch,
    account_id: str | None,
    workspace_id: str | None,
    expected: bool,
) -> None:
    """Account-acting hosts (account id, no workspace id) need a ?o= selector.

    The signal is the unauthenticated ``/.well-known/databricks-config``
    document: a workspace id means a single workspace, its absence (with an
    account id) means the host fronts many.
    """
    from types import SimpleNamespace

    import databricks.sdk.oauth as sdk_oauth

    monkeypatch.setattr(
        sdk_oauth,
        "get_host_metadata",
        lambda host: SimpleNamespace(account_id=account_id, workspace_id=workspace_id),
        raising=False,
    )
    assert cli_mod._databricks_host_needs_org_selector("https://host.example") is expected


def test_databricks_host_needs_org_selector_swallows_discovery_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A discovery fetch failure never blocks login (returns False)."""
    import databricks.sdk.oauth as sdk_oauth

    def _boom(host: str) -> object:
        raise ValueError("no route to host")

    monkeypatch.setattr(sdk_oauth, "get_host_metadata", _boom, raising=False)
    assert cli_mod._databricks_host_needs_org_selector("https://host.example") is False


def test_login_workspace_hosted_with_selector_binds_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A workspace mount login carrying ?o=<id> threads the selector and succeeds.

    The selector rides both the browser login (``--host …?o=<id>``, which
    binds the grant to the workspace) and the verify probe (``params o=<id>``,
    which routes to it), and is recorded for later commands.
    """
    from omnigent.cli_auth import load_databricks_org_id, load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
                body={"error_code": 401, "message": "Credential was not sent"},
            ),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    login_calls = _patch_login_env(monkeypatch, fake_httpx=fake, cached_tokens=[None, "tok-fresh"])
    # Mirror production normalization, which drops the ?o= query when expanding
    # to the API mount (the selector travels separately). The default stub is
    # identity, which would leave the query on the record key.
    monkeypatch.setattr(cli_mod, "_workspace_api_server_url", lambda server: server.split("?")[0])

    result = CliRunner().invoke(cli_group, ["login", f"{_WORKSPACE_API_URL}?o=4242424242424242"])

    assert result.exit_code == 0, result.output
    # Selector bound at login (--host …?o=…) and routed at verify (params o=…).
    assert login_calls == [
        f"auth login --host {_WORKSPACE}/?o=4242424242424242 --profile {_PROFILE}"
    ]
    assert fake.requests[-1]["params"] == {"o": "4242424242424242"}
    # Recorded (keyed by the query-less mount) for later request routing.
    assert load_databricks_org_id(_WORKSPACE_API_URL) == "4242424242424242"
    assert load_databricks_workspace_host(_WORKSPACE_API_URL) == _WORKSPACE


@pytest.mark.parametrize("auth_path", ["cached", "refreshed", "header"])
def test_login_rejects_workspace_mismatch_without_changing_login(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, auth_path: str
) -> None:
    """Even an HTTP 200 must not replace a login with a different workspace."""
    from omnigent.cli_auth import store_databricks_auth

    store_databricks_auth(
        _WORKSPACE_API_URL, _WORKSPACE, user_id="previous@example.com", org_id="123456"
    )
    auth_file = token_dir / "auth_tokens.json"
    original_auth = auth_file.read_bytes()
    config_file = token_dir / "config.yaml"
    config_file.write_text("server: https://previous.example.com\n")
    original_config = config_file.read_bytes()
    challenge = _response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'})
    responses = [] if auth_path == "header" else [challenge]
    if auth_path == "refreshed":
        responses.append(_response(403))
    responses.append(
        _response(
            200,
            headers={"x-databricks-org-id": "123456"},
            body={"user_id": "alice@example.com"},
        )
    )
    fake = _FakeHttpx(responses=responses)
    login_calls = _patch_login_env(
        monkeypatch, fake_httpx=fake, cached_tokens=["tok-cached", "tok-fresh"]
    )

    result = CliRunner().invoke(cli_group, ["login", f"{_WORKSPACE_API_URL}?o=123"])

    assert result.exit_code != 0, result.output
    assert "Requested workspace 123," in result.output
    assert "reports workspace 123456." in result.output
    assert "truncated" in result.output
    assert "Saved Omnigent login details were not changed" in result.output
    assert "omnigent stop" not in result.output
    assert fake.requests[-1]["params"] == {"o": "123"}
    assert auth_file.read_bytes() == original_auth
    assert config_file.read_bytes() == original_config
    assert len(login_calls) == (1 if auth_path == "refreshed" else 0)


@pytest.mark.parametrize("reported_org_id", ["123", None])
@pytest.mark.parametrize("auth_path", ["cached", "header"])
def test_login_saves_selector_only_after_successful_verification(
    monkeypatch: pytest.MonkeyPatch,
    token_dir: Path,
    reported_org_id: str | None,
    auth_path: str,
) -> None:
    """An accepted selector can switch workspaces, including on older servers."""
    from omnigent.cli_auth import store_databricks_auth

    store_databricks_auth(
        _WORKSPACE_API_URL, _WORKSPACE, user_id="previous@example.com", org_id="123456"
    )
    responses = (
        [_response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'})]
        if auth_path == "cached"
        else []
    )
    responses.append(
        _response(
            200,
            headers={"x-databricks-org-id": reported_org_id} if reported_org_id else {},
            body={"user_id": "alice@example.com"},
        )
    )
    fake = _FakeHttpx(responses=responses)
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", f"{_WORKSPACE_API_URL}?o=123"])

    assert result.exit_code == 0, result.output
    saved = json.loads((token_dir / "auth_tokens.json").read_text())[_WORKSPACE_API_URL]
    assert saved["org_id"] == "123"
    assert saved["user_id"] == (
        "alice@example.com" if auth_path == "cached" else "previous@example.com"
    )
    assert fake.requests[-1]["params"] == {"o": "123"}


@pytest.mark.parametrize("entry_point", ["login", "preflight"])
def test_verified_selector_write_failure_is_actionable(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, entry_point: str
) -> None:
    """A failed post-verification write reports how to fix it and preserves the login."""
    from omnigent.cli_auth import store_databricks_auth
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    store_databricks_auth(_WORKSPACE_API_URL, _WORKSPACE, org_id="123456")
    auth_file = token_dir / "auth_tokens.json"
    original_auth = auth_file.read_bytes()
    fake = _FakeHttpx(responses=[_response(200, headers={"x-databricks-org-id": "123"})])
    _patch_login_env(monkeypatch, fake_httpx=fake)
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **kwargs: {})

    def fail_to_write(*args: object) -> None:
        raise PermissionError("read-only data directory")

    monkeypatch.setattr("omnigent.cli_auth._write_tokens_file", fail_to_write)
    if entry_point == "login":
        result = CliRunner().invoke(cli_group, ["login", f"{_WORKSPACE_API_URL}?o=123"])
        assert result.exit_code != 0
        assert "omnigent stop" not in result.output
        error_message = result.output
    else:
        resolved = cli_mod._resolve_server_url(f"{_WORKSPACE_API_URL}?o=123")
        with pytest.raises(click.ClickException) as caught:
            cli_mod._ensure_databricks_server_auth(resolved.api_base, non_interactive=True)
        assert getattr(caught.value, SUPPRESS_RECOVERY_HINT_ATTR, False)
        error_message = str(caught.value)

    assert "Could not persist the workspace routing selector" in error_message
    assert "data directory is writable" in error_message
    assert not fake.responses
    assert auth_file.read_bytes() == original_auth


def test_rejected_login_preserves_saved_workspace(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A failed token verification cannot save the URL's proposed selector."""
    from omnigent.cli_auth import store_databricks_auth

    store_databricks_auth(_WORKSPACE_API_URL, _WORKSPACE, org_id="123456")
    auth_file = token_dir / "auth_tokens.json"
    original_auth = auth_file.read_bytes()
    fake = _FakeHttpx(
        responses=[
            _response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}),
            _response(403),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake, cached_tokens=[None, "tok-fresh"])

    result = CliRunner().invoke(cli_group, ["login", f"{_WORKSPACE_API_URL}?o=123"])

    assert result.exit_code != 0
    assert "rejected the token" in result.output
    assert auth_file.read_bytes() == original_auth


def test_login_apps_fails_loud_without_databricks_extra(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Without databricks-sdk installed, login names the extra to install.

    The Databricks branch is gated on the ``databricks`` extra; a silent
    fallback to the OIDC flow would produce a baffling ticket-endpoint
    error instead.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(responses=[_response(302, headers={"location": _APPS_REDIRECT})])
    _patch_login_env(monkeypatch, fake_httpx=fake, sdk_installed=False)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code != 0
    # The error must carry the canonical install hint, not a generic failure.
    assert "omnigent[databricks]" in result.output
    assert load_databricks_workspace_host(_APPS_URL) is None


def test_login_apps_fails_loud_without_databricks_cli(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Python extra alone cannot complete a fresh workspace browser login."""
    from omnigent.cli_auth import load_databricks_workspace_host
    from omnigent.cli_diagnostics import suppresses_recovery_hint

    fake = _FakeHttpx(responses=[_response(302, headers={"location": _APPS_REDIRECT})])
    login_calls = _patch_login_env(monkeypatch, fake_httpx=fake, cached_tokens=[None])
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: None)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL], standalone_mode=False)

    assert result.exit_code != 0
    assert isinstance(result.exception, click.ClickException), result.output
    assert suppresses_recovery_hint(result.exception)
    result.exception.show()
    error_output = capsys.readouterr().err
    assert "Databricks CLI not found on PATH" in error_output
    assert "Install it, then retry this command." in error_output
    assert "https://docs.databricks.com/dev-tools/cli/install.html" in error_output
    error_lines = error_output.splitlines()
    assert len(error_lines) == 2
    assert all(len(line) <= 80 for line in error_lines)
    assert login_calls == []
    assert load_databricks_workspace_host(_APPS_URL) is None


def test_login_runs_databricks_auth_login_when_no_cached_grant(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """No cached host-keyed grant → ``databricks auth login --host <ws>`` runs.

    The login pins ``--profile`` to the workspace's first DNS label so a
    second workspace doesn't clobber the shared ``DEFAULT`` profile;
    resolution stays host-matched (name-agnostic), so the profile name
    isn't consulted anywhere. After login the token resolves and the
    record is stored.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    login_calls = _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        # First lookup misses (no grant), second (post-login) resolves.
        cached_tokens=[None, "tok-fresh"],
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    # Exactly one browser login, pinned to the per-workspace profile so
    # ``DEFAULT`` is left alone; ``?o=`` stays only on ``--host``.
    assert login_calls == [f"auth login --host {_WORKSPACE} --profile {_PROFILE}"]
    assert load_databricks_workspace_host(_APPS_URL) == _WORKSPACE
    # A login that completes promptly gets no callback coaching.
    assert "localhost:8020" not in result.output


def test_login_fails_loud_when_app_rejects_workspace_token(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Workspace login OK but the app 403s → no record, actionable error.

    A user without CAN_USE on the app authenticates at the workspace yet
    can't reach the app; storing the record anyway would make every later
    command fail with the same opaque 403.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(403),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code != 0
    assert "403" in result.output
    assert load_databricks_workspace_host(_APPS_URL) is None


def test_login_accounts_mode_not_hijacked_by_databricks_detection(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A plain accounts-mode 401 (login_url=/login) still routes to accounts.

    The Databricks 401 branch keys on the DatabricksRealm challenge; an
    omnigent accounts server has no such header and must keep its
    username/password flow.
    """

    fake = _FakeHttpx(responses=[_response(401, body={"login_url": "/login"})])
    _patch_login_env(monkeypatch, fake_httpx=fake)
    accounts_calls: list[str] = []
    monkeypatch.setattr(cli_mod, "_accounts_login", accounts_calls.append)

    result = CliRunner().invoke(cli_group, ["login", "http://localhost:8000"])

    assert result.exit_code == 0, result.output
    # Routed to the accounts flow, exactly once, for the probed server.
    assert accounts_calls == ["http://localhost:8000"]


def test_login_stale_cached_grant_triggers_fresh_login_and_retry(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A cached grant the server rejects forces ONE browser login + re-verify.

    The Databricks CLI token cache is host-keyed but not issuer-validated:
    a stale entry can mint a token for a different workspace, which the
    server 302s/403s. Failing outright would strand the user; the fresh
    login replaces the bad cache entry and the retry succeeds.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            # First verify: stale cached token bounced by the edge.
            _response(302, headers={"location": _APPS_REDIRECT}),
            # Second verify, after the forced fresh login: accepted.
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    login_calls = _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        # Cached grant resolves both times (stale first, fresh second).
        cached_tokens=["tok-stale", "tok-fresh"],
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    # Exactly one forced re-login — a second rejection must fail loud,
    # not loop the browser flow.
    assert login_calls == [f"auth login --host {_WORKSPACE} --profile {_PROFILE}"]
    # The retry verify presented the freshly minted token, not the stale one.
    assert fake.requests[-1]["authorization"] == "Bearer tok-fresh"
    assert load_databricks_workspace_host(_APPS_URL) == _WORKSPACE


# ── browser callback that never reaches this machine ────────────────────


def _apps_login_responses() -> _FakeHttpx:
    """Probe hits the Apps edge; the post-login verify is accepted."""
    return _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )


def test_login_explains_callback_when_browser_login_stalls(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A login still running after the hint delay gets the callback explained and continues."""
    process = _FakeLoginProcess(stalls=1)
    login_calls = _patch_login_env(
        monkeypatch,
        fake_httpx=_apps_login_responses(),
        cached_tokens=[None, "tok-fresh"],
        login_process=process,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    assert login_calls == [f"auth login --host {_WORKSPACE} --profile {_PROFILE}"]
    assert process.wait_timeouts[0] == cli_mod._BROWSER_LOGIN_HINT_DELAY_S
    assert "Still waiting for the browser login" in result.output
    assert "http://localhost:8020 on this machine" in result.output
    assert "ssh -L 8020:localhost:8020 -N <this-host>" in result.output
    assert "use it in both places instead of 8020" in result.output
    assert not process.terminated and not process.killed
    assert "Logged in as alice@example.com" in result.output


@pytest.mark.parametrize("callback_forwarded", [False, True])
def test_login_gives_up_when_browser_callback_never_arrives(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, callback_forwarded: bool
) -> None:
    """Past the overall budget the CLI is stopped and the error names the callback, without
    forwarding advice when the bootstrap forwards it."""
    from omnigent.cli_auth import load_databricks_workspace_host

    process = _FakeLoginProcess(stalls=2)
    _patch_login_env(
        monkeypatch,
        fake_httpx=_FakeHttpx(responses=[_response(302, headers={"location": _APPS_REDIRECT})]),
        cached_tokens=[None],
        login_process=process,
        callback_forwarded=callback_forwarded,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code != 0
    assert process.events == ["wait", "wait", "terminate", "wait"]
    # The hint delay and the remaining wait add up to the overall budget.
    assert sum(process.wait_timeouts[:2]) == cli_mod._BROWSER_LOGIN_TIMEOUT_S
    assert "Timed out after 10 minutes waiting for the browser" in result.output
    assert ("ssh -L 8020:localhost:8020 -N <this-host>" in result.output) is not callback_forwarded
    assert load_databricks_workspace_host(_APPS_URL) is None


@pytest.mark.parametrize(
    ("after_terminate", "stop_events", "stop_timeouts"),
    [
        ("exit", ["terminate", "wait"], [cli_mod._BROWSER_LOGIN_STOP_GRACE_S]),
        (
            "ignore",
            ["terminate", "wait", "kill", "wait"],
            [cli_mod._BROWSER_LOGIN_STOP_GRACE_S, None],
        ),
        (
            "interrupt",
            ["terminate", "wait", "kill", "wait"],
            [cli_mod._BROWSER_LOGIN_STOP_GRACE_S, None],
        ),
    ],
    ids=["exits", "ignores_sigterm", "second_interrupt"],
)
def test_stop_browser_login_terminates_then_kills_a_lingering_cli(
    after_terminate: Literal["exit", "ignore", "interrupt"],
    stop_events: list[str],
    stop_timeouts: list[float | None],
) -> None:
    """SIGTERM first; a CLI that outlives the grace wait, or a second Ctrl+C during it, is
    killed and reaped."""
    process = _FakeLoginProcess(after_terminate=after_terminate)

    if after_terminate == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            cli_mod._stop_browser_login(process)  # type: ignore[arg-type]
    else:
        cli_mod._stop_browser_login(process)  # type: ignore[arg-type]

    assert process.events == stop_events
    assert process.wait_timeouts == stop_timeouts


def test_login_explains_callback_upfront_in_ssh_session(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Inside SSH the browser is rarely local: explain before the wait, and only once."""
    process = _FakeLoginProcess(stalls=1)
    _patch_login_env(
        monkeypatch,
        fake_httpx=_apps_login_responses(),
        cached_tokens=[None, "tok-fresh"],
        login_process=process,
        ssh_session=True,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    opening = next(i for i, line in enumerate(lines) if line.startswith("Opening browser"))
    assert lines[opening + 1].startswith("This terminal is an SSH session.")
    assert "Still waiting for the browser login" in result.output
    assert result.output.count("ssh -L 8020:localhost:8020") == 1


def test_login_omits_forwarding_advice_when_bootstrap_forwards_the_callback(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A bootstrap-driven in-sandbox login keeps the notice but not the forwarding advice."""
    process = _FakeLoginProcess(stalls=1)
    _patch_login_env(
        monkeypatch,
        fake_httpx=_apps_login_responses(),
        cached_tokens=[None, "tok-fresh"],
        login_process=process,
        ssh_session=True,
        callback_forwarded=True,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    assert "Still waiting for the browser login" in result.output
    assert "SSH session" not in result.output
    assert "ssh -L" not in result.output


def test_login_keeps_forwarding_advice_when_forwarded_flag_is_false(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A falsy forwarded flag such as ``0`` does not suppress the SSH forwarding advice."""
    _patch_login_env(
        monkeypatch,
        fake_httpx=_apps_login_responses(),
        cached_tokens=[None, "tok-fresh"],
        ssh_session=True,
    )
    monkeypatch.setenv(cli_mod._BROWSER_LOGIN_CALLBACK_FORWARDED_ENV, "0")

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    assert "This terminal is an SSH session." in result.output
    assert "ssh -L 8020:localhost:8020" in result.output


def test_login_reports_databricks_cli_failure(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A CLI that exits non-zero still fails with the exit-code message, untouched."""
    process = _FakeLoginProcess(returncode=7)
    _patch_login_env(
        monkeypatch,
        fake_httpx=_FakeHttpx(responses=[_response(302, headers={"location": _APPS_REDIRECT})]),
        cached_tokens=[None],
        login_process=process,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code != 0
    assert "failed (exit 7)" in result.output
    assert "VPN / IP access lists" in result.output
    assert not process.terminated and not process.killed


def test_login_stops_databricks_cli_on_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Ctrl+C aborts the login and stops the CLI."""
    process = _FakeLoginProcess(raise_on_wait=KeyboardInterrupt)
    _patch_login_env(
        monkeypatch,
        fake_httpx=_FakeHttpx(responses=[_response(302, headers={"location": _APPS_REDIRECT})]),
        cached_tokens=[None],
        login_process=process,
    )

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 1
    assert "Aborted!" in result.output
    assert process.events == ["wait", "terminate", "wait"]


def test_foreign_subprocess_calls_stay_out_of_the_login_recorder(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """Only the databricks CLI reaches ``login_calls``; the rest pass through.

    ``_patch_login_env`` swaps ``Popen`` on the ``subprocess`` module itself,
    so every thread in the process sees the stub. A background caller
    landing mid-test would otherwise append its argv to the recorder and
    break the login assertions.
    """
    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    login_calls = _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        # No cached grant, so the flow shells out to `databricks auth login`.
        cached_tokens=[None, "tok-fresh"],
    )

    # Stands in for a background thread shelling out mid-login.
    probe = cli_mod.subprocess.run(["git", "--version"], capture_output=True)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    assert login_calls == [f"auth login --host {_WORKSPACE} --profile {_PROFILE}"]
    # Delegated to the real runner rather than stubbed out from under it.
    assert probe.returncode == 0
    assert b"git version" in probe.stdout


# ── ?o= workspace selector ──────────────────────────────────────────

_ORG_ID = "2850744067564480"
# A login URL where the bare host is the account and ``?o=`` picks the workspace.
_SELECTOR_URL = f"{_WORKSPACE}/?o={_ORG_ID}"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (_SELECTOR_URL, _ORG_ID),
        (f"{_WORKSPACE_API_URL}?o={_ORG_ID}", _ORG_ID),
        # Selector among other params is still found.
        (f"{_WORKSPACE}/?foo=bar&o={_ORG_ID}", _ORG_ID),
        # No selector → None (the single-workspace / Apps case).
        (_WORKSPACE, None),
        (_APPS_URL, None),
        (f"{_WORKSPACE}/?o=", None),
    ],
)
def test_org_id_from_url(url: str, expected: str | None) -> None:
    """``?o=<workspace-id>`` is extracted from a login URL, else ``None``.

    The selector is the only signal that names the workspace when the bare
    host is the account; an absent or empty ``o`` must read as ``None`` so
    single-workspace and Apps URLs keep their current behavior.
    """
    assert cli_mod._org_id_from_url(url) == expected


@pytest.mark.parametrize(
    ("workspace_host", "org_id", "expected"),
    [
        (_WORKSPACE, "2850744067564480", f"{_WORKSPACE}/?o=2850744067564480"),
        # No org id → host returned untouched (single-workspace / Apps).
        (_WORKSPACE, None, _WORKSPACE),
        # A selector carrying & / = is encoded, not interpolated, so it can't
        # inject extra query params onto the `databricks auth login --host` URL.
        (_WORKSPACE, "123&foo=bar", f"{_WORKSPACE}/?o=123%26foo%3Dbar"),
    ],
)
def test_host_with_org_encodes_selector(
    workspace_host: str, org_id: str | None, expected: str
) -> None:
    """``_host_with_org`` appends an URL-encoded ?o= selector (no injection).

    The value is passed straight to ``databricks auth login --host``; encoding
    it (vs string interpolation) keeps a value with ``&``/``=`` from expanding
    into extra query params on that URL.
    """
    assert cli_mod._host_with_org(workspace_host, org_id) == expected


def test_login_threads_org_id_through_workspace_login_and_verify(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """A ``?o=`` login binds the grant to the workspace and routes the verify.

    When the bare host is the account, the browser login must carry ``?o=``
    so the CLI records ``workspace_id`` (else the grant is account-scoped →
    HTTP 403), and the verify request must carry ``?o=`` so it routes to the
    workspace (else it defaults to the account → HTTP 503). The selector is
    also persisted so later commands replay it.
    """
    from omnigent.cli_auth import load_databricks_org_id, load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    auth_info_org_ids: list[str | None] = []
    login_calls = _patch_login_env(
        monkeypatch,
        fake_httpx=fake,
        # Force the browser login so the --host argv is observable.
        cached_tokens=[None, "tok-fresh"],
        auth_info_org_ids=auth_info_org_ids,
    )

    result = CliRunner().invoke(cli_group, ["login", _SELECTOR_URL])

    assert result.exit_code == 0, result.output
    # The browser login carries the selector on --host so the grant is
    # workspace-scoped; the profile name stays the bare first DNS label.
    assert login_calls == [f"auth login --host {_WORKSPACE}/?o={_ORG_ID} --profile {_PROFILE}"]
    # The verify request routes to the workspace via ?o= (and used the token).
    assert fake.requests[-1]["params"] == {"o": _ORG_ID}
    assert fake.requests[-1]["authorization"] == "Bearer tok-fresh"
    # Both token lookups ask for the selected workspace, so a profile pinned
    # to it wins over others on the same host.
    assert auth_info_org_ids == [_ORG_ID, _ORG_ID]
    # Persisted after verification, keyed by the query-free canonical base.
    assert load_databricks_org_id(_WORKSPACE) == _ORG_ID
    assert load_databricks_workspace_host(_WORKSPACE) == _WORKSPACE


# ── login sets the default server ───────────────────────────────────


def test_login_sets_default_server(monkeypatch: pytest.MonkeyPatch, token_dir: Path) -> None:
    """
    A successful login records the server as the user-level default.

    Without this, a freshly-logged-in user who runs a bare ``omnigent`` is
    still routed at whatever default ``setup`` baked in — the "logged in,
    yet asked to log in again to a different server" CUJ. The
    just-logged-in server must become the configured default so the next
    bare run targets it.
    """
    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code == 0, result.output
    assert cli_mod._load_global_config().get("server") == _APPS_URL


def test_login_header_mode_sets_default_server(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """
    Header-auth mode logs in nothing but still records the default.

    ``omnigent login <url>`` against a header-mode server needs no
    credentials (a proxy injects identity), but the user's intent — "make
    this my server" — is the same, so a bare ``omnigent`` afterwards
    targets it. This also proves the default is set for a non-Databricks
    posture, not just the Apps branch.
    """
    fake = _FakeHttpx(responses=[_response(200, body={"user_id": "proxied"})])
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", "http://proxy.internal:6767"])

    assert result.exit_code == 0, result.output
    assert "header-auth mode" in result.output
    assert cli_mod._load_global_config().get("server") == "http://proxy.internal:6767"


def test_login_accounts_mode_sets_default_server(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """
    A successful accounts-mode (username/password) login records the default.

    Accounts mode is the common self-hosted, non-Databricks posture. The
    default-setting lives in the login command *after* ``_accounts_login``
    returns, so a successful sign-in repoints the default just like the
    Databricks path. ``_accounts_login`` is stubbed to a clean return
    (success) to isolate that wiring — its own HTTP flow is a separate
    concern.
    """
    fake = _FakeHttpx(responses=[_response(401, body={"login_url": "/login"})])
    _patch_login_env(monkeypatch, fake_httpx=fake)
    monkeypatch.setattr("omnigent.cli._accounts_login", lambda server: None)

    result = CliRunner().invoke(cli_group, ["login", "http://omni.internal:6767"])

    assert result.exit_code == 0, result.output
    assert cli_mod._load_global_config().get("server") == "http://omni.internal:6767"


def test_login_oidc_mode_sets_default_server(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """
    A successful OIDC (browser-ticket) login records the default.

    OIDC is the other non-Databricks posture, and its success path is
    inline in the login command (no helper to stub), so this drives the
    full ticket → poll flow to prove the default is repointed there too.
    """
    import time
    import webbrowser

    server = "http://omni-oidc.internal:6767"
    fake = _FakeHttpx(
        responses=[
            # Probe: OIDC 401 (login_url present but not "/login").
            _response(401, body={"login_url": "/auth/login"}),
            # Poll: the browser flow completed and the ticket is fulfilled.
            _response(200, body={"token": "jwt", "user_id": "alice", "expires_in": 3600}),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)
    post_calls: list[dict[str, object]] = []

    def _post(url: str, **kwargs: object) -> httpx.Response:
        post_calls.append(kwargs)
        return _response(
            200,
            body={"ticket": "t", "login_url": "/auth/go", "user_code": "ABCD-2345"},
        )

    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.setattr(webbrowser, "open", lambda url: True)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    result = CliRunner().invoke(cli_group, ["login", server])

    assert result.exit_code == 0, result.output
    assert cli_mod._load_global_config().get("server") == server
    body = post_calls[0]["json"]
    assert isinstance(body, dict)
    challenge = body["code_challenge"]
    assert body["code_challenge_method"] == "S256"
    params = fake.requests[-1]["params"]
    assert params == {"ticket": "t"}
    verifier = fake.requests[-1]["verifier"]
    assert isinstance(verifier, str)
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert challenge == expected


@pytest.mark.parametrize("stage,status", [("create", 400), ("poll", 403), ("poll", 410)])
def test_login_oidc_failure_leaves_default_server_unchanged(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, stage: str, status: int
) -> None:
    import time
    import webbrowser

    server = "http://omni-oidc.internal:6767"
    cli_mod._save_global_config({"server": "https://existing.example.com"})
    error = "Login request rejected"
    responses = [_response(401, body={"login_url": "/auth/login"})]
    if stage == "poll":
        responses.append(_response(status, body={"error": error}))
    fake = _FakeHttpx(responses=responses)
    _patch_login_env(monkeypatch, fake_httpx=fake)
    creation = (
        _response(status, body={"error": error})
        if stage == "create"
        else _response(200, body={"ticket": "t", "login_url": "/auth/go"})
    )
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: creation)
    monkeypatch.setattr(webbrowser, "open", lambda url: True)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    result = CliRunner().invoke(cli_group, ["login", server])

    assert result.exit_code != 0
    assert error in result.output
    assert cli_mod._load_global_config().get("server") == "https://existing.example.com"
    assert len(fake.requests) == (1 if stage == "create" else 2)


def test_login_failure_leaves_default_server_unchanged(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path
) -> None:
    """
    A login the server rejects must NOT repoint the default.

    The default is persisted only after the server accepts the token —
    otherwise a failed login against a server the user can't actually
    reach would strand every later bare ``omnigent`` on that dead URL.
    """
    # Seed an existing default so we can prove it survives a failed login.
    cli_mod._save_global_config({"server": "https://existing.example.com"})
    fake = _FakeHttpx(
        responses=[
            _response(302, headers={"location": _APPS_REDIRECT}),
            _response(403),  # the app rejects the workspace token
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    result = CliRunner().invoke(cli_group, ["login", _APPS_URL])

    assert result.exit_code != 0
    assert cli_mod._load_global_config().get("server") == "https://existing.example.com"


# ── bare-workspace URL expansion ────────────────────────────────────


def _scripted_normalizer_httpx(
    monkeypatch: pytest.MonkeyPatch,
    responses_by_url: dict[str, httpx.Response | Exception],
) -> list[str]:
    """Route ``httpx.get`` by exact URL for normalizer tests.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param responses_by_url: Exact-URL → response map; a mapped exception is
        raised instead (for a host that does not resolve), and an unmapped URL
        fails the test loudly (it means an unexpected probe ran).
    :returns: The list of URLs probed, in order.
    """
    probed: list[str] = []

    def _get(url: str, **kwargs: object) -> httpx.Response:
        probed.append(url)
        assert url in responses_by_url, f"unexpected probe: {url}"
        mapped = responses_by_url[url]
        if isinstance(mapped, Exception):
            raise mapped
        return mapped

    monkeypatch.setattr(httpx, "get", _get)
    return probed


def test_azure_vanity_url_falls_back_to_probed_canonical_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Azure vanity URL that 303s to /login resolves via the canonical host.

    Drives the real ``_workspace_api_server_url`` with only httpx scripted, so it
    catches what a stubbed expander cannot: that function drops the ``?o=``
    selector before probing, so the fallback has to compare against the root it
    actually probed rather than the URL it was handed.
    """
    vanity_root = "https://mydomain.azuredatabricks.net"
    canonical_root = "https://adb-4173618801742158.18.azuredatabricks.net"
    probed = _scripted_normalizer_httpx(
        monkeypatch,
        {
            # The vanity edge redirects to a relative /login, which the
            # login-target detector does not recognize.
            f"{vanity_root}/v1/me": _response(303, headers={"location": "/login"}),
            f"{canonical_root}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{canonical_root}/api/2.0/omnigent/v1/me": _response(
                401, headers={"www-authenticate": 'DatabricksRealm realm="omnigent"'}
            ),
        },
    )

    result = cli_mod._resolve_server_url(f"{vanity_root}/?o=4173618801742158")

    assert result.api_base == f"{canonical_root}/api/2.0/omnigent"
    # The ?o= selector rides on the resolved value even though the probes strip it.
    assert result.org_id == "4173618801742158"
    # The vanity root is probed first and the canonical host only after it fails.
    assert probed[0] == f"{vanity_root}/v1/me"
    assert f"{canonical_root}/v1/me" in probed

    # Machine-readable output stays parseable: the fallback's notice goes to stderr.
    monkeypatch.setattr(
        cli_mod, "_load_effective_config", lambda: {"server": f"{vanity_root}/?o=4173618801742158"}
    )
    listed = CliRunner().invoke(cli_group, ["config", "server", "--json"])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.stdout) == {"api_base": result.api_base, "org_id": result.org_id}
    assert "did not answer as a workspace" in listed.stderr


def test_azure_vanity_url_that_answers_is_never_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vanity URL that resolves on its own keeps the host the user typed."""
    vanity_root = "https://mydomain.azuredatabricks.net"
    probed = _scripted_normalizer_httpx(
        monkeypatch,
        {f"{vanity_root}/v1/me": _response(200)},
    )

    result = cli_mod._resolve_server_url(f"{vanity_root}/?o=4173618801742158")

    assert result.api_base == vanity_root
    # No canonical host was ever synthesized or probed. The vanity root is asked
    # twice: once by the expansion, once by the usable check, which is the cost of
    # the expansion not reporting whether the URL it returned actually answered.
    assert probed == [f"{vanity_root}/v1/me"] * 2


def test_azure_vanity_url_kept_when_canonical_host_is_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wrong synthesis must not strand the user on a host they never typed."""
    vanity_root = "https://mydomain.azuredatabricks.net"
    canonical_root = "https://adb-4173618801742158.18.azuredatabricks.net"
    probed = _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{vanity_root}/v1/me": _response(303, headers={"location": "/login"}),
            # The synthesized host does not resolve at all.
            f"{canonical_root}/v1/me": httpx.ConnectError("dns failure"),
        },
    )

    result = cli_mod._resolve_server_url(f"{vanity_root}/?o=4173618801742158")

    assert result.api_base == vanity_root
    assert f"{canonical_root}/v1/me" in probed


def test_workspace_url_expands_bare_workspace_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare workspace URL expands to its /api/2.0/omnigent mount.

    The bare host serves the workspace web app (404 + ``server:
    databricks`` for /v1/me); the API mount answers with the
    DatabricksRealm challenge. Users paste the bare host, so this is
    the difference between "just works" and a confusing 404.
    """

    _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_WORKSPACE}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{_WORKSPACE_API_URL}/v1/me": _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
            ),
        },
    )

    assert cli_mod._workspace_api_server_url(_WORKSPACE) == _WORKSPACE_API_URL


@pytest.mark.parametrize("path", ["/", "/omnigent"])
def test_workspace_url_names_the_requested_workspace_not_the_stored_one(
    path: str,
    monkeypatch: pytest.MonkeyPatch,
    token_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The expansion notice shows the caller's ``?o=``, not the last login's.

    One host fronts several workspaces; the stored record holds whichever was
    logged into last, so falling back to it named the wrong workspace.
    """
    from omnigent.cli_auth import store_databricks_auth

    store_databricks_auth(_WORKSPACE_API_URL, _WORKSPACE, org_id="111")
    _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_WORKSPACE}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{_WORKSPACE_API_URL}/v1/me": _response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
            ),
        },
    )

    assert cli_mod._workspace_api_server_url(f"{_WORKSPACE}{path}?o=222") == _WORKSPACE_API_URL
    assert f"Using {_WORKSPACE}/omnigent?o=222 " in capsys.readouterr().err


def test_workspace_auth_info_asks_the_resolver_for_the_requested_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI helper forwards the ``?o=`` workspace to the profile walk."""
    from omnigent.inner import databricks_executor

    calls: list[dict[str, object]] = []

    class _Auth:
        profile_name = "target"

        def current_token(self) -> str:
            return "tok"

    def _resolve(**kwargs: object) -> tuple[_Auth, str]:
        calls.append(kwargs)
        return _Auth(), _WORKSPACE

    monkeypatch.setattr(databricks_executor, "_resolve_databricks_auth", _resolve)

    info = cli_mod._databricks_workspace_auth_info(_WORKSPACE, "222")

    assert info is not None and info.token == "tok" and info.profile_name == "target"
    assert calls == [{"host": _WORKSPACE, "workspace_id": "222"}]


def test_workspace_url_leaves_oss_server_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path-less OSS server (no databricks header) is never rewritten.

    Rewriting here would break every self-hosted deployment whose
    server happens to 401 the unauthenticated probe.
    """

    _scripted_normalizer_httpx(
        monkeypatch,
        {
            "https://omni.example.com/v1/me": _response(401, body={"login_url": "/login"}),
        },
    )

    assert (
        cli_mod._workspace_api_server_url("https://omni.example.com") == "https://omni.example.com"
    )


@pytest.mark.parametrize("suffix", ["", "/omnigent"])
@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("connection refused"), httpx.InvalidURL("invalid proxy")],
    ids=["connection-error", "invalid-proxy"],
)
def test_workspace_url_keeps_input_when_probe_cannot_connect(
    suffix: str,
    failure: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An optional workspace probe leaves connection errors to the requesting command."""
    server = f"https://omni.example.com{suffix}"
    probed = _scripted_normalizer_httpx(monkeypatch, {"https://omni.example.com/v1/me": failure})

    assert cli_mod._workspace_api_server_url(server) == server
    assert probed == ["https://omni.example.com/v1/me"]


def test_workspace_url_leaves_apps_edge_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Databricks Apps URL (302 to OIDC) is already a server base.

    Apps hosts are path-less AND answer with ``server: databricks`` —
    only the login-target detection distinguishes them from a bare
    workspace, so a regression here would bolt /api/2.0/omnigent onto
    every app URL.
    """

    _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_APPS_URL}/v1/me": _response(
                302, headers={"location": _APPS_REDIRECT, "server": "databricks"}
            ),
        },
    )

    assert cli_mod._workspace_api_server_url(_APPS_URL) == _APPS_URL


def test_workspace_url_with_path_probes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """URLs that already carry a path return untouched with zero probes.

    The expansion is a convenience for pasted bare hosts only — an
    explicit path is the user's choice, and probing on every command
    would tax all remote invocations.
    """

    probed = _scripted_normalizer_httpx(monkeypatch, {})

    result = cli_mod._workspace_api_server_url(f"{_WORKSPACE_API_URL}/")

    assert result == _WORKSPACE_API_URL
    assert probed == []


def test_workspace_url_expands_when_mount_hidden_from_anonymous_probe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mount invisible to anonymous probes expands via a cached bearer.

    Azure workspace edges answer the anonymous /api/2.0/omnigent probe
    with a plain 404 — not the AWS proxy's 401-with-DatabricksRealm
    challenge — so a mount that works for authenticated callers looks
    absent and the user gets stranded on the bare workspace URL. With
    a cached ``databricks auth login`` grant, the probe is retried
    authenticated and the mount is adopted.
    """

    fake = _FakeHttpx(
        responses=[
            # Root: the workspace web app shape that triggers expansion.
            _response(404, headers={"server": "databricks"}),
            # Mount, anonymous: hidden — plain 404, no realm challenge.
            _response(404, headers={"server": "databricks"}),
            # Mount, authenticated: omnigent answers.
            _response(200, body={"user_id": "alice"}),
        ]
    )
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.databricks_sdk_installed",
        lambda: True,
    )
    minted_for: list[str] = []

    def _token(workspace_host: str) -> str:
        minted_for.append(workspace_host)
        return "tok-ws"

    monkeypatch.setattr(cli_mod, "_databricks_workspace_token", _token)

    result = cli_mod._workspace_api_server_url(_WORKSPACE)

    assert result == _WORKSPACE_API_URL
    # The bearer is minted for the workspace host (the bare URL) — that
    # is what the Databricks OAuth token cache is keyed on, not the
    # /api/2.0/omnigent candidate.
    assert minted_for == [_WORKSPACE]
    # Probe order: anonymous root, anonymous mount, authenticated mount.
    # A missing third request means the authed retry never ran; a
    # Bearer on either anonymous probe would present credentials to an
    # endpoint not yet known to be Databricks-fronted.
    assert [r["url"] for r in fake.requests] == [
        f"{_WORKSPACE}/v1/me",
        f"{_WORKSPACE_API_URL}/v1/me",
        f"{_WORKSPACE_API_URL}/v1/me",
    ]
    assert [r["authorization"] for r in fake.requests] == [None, None, "Bearer tok-ws"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "(Databricks workspace-hosted omnigent)." in captured.err


def test_workspace_url_hints_when_mount_dark_and_no_cached_grant(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Declining a workspace-shaped URL explains itself and the remedy.

    Without a cached grant there is nothing to retry with, so the URL
    is left as given — but a silent decline strands the user on a bare
    workspace URL whose host tunnel can only 404, so the decline must
    name the ``databricks auth login`` remedy.
    """

    fake = _FakeHttpx(
        responses=[
            _response(404, headers={"server": "databricks"}),
            _response(404, headers={"server": "databricks"}),
        ]
    )
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.databricks_sdk_installed",
        lambda: True,
    )
    monkeypatch.setattr(cli_mod, "_databricks_workspace_token", lambda workspace_host: None)

    result = cli_mod._workspace_api_server_url(_WORKSPACE)

    assert result == _WORKSPACE
    # No grant resolves → no authenticated retry: exactly the two
    # anonymous probes ran. A third request here would mean a Bearer
    # header was fabricated from nothing.
    assert [r["authorization"] for r in fake.requests] == [None, None]
    captured = capsys.readouterr()
    # Hints go to stderr so a command's JSON stdout stays parseable.
    assert captured.out == ""
    # The hint must name the remedy, otherwise the user is back to
    # debugging an opaque host-tunnel 404 on the bare workspace URL.
    assert f"databricks auth login --host {_WORKSPACE}" in captured.err


def test_workspace_url_hints_when_authed_probe_also_misses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mount dark even to authenticated probes declines with a hint.

    A 404 with valid credentials means omnigent is genuinely not
    served on this workspace (or the grant is stale) — the URL is left
    as given, and the message distinguishes this from the
    never-logged-in case so the user doesn't loop on `auth login`.
    """

    fake = _FakeHttpx(
        responses=[
            _response(404, headers={"server": "databricks"}),
            _response(404, headers={"server": "databricks"}),
            # Mount, authenticated: still 404 — not served here.
            _response(404, headers={"server": "databricks"}),
        ]
    )
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.databricks_sdk_installed",
        lambda: True,
    )
    monkeypatch.setattr(cli_mod, "_databricks_workspace_token", lambda workspace_host: "tok-ws")

    result = cli_mod._workspace_api_server_url(_WORKSPACE)

    assert result == _WORKSPACE
    # The authed retry ran and presented the cached bearer; without it
    # this test would be identical to the no-grant case.
    assert [r["authorization"] for r in fake.requests] == [None, None, "Bearer tok-ws"]
    captured = capsys.readouterr()
    assert captured.out == ""
    # The message must say credentials were already tried — pointing
    # the user at `auth login` alone would send them in a circle.
    assert "even with the cached workspace credentials" in captured.err


def test_workspace_url_skips_authed_probe_without_databricks_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``databricks`` extra → the token cache is never consulted.

    ``_databricks_workspace_token`` imports the databricks-sdk-backed
    auth resolver; calling it without the extra installed raises
    ModuleNotFoundError. The ``databricks_sdk_installed()`` gate must
    short-circuit first so plain OSS installs keep working.
    """

    fake = _FakeHttpx(
        responses=[
            _response(404, headers={"server": "databricks"}),
            _response(404, headers={"server": "databricks"}),
        ]
    )
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(
        "omnigent.onboarding.databricks_config.databricks_sdk_installed",
        lambda: False,
    )

    def _must_not_mint(workspace_host: str) -> str:
        raise AssertionError(
            "_databricks_workspace_token was called without the databricks "
            "extra installed — the databricks_sdk_installed() gate in "
            "_cached_workspace_bearer did not short-circuit."
        )

    monkeypatch.setattr(cli_mod, "_databricks_workspace_token", _must_not_mint)

    result = cli_mod._workspace_api_server_url(_WORKSPACE)

    assert result == _WORKSPACE
    # Only the two anonymous probes — no token, no authed retry.
    assert [r["authorization"] for r in fake.requests] == [None, None]


# ── schemeless input + web-UI URL acceptance (user guide) ──


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # The guide hands out the web URL without a scheme; default https.
        (
            "dbc-12345678-abcd.cloud.databricks.com/omnigent",
            "https://dbc-12345678-abcd.cloud.databricks.com/omnigent",
        ),
        ("example.cloud.databricks.com", "https://example.cloud.databricks.com"),
        # Loopback hosts stay http — local dev servers are plain http.
        ("localhost:6767", "http://localhost:6767"),
        ("127.0.0.1:6767", "http://127.0.0.1:6767"),
        ("[::1]:6767", "http://[::1]:6767"),
        # An explicit scheme is always preserved (even http to a remote host).
        ("http://localhost:6767", "http://localhost:6767"),
        ("https://example.cloud.databricks.com", "https://example.cloud.databricks.com"),
        ("http://example.databricks.com", "http://example.databricks.com"),
    ],
)
def test_with_default_scheme(raw: str, expected: str) -> None:
    """A schemeless server URL defaults to https (http for loopback).

    The user guide hands out the web URL without a scheme
    (``<ws>/omnigent``); defaulting to https lets it be pasted verbatim,
    while loopback hosts stay http so local dev still connects.
    """

    assert cli_mod._with_default_scheme(raw) == expected


def test_resolve_server_url_defaults_scheme_and_expands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared normalizer composes scheme-defaulting with expansion.

    ``_resolve_server_url`` is the single seam every ``--server`` entry
    point routes through; a schemeless bare host AND the guide's
    ``/omnigent`` web URL both reach the ``/api/2.0/omnigent`` mount over
    https.
    """

    _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_WORKSPACE}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{_WORKSPACE_API_URL}/v1/me": _response(
                401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}
            ),
        },
    )

    assert cli_mod._resolve_server_url("example.databricks.com").api_base == _WORKSPACE_API_URL
    assert (
        cli_mod._resolve_server_url("example.databricks.com/omnigent").api_base
        == _WORKSPACE_API_URL
    )


def test_resolve_server_url_strips_query_and_expands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare workspace URL carrying ``?o=`` still expands to the API mount.

    The ``?o=`` selector on the input must not corrupt the probe or defeat
    expansion — ``omnigent run --server https://<ws>/?o=<id>`` has to reach
    ``/api/2.0/omnigent`` (the selector rides via the login record /
    ``X-Databricks-Org-Id``, never the base URL). A regression sends every
    request to the workspace root, which bounces to ``/login``.
    """
    probed = _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_WORKSPACE}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{_WORKSPACE_API_URL}/v1/me": _response(
                401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}
            ),
        },
    )

    resolved = cli_mod._resolve_server_url(f"{_WORKSPACE}/?o=2850744067564480")
    assert resolved.api_base == _WORKSPACE_API_URL
    assert resolved.org_id == "2850744067564480"
    from omnigent.cli_auth import databricks_request_headers

    assert databricks_request_headers(resolved.api_base)["X-Databricks-Org-Id"] == (
        "2850744067564480"
    )
    # The probes hit the CLEAN root/mount — never a ?o=-corrupted URL (which
    # would push the path into the query string, e.g. ``…/?o=123/v1/me``).
    assert probed and all("o=" not in url and "%2F" not in url for url in probed)


def test_resolve_server_url_strips_query_on_full_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full ``/api/2.0/omnigent?o=`` URL returns the clean mount with no probe.

    When the user already passes the mount path, only the ``?o=`` needs
    stripping — the path-carrying URL is returned untouched (no network probe).
    """
    probed = _scripted_normalizer_httpx(monkeypatch, {})  # any probe fails the test

    resolved = cli_mod._resolve_server_url(f"{_WORKSPACE_API_URL}?o=2850744067564480")
    assert resolved.api_base == _WORKSPACE_API_URL
    assert resolved.org_id == "2850744067564480"
    from omnigent.cli_auth import databricks_request_headers

    assert databricks_request_headers(resolved.api_base)["X-Databricks-Org-Id"] == (
        "2850744067564480"
    )
    assert probed == []


def test_resolve_server_url_does_not_store_selector_off_managed_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An arbitrary server query must not create managed routing state."""
    stored: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "omnigent.cli_auth.store_databricks_org_id",
        lambda server, org_id: stored.append((server, org_id)),
    )

    resolved = cli_mod._resolve_server_url("https://example.com/service?o=123")

    assert resolved.api_base == "https://example.com/service"
    assert resolved.org_id == "123"
    assert stored == []


@pytest.mark.parametrize("saved_login", [False, True])
def test_resolve_server_url_keeps_selector_process_local(
    monkeypatch: pytest.MonkeyPatch, token_dir: Path, saved_login: bool
) -> None:
    """Parsing routes the command without creating or replacing a saved login."""
    from omnigent.cli_auth import databricks_request_headers, store_databricks_auth

    if saved_login:
        store_databricks_auth(_WORKSPACE_API_URL, _WORKSPACE, org_id="123456")
    auth_file = token_dir / "auth_tokens.json"
    original_auth = auth_file.read_bytes() if saved_login else None

    resolved = cli_mod._resolve_server_url(f"{_WORKSPACE_API_URL}?o=123")

    assert resolved.org_id == "123"
    assert databricks_request_headers(resolved.api_base)["X-Databricks-Org-Id"] == "123"
    assert (auth_file.read_bytes() if auth_file.exists() else None) == original_auth


def test_resolve_server_url_works_without_writable_auth_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """URL parsing needs no disk write even when the command has a selector."""
    monkeypatch.setattr(
        "omnigent.cli_auth.store_databricks_org_id",
        lambda *_args: pytest.fail("URL parsing must not save an unverified selector"),
    )
    assert cli_mod._resolve_server_url(f"{_WORKSPACE_API_URL}?o=123").org_id == "123"


def test_workspace_url_expands_web_ui_path_to_api_mount(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The guide's web-UI URL (``<ws>/omnigent``) expands to the API mount.

    The user guide hands out ``<ws>/omnigent`` for the browser;
    a user who pastes it into ``omnigent login`` must reach the API mount
    (``/api/2.0/omnigent``), not 404 the UI path's own /v1/me probe. The
    desktop passes this URL to ``host status --json`` and parses its
    stdout, so the expansion notice must stay on stderr.
    """

    probed = _scripted_normalizer_httpx(
        monkeypatch,
        {
            f"{_WORKSPACE}/v1/me": _response(404, headers={"server": "databricks"}),
            f"{_WORKSPACE_API_URL}/v1/me": _response(
                401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}
            ),
        },
    )

    assert cli_mod._workspace_api_server_url(f"{_WORKSPACE}/omnigent") == _WORKSPACE_API_URL
    # The bare root and its API mount were probed — never the UI path itself.
    assert f"{_WORKSPACE}/omnigent/v1/me" not in probed
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "(Databricks workspace-hosted omnigent)." in captured.err


def test_workspace_url_web_ui_path_left_alone_off_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``/omnigent`` URL on a non-workspace host is returned untouched.

    Only the bare root is probed; without the ``server: databricks``
    marker the pasted URL is kept verbatim, so a non-workspace server
    served under ``/omnigent`` still works.
    """

    _scripted_normalizer_httpx(
        monkeypatch,
        {
            "https://omni.example.com/v1/me": _response(401, body={"login_url": "/login"}),
        },
    )

    assert (
        cli_mod._workspace_api_server_url("https://omni.example.com/omnigent")
        == "https://omni.example.com/omnigent"
    )


def test_login_defaults_scheme_to_https(monkeypatch: pytest.MonkeyPatch, token_dir: Path) -> None:
    """A schemeless workspace URL logs in over https.

    The user guide's URLs omit the scheme; ``login`` defaults it
    to https so the probe reaches the workspace API proxy and the stored
    record keys on the https URL.
    """
    from omnigent.cli_auth import load_databricks_workspace_host

    fake = _FakeHttpx(
        responses=[
            _response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'}),
            _response(200, body={"user_id": "alice@example.com"}),
        ]
    )
    _patch_login_env(monkeypatch, fake_httpx=fake)

    # Schemeless input (no https://) — the guide hands out bare URLs.
    result = CliRunner().invoke(cli_group, ["login", "example.databricks.com/api/2.0/omnigent"])

    assert result.exit_code == 0, result.output
    # The probe used the https:// default, and the record keys on it.
    assert fake.requests[0]["url"] == f"{_WORKSPACE_API_URL}/v1/me"
    assert load_databricks_workspace_host(_WORKSPACE_API_URL) == _WORKSPACE
