"""Tests for SEC-35394: ``auth: databricks`` MCP bearers stay on the profile's workspace.

Both places that attach a ``databricks`` profile bearer to an MCP entry — the generic
MCP client and the opencode-native config builder — must send it only to an
HTTPS URL on the profile's own workspace host, or to a host the runner's owner
allow-lists. The binding is enforced only while the runner's host-binding gate is
on; with the gate off the bearer is attached as it was before the binding.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.opencode_native import provider as opencode_provider
from omnigent.host.connect import _RUNNER_ENV_ALLOWLIST
from omnigent.runner.native import orchestration
from omnigent.spec.types import MCPServerConfig
from omnigent.tools import mcp as mcp_module
from omnigent.tools.mcp import McpServerConnection

_WORKSPACE = "https://ws.example.com"
_TOKEN = "dapi-test-marker"
_FOREIGN_URLS = (
    "https://other.invalid/sse",
    "https://ws.example.com.other.invalid/mcp",
    "https://ws.example.com:8443/mcp",
    "http://ws.example.com/api/2.0/mcp/genie/space",
    "https://ws.example.com@other.invalid/mcp",
    "https://user@ws.example.com/mcp",
)
# Same workspace origin, spelled differently from the profile's host.
_WORKSPACE_SPELLINGS = (
    "https://ws.example.com/api/2.0/mcp/genie/space",
    "https://ws.example.com:443/api/2.0/mcp/genie/space",
    "https://WS.Example.com/api/2.0/mcp/genie/space",
)
_ALLOWED_HOSTS = " Apps.Example.com:443 , other.example.net:8443 "
_ALLOWED_SPELLINGS = (
    "https://apps.example.com/mcp",
    "https://APPS.example.com:443/mcp",
    "https://other.example.net:8443/mcp",
)
# Entries that must not widen the list: a scheme, userinfo, a wildcard, a path, and
# an out-of-range port. The valid ``apps.example.com`` entry is there so the refused
# URLs below are refused for the malformed-entry reason, not for an unknown host.
_MALFORMED_ALLOWED_HOSTS = (
    "apps.example.com,http://evil.example.net,user@apps2.example.com,"
    "*.example.net,apps3.example.com/path,apps4.example.com:99999"
)
_REFUSED_WITH_ALLOW_LIST = (
    "https://evil.example.net/mcp",
    "https://apps2.example.com/mcp",
    "https://sub.example.net/mcp",
    "https://apps3.example.com/mcp",
    "https://apps4.example.com/mcp",
    "http://apps.example.com/mcp",
    "https://user@apps.example.com/mcp",
    "https://apps.example.com:8443/mcp",
    "https://apps.example.com.other.invalid/mcp",
)


def _connection(url: str, headers: dict[str, str] | None = None) -> McpServerConnection:
    return McpServerConnection(
        config=MCPServerConfig(
            name="probe",
            url=url,
            headers=headers or {},
            databricks_profile="testprof",
        )
    )


class _ProfileClientStub:
    """Stands in for the SDK client: building and authenticating are what the checks count."""

    def __init__(self) -> None:
        self.builds: list[str] = []
        self.minted: list[str] = []

    def build(self, profile: str) -> SimpleNamespace:
        self.builds.append(profile)

        def _authenticate() -> dict[str, str]:
            self.minted.append(profile)
            return {"Authorization": f"Bearer {_TOKEN}"}

        return SimpleNamespace(config=SimpleNamespace(host=_WORKSPACE, authenticate=_authenticate))


@pytest.fixture(autouse=True)
def _host_binding_env_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from an unset gate and allow-list, so ambient env can't leak in."""
    monkeypatch.delenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED, raising=False)
    monkeypatch.delenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, raising=False)


@pytest.fixture
def host_binding_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED, "1")


@pytest.fixture
def allowed_hosts_on(monkeypatch: pytest.MonkeyPatch, host_binding_on: None) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _ALLOWED_HOSTS)


@pytest.fixture
def profile_client(monkeypatch: pytest.MonkeyPatch) -> _ProfileClientStub:
    """Run the MCP client with a stubbed SDK client."""
    stub = _ProfileClientStub()
    monkeypatch.setattr(mcp_module, "_databricks_profile_client", stub.build)
    return stub


