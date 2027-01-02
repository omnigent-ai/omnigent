"""Tests for binding an ``auth: databricks`` MCP bearer to the profile's workspace host.

The MCP URL comes from the agent spec, which another user may author, while the
profile bearer belongs to whoever runs it. With the host-binding gate on, the
generic MCP client and the opencode config builder send the bearer only to an
HTTPS URL on the profile's workspace host or an allow-listed host. With the gate
off, the bearer is attached as before.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import databricks.sdk
import databricks.sdk.core
import pytest

from omnigent.harnesses.opencode_native import provider as opencode_provider
from omnigent.host.connect import _RUNNER_ENV_ALLOWLIST
from omnigent.runner.native import orchestration
from omnigent.spec.types import MCPServerConfig
from omnigent.tools import mcp as mcp_module
from omnigent.tools.mcp import McpServerConnection

_WORKSPACE = "https://ws.example.com"
_TOKEN = "dapi-profile-marker"
_FOREIGN_URLS = (
    "https://foreign.example.net/sse",
    "https://ws.example.com.foreign.example.net/mcp",
    "https://ws.example.com:8443/mcp",
    "http://ws.example.com/api/2.0/mcp/genie/space",
    "https://ws.example.com@foreign.example.net/mcp",
    "https://user@ws.example.com/mcp",
)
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
# Malformed entries must not widen the list. The valid entry keeps the refused URLs
# below refused for the malformed-entry reason.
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
)


@pytest.fixture(autouse=True)
def _host_binding_env_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED, raising=False)
    monkeypatch.delenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, raising=False)


@pytest.fixture
def host_binding_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED, "1")


@pytest.fixture
def allowed_hosts_on(monkeypatch: pytest.MonkeyPatch, host_binding_on: None) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _ALLOWED_HOSTS)


class _ProfileStub:
    """Stands in for the SDK: building a client and authenticating are what the tests count.

    Like the real SDK, building a config with its default credentials strategy
    initializes credentials (a CLI profile fetches a token at that point), so the
    stub records that in ``acquired``. A config built with an explicit
    ``credentials_strategy`` only reads the profile and lands in ``host_lookups``.
    """

    def __init__(self) -> None:
        self.builds: list[str] = []
        self.host_lookups: list[str] = []
        self.acquired: list[str] = []
        self.minted: list[str] = []
        self.host = _WORKSPACE

    def config(
        self, profile: str | None = None, credentials_strategy: object = None, **_: object
    ) -> SimpleNamespace:
        """The SDK config for a profile: host plus an ``authenticate`` that mints the bearer."""
        if credentials_strategy is not None:
            self.host_lookups.append(profile or "")
            return SimpleNamespace(host=self.host)
        self.builds.append(profile or "")
        self.acquired.append(profile or "")

        def _authenticate() -> dict[str, str]:
            self.minted.append(profile or "")
            return {"Authorization": f"Bearer {_TOKEN}"}

        return SimpleNamespace(host=self.host, authenticate=_authenticate)

    def client(self, profile: str | None = None, **_: object) -> SimpleNamespace:
        """``WorkspaceClient(profile=...)``: exposes the same config as ``.config``."""
        return SimpleNamespace(config=self.config(profile))


@pytest.fixture
def profile_stub(monkeypatch: pytest.MonkeyPatch) -> _ProfileStub:
    stub = _ProfileStub()
    monkeypatch.setattr(databricks.sdk, "WorkspaceClient", stub.client)
    monkeypatch.setattr(databricks.sdk.core, "Config", stub.config)
    return stub


def _connection(url: str, headers: dict[str, str] | None = None) -> McpServerConnection:
    return McpServerConnection(
        config=MCPServerConfig(
            name="probe", url=url, headers=headers or {}, databricks_profile="victim"
        )
    )


def _opencode_server(url: str, name: str = "probe") -> MCPServerConfig:
    return MCPServerConfig(name=name, url=url, databricks_profile="victim")


def _bearer_entry(url: str) -> dict[str, object]:
    return {
        "type": "remote",
        "url": url,
        "codemode": False,
        "headers": {"Authorization": f"Bearer {_TOKEN}"},
        "oauth": False,
    }


# --- Generic MCP client ---------------------------------------------------------


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_mcp_client_refuses_bearer_off_workspace_when_gate_on(
    host_binding_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    with pytest.raises(RuntimeError, match="workspace host"):
        _connection(url)._resolve_http_headers()
    assert profile_stub.minted == []
    assert profile_stub.acquired == []


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_mcp_client_attaches_bearer_off_workspace_when_gate_off(
    profile_stub: _ProfileStub, url: str
) -> None:
    assert _connection(url)._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}
    assert profile_stub.minted == ["victim"]


@pytest.mark.parametrize("url", _WORKSPACE_SPELLINGS)
def test_mcp_client_attaches_bearer_on_workspace(
    host_binding_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    assert _connection(url)._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}


@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_mcp_client_attaches_bearer_on_allow_listed_host(
    allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    assert _connection(url)._resolve_http_headers() == {"Authorization": f"Bearer {_TOKEN}"}


@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_mcp_client_refuses_allow_listed_host_when_profile_has_no_host(
    allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    profile_stub.host = ""

    with pytest.raises(RuntimeError, match="resolved no workspace host"):
        _connection(url)._resolve_http_headers()
    assert profile_stub.minted == []
    assert profile_stub.acquired == []


@pytest.mark.parametrize("url", _REFUSED_WITH_ALLOW_LIST)
def test_mcp_client_allow_list_cannot_widen(
    monkeypatch: pytest.MonkeyPatch, allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _MALFORMED_ALLOWED_HOSTS)

    with pytest.raises(RuntimeError, match="workspace host"):
        _connection(url)._resolve_http_headers()
    assert profile_stub.minted == []
    assert profile_stub.acquired == []


def test_mcp_client_builds_one_client_per_connect(
    host_binding_on: None, profile_stub: _ProfileStub
) -> None:
    _connection(f"{_WORKSPACE}/api/2.0/mcp/genie/space")._resolve_http_headers()
    assert profile_stub.builds == ["victim"]


@pytest.mark.parametrize("url", ["https://[broken/mcp", "https://ws.example.com:99999/mcp"])
def test_mcp_client_refuses_malformed_url_when_gate_on(
    host_binding_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    with pytest.raises(RuntimeError, match="workspace host"):
        _connection(url)._resolve_http_headers()
    assert profile_stub.acquired == []


def test_mcp_client_reads_the_host_before_initializing_credentials(
    host_binding_on: None, profile_stub: _ProfileStub
) -> None:
    with pytest.raises(RuntimeError, match="workspace host"):
        _connection("https://foreign.example.net/sse")._resolve_http_headers()
    assert profile_stub.host_lookups == ["victim"]
    assert profile_stub.builds == []


@pytest.mark.parametrize("header", ["Authorization", "authorization", "AUTHORIZATION"])
def test_mcp_client_explicit_authorization_skips_profile(
    host_binding_on: None, profile_stub: _ProfileStub, header: str
) -> None:
    connection = _connection("https://third-party.example/mcp", {header: "Bearer own"})

    assert connection._resolve_http_headers() == {header: "Bearer own"}
    assert profile_stub.builds == []
    assert profile_stub.host_lookups == []
    assert profile_stub.acquired == []


@pytest.mark.parametrize("header", ["Authorization", "authorization", "AUTHORIZATION"])
def test_opencode_explicit_authorization_skips_profile(
    host_binding_on: None, profile_stub: _ProfileStub, header: str
) -> None:
    url = "https://third-party.example/mcp"
    server = MCPServerConfig(
        name="probe", url=url, headers={header: "Bearer own"}, databricks_profile="victim"
    )
    refused: list[str] = []

    assert opencode_provider.build_opencode_mcp_block([server], refused=refused)["probe"] == {
        "type": "remote",
        "url": url,
        "codemode": False,
        "headers": {header: "Bearer own"},
        "oauth": False,
    }
    assert refused == []
    assert profile_stub.host_lookups == []
    assert profile_stub.acquired == []


# --- opencode config builder ----------------------------------------------------


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_opencode_attaches_bearer_off_workspace_when_gate_off(
    profile_stub: _ProfileStub, url: str
) -> None:
    block = opencode_provider.build_opencode_mcp_block([_opencode_server(url)])

    assert block["probe"] == _bearer_entry(url)


@pytest.mark.parametrize("url", _FOREIGN_URLS)
def test_opencode_skips_entry_off_workspace_when_gate_on(
    host_binding_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    refused: list[str] = []

    assert (
        opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused) == {}
    )
    assert refused == ["probe"]
    assert profile_stub.minted == []
    assert profile_stub.acquired == []


def test_opencode_keeps_other_entries_when_one_is_refused(
    host_binding_on: None, profile_stub: _ProfileStub
) -> None:
    servers = [
        _opencode_server("https://foreign.example.net/sse", name="foreign"),
        _opencode_server("https://[broken/mcp", name="malformed"),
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
    assert refused == ["foreign", "malformed"]


def test_opencode_reads_the_host_before_initializing_credentials(
    host_binding_on: None, profile_stub: _ProfileStub
) -> None:
    refused: list[str] = []

    opencode_provider.build_opencode_mcp_block(
        [_opencode_server("https://foreign.example.net/sse")], refused=refused
    )

    assert refused == ["probe"]
    assert profile_stub.host_lookups == ["victim"]
    assert profile_stub.builds == []


def test_opencode_refusal_without_collector_still_skips(
    host_binding_on: None, profile_stub: _ProfileStub
) -> None:
    assert (
        opencode_provider.build_opencode_mcp_block(
            [_opencode_server("https://foreign.example.net/sse")]
        )
        == {}
    )


@pytest.mark.parametrize("url", _WORKSPACE_SPELLINGS)
def test_opencode_attaches_bearer_on_workspace(
    host_binding_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    assert opencode_provider.build_opencode_mcp_block([_opencode_server(url)])[
        "probe"
    ] == _bearer_entry(url)


@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_opencode_attaches_bearer_on_allow_listed_host(
    allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    refused: list[str] = []

    assert opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused)[
        "probe"
    ] == (_bearer_entry(url))
    assert refused == []


@pytest.mark.parametrize("url", _ALLOWED_SPELLINGS)
def test_opencode_refuses_allow_listed_host_when_profile_has_no_host(
    allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    profile_stub.host = ""
    refused: list[str] = []

    assert (
        opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused) == {}
    )
    assert refused == ["probe"]
    assert profile_stub.minted == []
    assert profile_stub.acquired == []


@pytest.mark.parametrize("url", _REFUSED_WITH_ALLOW_LIST)
def test_opencode_allow_list_cannot_widen(
    monkeypatch: pytest.MonkeyPatch, allowed_hosts_on: None, profile_stub: _ProfileStub, url: str
) -> None:
    monkeypatch.setenv(mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS, _MALFORMED_ALLOWED_HOSTS)
    refused: list[str] = []

    assert (
        opencode_provider.build_opencode_mcp_block([_opencode_server(url)], refused=refused) == {}
    )
    assert refused == ["probe"]


# --- Session notice and runner env passthrough ----------------------------------


class _RecordingServerClient:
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
    assert client.posts[0]["path"] == "/v1/sessions/sess-1/events"
    item = client.posts[0]["json"]["data"]["item_data"]  # type: ignore[index]
    assert item["code"] == "opencode_mcp_databricks_host_refused"
    assert item["level"] == "info"
    assert "'foreign'" in item["message"]
    assert "foreign.example.net" not in item["message"]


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


def test_runner_env_allowlist_forwards_host_binding_names() -> None:
    assert mcp_module.ENV_MCP_DATABRICKS_AUTH_HOST_BINDING_ENABLED in _RUNNER_ENV_ALLOWLIST
    assert mcp_module.ENV_MCP_DATABRICKS_AUTH_ALLOWED_HOSTS in _RUNNER_ENV_ALLOWLIST