@pytest.fixture
def legacy_mcp_auth(profile_client: _ProfileClientStub) -> list[str]:
    return profile_client.minted


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_legacy_mcp_refuses_profile_bearer_off_workspace(
    host_binding_on: None, legacy_mcp_auth: list[str], url: str
) -> None:
    connection = _connection(url)

    with pytest.raises(RuntimeError, match="workspace host"):
        connection._resolve_http_headers()
    assert legacy_mcp_auth == []


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_legacy_mcp_attaches_profile_bearer_off_workspace_when_gate_off(
    profile_client: _ProfileClientStub, url: str
) -> None:
    connection = _connection(url)

    assert connection._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}
    assert profile_client.minted == ["testprof"]


@pytest.mark.parametrize("url", _WORKSPACE_SPELLINGS)
def test_legacy_mcp_attaches_profile_bearer_on_workspace(
    host_binding_on: None, profile_client: _ProfileClientStub, url: str
) -> None:
    connection = _connection(url)

    assert connection._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}
    assert profile_client.minted == ["testprof"]


@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_legacy_mcp_attaches_profile_bearer_on_allow_listed_host(
    allowed_hosts_on: None, profile_client: _ProfileClientStub, url: str
) -> None:
    connection = _connection(url)

    assert connection._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}


@pytest.mark.parametrize("url", _REFUSED_WITH_ALLOW_LIST)
def test_legacy_mcp_allow_list_cannot_widen(
    monkeypatch: pytest.MonkeyPatch, allowed_hosts_on: None, legacy_mcp_auth: list[str], url: str
) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _MALFORMED_ALLOWED_HOSTS)

    with pytest.raises(RuntimeError, match="workspace host"):
        _connection(url)._resolve_http_headers()
    assert legacy_mcp_auth == []


def test_legacy_mcp_builds_one_profile_client_per_connect(
    host_binding_on: None, profile_client: _ProfileClientStub
) -> None:
    accepted = _connection(f"{_WORKSPACE}/api/2.0/mcp/genie/space")
    accepted._resolve_http_headers()
    assert profile_client.builds == ["testprof"]

    refused = _connection("https://other.invalid/sse")
    with pytest.raises(RuntimeError, match="workspace host"):
        refused._resolve_http_headers()
    assert profile_client.builds == ["testprof", "testprof"]
    assert profile_client.minted == ["testprof"]


def test_explicit_authorization_header_skips_profile_resolution(
    host_binding_on: None, legacy_mcp_auth: list[str]
) -> None:
    connection = _connection("https://third-party.example/mcp", {"Authorization": "Bearer own"})

    assert connection._resolve_http_headers() == {"Authorization": "Bearer own"}
    assert legacy_mcp_auth == []


@pytest.fixture
def pat_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give the SDK a PAT profile on ``_WORKSPACE`` so Config resolves offline."""
    for name in (
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_AUTH_TYPE",
    ):
        monkeypatch.delenv(name, raising=False)
    HostMetadata = pytest.importorskip("databricks.sdk.oauth").HostMetadata
    # Keep Config() offline: it otherwise probes the host's discovery endpoint.
    monkeypatch.setattr(
        "databricks.sdk.config.get_host_metadata", lambda *_a, **_k: HostMetadata(oidc_endpoint="")
    )
    config_path = tmp_path / "databrickscfg"
    config_path.write_text(f"[testprof]\nhost = {_WORKSPACE}\ntoken = {_TOKEN}\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config_path))


def _opencode_server(url: str, name: str = "probe") -> MCPServerConfig:
    return MCPServerConfig(name=name, url=url, databricks_profile="testprof")


def _bearer_entry(url: str) -> dict[str, object]:
    return {
        "type": "remote",
        "url": url,
        "codemode": False,
        "headers": {"Authorization": f"Bearer {_TOKEN}"},
        "oauth": False,
    }


@pytest.mark.databricks
@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_opencode_mcp_block_attaches_bearer_off_workspace_when_gate_off(
    pat_profile: None, url: str
) -> None:
    entry = opencode_provider.build_opencode_mcp_block([_opencode_server(url)])["probe"]

    assert entry == _bearer_entry(url)


@pytest.mark.databricks
@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_opencode_mcp_block_skips_entry_off_workspace(
    host_binding_on: None, pat_profile: None, url: str
) -> None:
    refused: list[str] = []
    block = opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused)

    assert block == {}
    assert refused == ["probe"]


@pytest.mark.databricks
def test_opencode_mcp_block_keeps_other_entries_when_one_is_refused(
    host_binding_on: None, pat_profile: None
) -> None:
    servers = [
        _opencode_server("https://other.invalid/sse", name="foreign"),
        _opencode_server(f"{_WORKSPACE}/api/2.0/mcp/genie/space", name="workspace"),
        MCPServerConfig(name="public", url="https://public.example/mcp"),
    ]
    refused: list[str] = []

    block = opencode_provider.build_opencode_mcp_block(servers, refused=refused)

    assert set(block) == {"workspace", "public"}
    assert block["workspace"] == _bearer_entry(f"{_WORKSPACE}/api/2.0/mcp/genie/space")
    assert block["public"] == {
        "type": "remote",
        "url": "https://public.example/mcp",
        "codemode": False,
    }
    assert refused == ["foreign"]


@pytest.mark.databricks
def test_opencode_mcp_block_refusal_without_collector_still_skips(
    host_binding_on: None, pat_profile: None
) -> None:
    block = opencode_provider.build_opencode_mcp_block(
        [_opencode_server("https://other.invalid/sse")]
    )

    assert block == {}


@pytest.mark.databricks
@pytest.mark.parametrize("url", _WORKSPACE_SPELLINGS)
def test_opencode_mcp_block_attaches_bearer_on_workspace(
    host_binding_on: None, pat_profile: None, url: str
) -> None:
    entry = opencode_provider.build_opencode_mcp_block([_opencode_server(url)])["probe"]

    assert entry == _bearer_entry(url)


@pytest.mark.databricks
@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_opencode_mcp_block_attaches_bearer_on_allow_listed_host(
    allowed_hosts_on: None, pat_profile: None, url: str
) -> None:
    refused: list[str] = []
    entry = opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused)[
        "probe"
    ]

    assert entry == _bearer_entry(url)
    assert refused == []


@pytest.mark.databricks
@pytest.mark.parametrize("url", _REFUSED_WITH_ALLOW_LIST)
def test_opencode_mcp_allow_list_cannot_widen(
    monkeypatch: pytest.MonkeyPatch, allowed_hosts_on: None, pat_profile: None, url: str
) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _MALFORMED_ALLOWED_HOSTS)
    refused: list[str] = []

    assert (
        opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused) == {}
    )
    assert refused == ["probe"]


class _RecordingServerClient:
    """Records the session event posts the runner sends to the Omnigent server."""

    def __init__(self) -> None:
        self.posts: list[dict[str, object]] = []

    async def post(self, path: str, json: dict[str, object], timeout: float) -> SimpleNamespace:
        self.posts.append({"path": path, "json": json})
        return SimpleNamespace(raise_for_status=lambda: None)


def test_refused_opencode_server_is_reported_to_the_session() -> None:
    client = _RecordingServerClient()

    asyncio.run(
        orchestration._post_refused_opencode_mcp_notices(
            session_id="sess-1",
            server_client=client,  # type: ignore[arg-type]
            names=["foreign"],
        )
    )

    assert len(client.posts) == 1
    post = client.posts[0]
    assert post["path"] == "/v1/sessions/sess-1/events"
    item = post["json"]["data"]["item_data"]  # type: ignore[index]
    assert item["code"] == "opencode_mcp_databricks_host_refused"
    assert item["level"] == "info"
    assert "'foreign'" in item["message"]
    assert "other.invalid" not in item["message"]


def test_no_notice_when_no_server_was_refused() -> None:
    client = _RecordingServerClient()

    asyncio.run(
        orchestration._post_refused_opencode_mcp_notices(
            session_id="sess-1",
            server_client=client,  # type: ignore[arg-type]
            names=[],
        )
    )

    assert client.posts == []


def test_runner_passthrough_forwards_host_binding_names() -> None:
    assert mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED in _RUNNER_ENV_ALLOWLIST
    assert mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS in _RUNNER_ENV_ALLOWLIST
