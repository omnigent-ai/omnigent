"""Uploaded bundles get the session MCP-server rule for stdio and non-public http servers.

``omnigent/server/bundles.py``: the upload, create and install entry points
(``validate_policy_params=True``) count, and with ``reject_unsafe_mcp_servers`` set reject, a stdio
MCP server or an http MCP server whose host is not public, in the agent or any sub-agent. Only the
url's authority picks the host: a ``${VAR}`` in its authority is ``unresolved``, counted and never
refused or resolved, while a placeholder in the path, query or fragment does not hide a concrete
host. Each distinct host name is resolved once per upload. The upload waits on its lookups for no
more than the lookup time; a host not resolved by then is ``not_resolved``, refused with the reject
flag on. On a machine the caller connected (not a server-managed sandbox), a server is counted but
never refused: for a create, on the requested host or, for a child sharing its parent's runner, the
parent's routed host; for an agent replacement, when every session on the row, archived ones
included, routes to such a machine. That walk runs only with the reject flag on and a caller-owned
replacing host, pages through the row's sessions, and stops at the first session elsewhere. With
neither ``reject_unsafe_mcp_servers`` nor ``count_unsafe_mcp_servers`` set, the upload inspects no
MCP server and resolves no host. The routes read two gates that default to the
``OMNIGENT_REJECT_UNSAFE_BUNDLE_MCP_SERVERS`` and ``OMNIGENT_COUNT_UNSAFE_BUNDLE_MCP_SERVERS``
switches, both off when unset. A host may install its own with
``set_bundle_mcp_server_guard_gate``.
"""

from __future__ import annotations

import asyncio
import io
import socket
import tarfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.db.utils import clear_engine_cache
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import ROUTING_LABEL_KEYS, routing_host_id, runner_host_id
from omnigent.server import bundles
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.bundles import caller_owns_connected_host, validate_agent_bundle
from omnigent.server.routes import _host_launch
from omnigent.server.routes._session_harness_readiness import validate_create_harness_readiness
from omnigent.server.routes._sessions.helpers import _authorize_bundled_parent_and_inherit_runner
from omnigent.server.routes.sessions import routes_agent
from omnigent.server.routes.sessions.routes_agent import (
    _AGENT_EXEMPTION_SESSION_BUDGET,
    _AGENT_SESSION_PAGE_SIZE,
    _own_host_exempts_agent_update,
    register_agent_routes,
)
from omnigent.server.routes.sessions.routes_core import _bundled_create_runs_on_callers_machine
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_CONFIG = b"spec_version: 1\nname: example\nexecutor:\n  config:\n    harness: claude-sdk\n"
_SUB_CONFIG = b"spec_version: 1\nname: helper\nexecutor:\n  config:\n    harness: claude-sdk\n"
_STDIO = b"name: shell\ntransport: stdio\ncommand: /bin/sh\nargs: ['-c', 'true']\n"
_METADATA_URL = b"name: meta\ntransport: http\nurl: http://169.254.169.254/latest\n"
_LOOPBACK_URL = b"name: loop\ntransport: http\nurl: http://127.0.0.1:8080/mcp\n"
_PUBLIC_URL = b"name: public\ntransport: http\nurl: https://8.8.8.8/sse\n"
_PLACEHOLDER_URL = b"name: templ\ntransport: http\nurl: ${MCP_URL}/sse\n"
_NAMED_HOST_URL = b"name: named\ntransport: http\nurl: https://mcp.example.invalid/sse\n"
_LOCAL_SINGLE_USER = "OMNIGENT_LOCAL_SINGLE_USER"


@pytest.fixture(autouse=True)
def _multi_tenant_server(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite's conftest sets the single-user marker; these tests assert the multi-tenant rule
    # unless they set it themselves.
    monkeypatch.delenv(_LOCAL_SINGLE_USER, raising=False)
    monkeypatch.delenv(bundles.REJECT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, raising=False)
    monkeypatch.delenv(bundles.COUNT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, raising=False)


def _bundle(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _RecordingCounter:
    """Stands in for the OpenTelemetry counter so the test can read what was counted."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        assert amount == 1
        self.calls.append(dict(attributes))


class _Lookups:
    """Records every getaddrinfo call; answers from a fixed table, and unknown names fail."""

    def __init__(self, table: dict[str, str]) -> None:
        self.table = table
        self.hosts: list[str] = []

    def __call__(self, host, port, *args, **kwargs):
        self.hosts.append(host)
        if host not in self.table:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (self.table[host], 0))
        ]


@pytest.fixture
def counter(monkeypatch: pytest.MonkeyPatch) -> _RecordingCounter:
    # The meter is process-global OpenTelemetry state; record into a local fake instead.
    recording = _RecordingCounter()
    monkeypatch.setattr(bundles, "_unsafe_bundle_mcp_servers_counter", lambda: recording)
    monkeypatch.delenv(_LOCAL_SINGLE_USER, raising=False)
    return recording


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> _Lookups:
    recording = _Lookups({"localhost": "127.0.0.1", "mcp.example.invalid": "8.8.4.4"})
    monkeypatch.setattr(bundles.socket, "getaddrinfo", recording)
    return recording


def _upload(
    bundle: bytes,
    *,
    reject: bool = False,
    count: bool = False,
    caller_owns_host: bool | Callable[[], bool] = False,
):
    return validate_agent_bundle(
        bundle,
        enforce_handler_allowlist=True,
        validate_policy_params=True,
        reject_unsafe_mcp_servers=reject,
        count_unsafe_mcp_servers=count,
        caller_owns_host=caller_owns_host,
    )


def _assert_forbidden(bundle: bytes, **kwargs) -> OmnigentError:
    with pytest.raises(OmnigentError) as raised:
        _upload(bundle, reject=True, **kwargs)
    assert raised.value.code == ErrorCode.FORBIDDEN
    return raised.value


@pytest.mark.parametrize(
    ("sidecar", "transport", "reason"),
    [
        (_STDIO, "stdio", "stdio"),
        (_METADATA_URL, "http", "internal_address"),
        (_LOOPBACK_URL, "http", "loopback"),
    ],
)
def test_switch_on_rejects_unsafe_mcp_server(counter, sidecar, transport, reason) -> None:
    _assert_forbidden(_bundle({"config.yaml": _CONFIG, "tools/mcp/server.yaml": sidecar}))
    assert counter.calls == [{"transport": transport, "reason": reason, "action": "rejected"}]


def test_switch_on_rejects_unsafe_mcp_server_in_sub_agent(counter) -> None:
    bundle = _bundle(
        {
            "config.yaml": _CONFIG,
            "agents/helper/config.yaml": _SUB_CONFIG,
            "agents/helper/tools/mcp/shell.yaml": _STDIO,
        }
    )
    _assert_forbidden(bundle)
    assert counter.calls == [{"transport": "stdio", "reason": "stdio", "action": "rejected"}]


def test_refusal_lists_every_offending_server(counter) -> None:
    error = _assert_forbidden(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/meta.yaml": _METADATA_URL,
                "tools/mcp/loop.yaml": _LOOPBACK_URL,
            }
        )
    )
    message = str(error)
    assert "'shell'" in message and "'meta'" in message and "'loop'" in message
    assert sorted(call["reason"] for call in counter.calls) == [
        "internal_address",
        "loopback",
        "stdio",
    ]


def test_switch_off_counts_and_accepts(counter, lookups) -> None:
    spec = _upload(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/meta.yaml": _METADATA_URL,
            }
        ),
        count=True,
    )
    assert sorted(server.name for server in spec.mcp_servers) == ["meta", "shell"]
    assert sorted(call["transport"] for call in counter.calls) == ["http", "stdio"]
    assert {call["action"] for call in counter.calls} == {"allowed"}


def test_switch_on_accepts_public_http_mcp_server(counter) -> None:
    spec = _upload(
        _bundle({"config.yaml": _CONFIG, "tools/mcp/public.yaml": _PUBLIC_URL}), reject=True
    )
    assert [server.name for server in spec.mcp_servers] == ["public"]
    assert counter.calls == []


def test_local_single_user_server_accepts_stdio(counter, monkeypatch) -> None:
    monkeypatch.setenv(_LOCAL_SINGLE_USER, "1")
    spec = _upload(_bundle({"config.yaml": _CONFIG, "tools/mcp/shell.yaml": _STDIO}), reject=True)
    assert [server.name for server in spec.mcp_servers] == ["shell"]
    assert counter.calls == []


def test_stored_bundle_reread_is_unaffected(counter) -> None:
    spec = validate_agent_bundle(
        _bundle({"config.yaml": _CONFIG, "tools/mcp/shell.yaml": _STDIO}),
        enforce_handler_allowlist=True,
        reject_unsafe_mcp_servers=True,
    )
    assert [server.name for server in spec.mcp_servers] == ["shell"]
    assert counter.calls == []


def test_caller_own_host_counts_stdio_and_loopback_without_refusing(counter) -> None:
    spec = _upload(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/loop.yaml": _LOOPBACK_URL,
            }
        ),
        reject=True,
        caller_owns_host=True,
    )
    assert sorted(server.name for server in spec.mcp_servers) == ["loop", "shell"]
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "allowed"),
        ("stdio", "allowed"),
    ]


@pytest.mark.parametrize(
    "url", [b"${MCP_URL}/sse", b"https://${WORKSPACE_HOST}/api/2.0/mcp/functions/x"]
)
def test_placeholder_in_authority_is_counted_not_refused_with_flag_on(
    counter, lookups, url
) -> None:
    body = b"name: templ\ntransport: http\nurl: " + url + b"\n"
    spec = _upload(_bundle({"config.yaml": _CONFIG, "tools/mcp/templ.yaml": body}), reject=True)
    assert [server.name for server in spec.mcp_servers] == ["templ"]
    assert counter.calls == [{"transport": "http", "reason": "unresolved", "action": "allowed"}]
    assert lookups.hosts == []


def test_placeholder_in_authority_is_counted_not_refused_with_count_only(counter, lookups) -> None:
    spec = _upload(
        _bundle({"config.yaml": _CONFIG, "tools/mcp/templ.yaml": _PLACEHOLDER_URL}), count=True
    )
    assert [server.name for server in spec.mcp_servers] == ["templ"]
    assert counter.calls == [{"transport": "http", "reason": "unresolved", "action": "allowed"}]
    assert lookups.hosts == []


@pytest.mark.parametrize(
    "url",
    [
        b"http://169.254.169.254/latest/meta-data/${x}",
        b"http://169.254.169.254/latest/meta-data/?key=${x}",
        b"http://169.254.169.254/latest/meta-data/#${x}",
        b"http://169.254.169.254/latest/${a}/${b}#${x}",
    ],
)
def test_concrete_metadata_host_is_refused_with_placeholders_outside_authority(
    counter, lookups, url
) -> None:
    body = b"name: meta\ntransport: http\nurl: " + url + b"\n"
    _assert_forbidden(_bundle({"config.yaml": _CONFIG, "tools/mcp/meta.yaml": body}))
    assert counter.calls == [
        {"transport": "http", "reason": "internal_address", "action": "rejected"}
    ]
    # The concrete host is judged as a literal, with no lookup.
    assert lookups.hosts == []


def test_userinfo_placeholder_does_not_hide_concrete_host(counter, lookups) -> None:
    body = b"name: meta\ntransport: http\nurl: http://${TOKEN}@169.254.169.254/latest\n"
    _assert_forbidden(_bundle({"config.yaml": _CONFIG, "tools/mcp/meta.yaml": body}))
    assert counter.calls == [
        {"transport": "http", "reason": "internal_address", "action": "rejected"}
    ]


def test_placeholder_in_path_is_counted_as_allowed_with_count_only(counter, lookups) -> None:
    body = b"name: meta\ntransport: http\nurl: http://169.254.169.254/latest/${x}\n"
    spec = _upload(_bundle({"config.yaml": _CONFIG, "tools/mcp/meta.yaml": body}), count=True)
    assert [server.name for server in spec.mcp_servers] == ["meta"]
    assert counter.calls == [
        {"transport": "http", "reason": "internal_address", "action": "allowed"}
    ]


def _http_servers(names: list[str]) -> dict[str, bytes]:
    return {
        f"tools/mcp/s{index}.yaml": f"name: s{index}\ntransport: http\nurl: https://{name}/sse\n".encode()
        for index, name in enumerate(names)
    }


def test_each_distinct_host_is_resolved_once_across_sub_agents(counter, lookups) -> None:
    files = {"config.yaml": _CONFIG, "agents/helper/config.yaml": _SUB_CONFIG}
    files.update(_http_servers(["mcp.example.invalid"] * 12))
    files.update(
        {
            f"agents/helper/{name}": body
            for name, body in _http_servers(["MCP.example.invalid"] * 12).items()
        }
    )

    spec = _upload(_bundle(files), reject=True)

    assert len(spec.mcp_servers) == 12 and len(spec.sub_agents[0].mcp_servers) == 12
    assert lookups.hosts == ["mcp.example.invalid"]
    assert counter.calls == []


def test_many_public_hosts_are_not_refused_for_their_number(counter, lookups) -> None:
    names = [f"h{i}.example.invalid" for i in range(40)]
    lookups.table.update(dict.fromkeys(names, "8.8.8.8"))
    files = {"config.yaml": _CONFIG, **_http_servers(names)}

    spec = _upload(_bundle(files), reject=True)

    assert len(spec.mcp_servers) == len(names)
    assert sorted(lookups.hosts) == sorted(names)
    assert counter.calls == []


class _LookupClock:
    """A clock that each lookup advances by one second, so the lookup time runs out."""

    def __init__(self, lookups: _Lookups) -> None:
        self.now = 0.0
        self._lookups = lookups

    def __call__(self) -> float:
        return self.now

    def getaddrinfo(self, host, port, *args, **kwargs):
        self.now += 1.0
        return self._lookups(host, port, *args, **kwargs)


@pytest.fixture
def slow_lookups(monkeypatch: pytest.MonkeyPatch, lookups: _Lookups) -> list[str]:
    clock = _LookupClock(lookups)
    monkeypatch.setattr(bundles, "_monotonic", clock)
    monkeypatch.setattr(bundles.socket, "getaddrinfo", clock.getaddrinfo)
    names = [
        f"h{i}.example.invalid"
        for i in range(int(bundles._MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD) + 2)
    ]
    lookups.table.update(dict.fromkeys(names, "8.8.8.8"))
    return names


def test_hosts_past_the_lookup_time_are_refused_with_flag_on(
    counter, lookups, slow_lookups
) -> None:
    error = _assert_forbidden(_bundle({"config.yaml": _CONFIG, **_http_servers(slow_lookups)}))

    budget = int(bundles._MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD)
    assert len(lookups.hosts) == budget
    assert "took too long to resolve" in str(error) and "retried" in str(error)
    assert sorted(call["reason"] for call in counter.calls) == ["not_resolved"] * (
        len(slow_lookups) - budget
    )
    assert {call["action"] for call in counter.calls} == {"rejected"}


def test_hosts_past_the_lookup_time_are_counted_with_count_only(
    counter, lookups, slow_lookups
) -> None:
    spec = _upload(_bundle({"config.yaml": _CONFIG, **_http_servers(slow_lookups)}), count=True)

    budget = int(bundles._MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD)
    assert len(spec.mcp_servers) == len(slow_lookups)
    assert len(lookups.hosts) == budget
    assert sorted(call["reason"] for call in counter.calls) == ["not_resolved"] * (
        len(slow_lookups) - budget
    )
    assert {call["action"] for call in counter.calls} == {"allowed"}


def test_both_flags_off_runs_no_walk_and_no_lookup(counter, lookups, monkeypatch) -> None:
    def walk_not_expected(*args, **kwargs):
        raise AssertionError("the MCP-server walk must not run with both flags off")

    monkeypatch.setattr(bundles, "_check_uploaded_unsafe_mcp_servers", walk_not_expected)
    spec = _upload(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/named.yaml": _NAMED_HOST_URL,
            }
        )
    )
    assert sorted(server.name for server in spec.mcp_servers) == ["named", "shell"]
    assert lookups.hosts == []
    assert counter.calls == []


def test_count_only_flag_counts_and_refuses_nothing(counter, lookups) -> None:
    spec = _upload(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/meta.yaml": _METADATA_URL,
                "tools/mcp/named.yaml": _NAMED_HOST_URL,
            }
        ),
        count=True,
    )
    assert sorted(server.name for server in spec.mcp_servers) == ["meta", "named", "shell"]
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("internal_address", "allowed"),
        ("stdio", "allowed"),
    ]
    # Only the named host is looked up; the metadata literal is judged without a lookup.
    assert lookups.hosts == ["mcp.example.invalid"]


def test_unresolvable_host_fails_closed_with_retry_message(counter, lookups) -> None:
    unresolvable = b"name: gone\ntransport: http\nurl: https://nxdomain.example.invalid/sse\n"
    error = _assert_forbidden(
        _bundle({"config.yaml": _CONFIG, "tools/mcp/gone.yaml": unresolvable})
    )
    assert "could not be resolved" in str(error)
    assert "retried" in str(error)
    assert counter.calls == [{"transport": "http", "reason": "dns_error", "action": "rejected"}]


def test_slow_lookup_is_not_resolved_within_the_budget(counter, monkeypatch) -> None:
    # A resolver that outlives the upload's lookup time: the upload returns within the budget,
    # with the host not_resolved. The blocked lookup is released after the upload returns.
    release = threading.Event()

    def sleeping_resolver(host, port, *args, **kwargs):
        release.wait(30)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(bundles, "_MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD", 0.2)
    monkeypatch.setattr(bundles.socket, "getaddrinfo", sleeping_resolver)
    started = time.monotonic()
    try:
        error = _assert_forbidden(
            _bundle({"config.yaml": _CONFIG, "tools/mcp/slow.yaml": _NAMED_HOST_URL})
        )
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 2.0
    assert "took too long to resolve" in str(error)
    assert counter.calls == [{"transport": "http", "reason": "not_resolved", "action": "rejected"}]


def test_slow_lookup_is_counted_within_the_budget_with_count_only(counter, monkeypatch) -> None:
    release = threading.Event()

    def sleeping_resolver(host, port, *args, **kwargs):
        release.wait(30)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(bundles, "_MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD", 0.2)
    monkeypatch.setattr(bundles.socket, "getaddrinfo", sleeping_resolver)
    started = time.monotonic()
    try:
        spec = _upload(
            _bundle({"config.yaml": _CONFIG, "tools/mcp/slow.yaml": _NAMED_HOST_URL}), count=True
        )
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 2.0
    assert [server.name for server in spec.mcp_servers] == ["named"]
    assert counter.calls == [{"transport": "http", "reason": "not_resolved", "action": "allowed"}]


def test_hung_lookups_do_not_starve_the_next_upload(counter, monkeypatch) -> None:
    # Each hung lookup outlives its upload's budget and keeps its pool worker. A later upload's
    # public host must still resolve on a worker of its own, not time out queued behind them.
    release = threading.Event()
    hung_hosts = {f"hung{i}.example.invalid" for i in range(4)}

    def resolver(host, port, *args, **kwargs):
        if host in hung_hosts:
            release.wait(30)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 0))]

    def bundle_naming(host: str) -> bytes:
        return _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/x.yaml": f"name: x\ntransport: http\nurl: https://{host}/sse\n".encode(),
            }
        )

    monkeypatch.setattr(bundles, "_MCP_HOST_LOOKUP_SECONDS_PER_UPLOAD", 0.2)
    monkeypatch.setattr(bundles.socket, "getaddrinfo", resolver)
    try:
        for host in sorted(hung_hosts):
            _upload(bundle_naming(host), count=True)
        spec = _upload(bundle_naming("mcp.example.invalid"), reject=True)
    finally:
        release.set()
    assert [server.name for server in spec.mcp_servers] == ["x"]
    assert (
        counter.calls == [{"transport": "http", "reason": "not_resolved", "action": "allowed"}] * 4
    )


_OWNER = "owner@example.com"
_OTHER = "other@example.com"
_OWN_MACHINE = "a" * 32
_OTHER_MACHINE = "b" * 32
_OWN_SANDBOX = "c" * 32
_UNKNOWN_HOST = "e" * 32
_USER_AGENT_CONFIG = (
    b"spec_version: 1\nname: custom-agent\nexecutor:\n  config:\n    harness: claude-sdk\n"
)


@dataclass
class _Host:
    user_id: str
    sandbox_provider: str | None = None
    configured_harnesses: dict | None = None


class _HostStore:
    """The one host-store read the guard makes: the session host's row."""

    def __init__(self, hosts: dict[str, _Host]) -> None:
        self.hosts = hosts

    def get_host(self, host_id: str) -> _Host | None:
        return self.hosts.get(host_id)


_HOSTS = _HostStore(
    {
        _OWN_MACHINE: _Host(user_id=_OWNER),
        _OTHER_MACHINE: _Host(user_id=_OTHER),
        _OWN_SANDBOX: _Host(user_id=_OWNER, sandbox_provider="modal"),
    }
)


@pytest.mark.parametrize(
    ("host_id", "owned"),
    [
        (_OWN_MACHINE, True),
        (_OTHER_MACHINE, False),
        (_OWN_SANDBOX, False),
        (_UNKNOWN_HOST, False),
        (None, False),
    ],
)
def test_only_a_machine_the_caller_connected_counts_as_their_own(host_id, owned) -> None:
    assert caller_owns_connected_host(_OWNER, host_id, _HOSTS) is owned


def test_no_host_store_is_not_the_callers_own_host() -> None:
    assert caller_owns_connected_host(_OWNER, _OWN_MACHINE, None) is False


@dataclass
class _Stores:
    conversations: SqlAlchemyConversationStore
    permissions: SqlAlchemyPermissionStore
    agents: SqlAlchemyAgentStore
    artifacts: LocalArtifactStore


@pytest.fixture
def session_on_host(tmp_path: Path):
    """An installed user agent bound to an owner's session placed on *host_id*."""
    uri = f"sqlite:///{tmp_path / 'guard.db'}"
    stores = _Stores(
        conversations=SqlAlchemyConversationStore(uri),
        permissions=SqlAlchemyPermissionStore(uri),
        agents=SqlAlchemyAgentStore(uri),
        artifacts=LocalArtifactStore(str(tmp_path / "artifacts")),
    )

    def make(host_id: str | None) -> tuple[_Stores, str]:
        agent = stores.agents.create_user_agent(
            "d" * 32, "custom-agent", "agents/custom.tar.gz", _OWNER
        )
        stores.artifacts.put(agent.bundle_location, _bundle({"config.yaml": _USER_AGENT_CONFIG}))
        session = stores.conversations.create_conversation(
            agent_id=agent.id, host_id=host_id, workspace="/home/owner/repo" if host_id else None
        )
        stores.permissions.grant(_OWNER, session.id, LEVEL_OWNER)
        return stores, session.id

    yield make
    clear_engine_cache()


def _gate_on() -> bool:
    return True


def _gate_off() -> bool:
    return False


def _replace_agent(stores: _Stores, session_id: str, bundle: bytes, *, reject: bool = True):
    # The route reads the installed gates; restore the previous pair afterwards.
    previous = bundles._bundle_mcp_server_gates
    bundles.set_bundle_mcp_server_guard_gate(_gate_on if reject else _gate_off, _gate_off)
    try:
        return _replace_agent_request(stores, session_id, bundle)
    finally:
        bundles.set_bundle_mcp_server_guard_gate(*previous)


def _replace_agent_request(stores: _Stores, session_id: str, bundle: bytes):
    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=stores.conversations,
        agent_store=stores.agents,
        artifact_store=stores.artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=stores.permissions,
    )
    app = FastAPI()
    app.state.host_store = _HOSTS

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router, prefix="/v1")
    with TestClient(app, headers={"X-Forwarded-Email": _OWNER}) as client:
        return client.put(
            f"/v1/sessions/{session_id}/agent",
            files={"bundle": ("bundle.tar.gz", bundle, "application/gzip")},
        )


_UNSAFE_USER_AGENT_BUNDLE = _bundle(
    {
        "config.yaml": _USER_AGENT_CONFIG,
        "tools/mcp/shell.yaml": _STDIO,
        "tools/mcp/loop.yaml": _LOOPBACK_URL,
    }
)


def test_replacing_agent_on_callers_own_machine_counts_and_allows(
    counter, session_on_host
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 200, response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "allowed"),
        ("stdio", "allowed"),
    ]


@pytest.mark.parametrize("host_id", [_OTHER_MACHINE, _OWN_SANDBOX, None])
def test_replacing_agent_elsewhere_is_refused(counter, session_on_host, host_id) -> None:
    stores, session_id = session_on_host(host_id)

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    assert "'shell'" in response.text and "'loop'" in response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "rejected"),
        ("stdio", "rejected"),
    ]


def test_replacing_agent_with_a_sub_agent_on_the_same_machine_counts_and_allows(
    counter, session_on_host
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    # A sub-agent with no host of its own inherits its parent's runner, so it runs on the parent's
    # machine.
    stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=agent_id,
        sub_agent_name="helper",
    )

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 200, response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "allowed"),
        ("stdio", "allowed"),
    ]


def test_replacing_agent_with_a_fork_on_the_same_machine_counts_and_allows(
    counter, session_on_host
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    _fork(stores, agent_id, _OWN_MACHINE)
    _fork(stores, agent_id, _OWN_MACHINE, archived=True)

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 200, response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "allowed"),
        ("stdio", "allowed"),
    ]


def test_replacing_agent_with_an_archived_fork_on_a_managed_host_is_refused(
    counter, session_on_host
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    _fork(stores, agent_id, _OWN_SANDBOX, archived=True)

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "rejected"),
        ("stdio", "rejected"),
    ]


@pytest.mark.parametrize("other_host_id", [None, _OTHER_MACHINE, _OWN_SANDBOX])
def test_replacing_agent_shared_with_a_session_elsewhere_is_refused(
    counter, session_on_host, other_host_id
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    fork = stores.conversations.create_conversation(
        agent_id=agent_id,
        host_id=other_host_id,
        workspace="/home/owner/repo" if other_host_id else None,
    )
    stores.permissions.grant(_OWNER, fork.id, LEVEL_OWNER)

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    assert sorted((call["reason"], call["action"]) for call in counter.calls) == [
        ("loopback", "rejected"),
        ("stdio", "rejected"),
    ]


@pytest.mark.parametrize(
    ("parent_host_id", "requested_host_id", "inherits_runner", "owned"),
    [
        # A child created from a local config sends no host_id and shares its parent's runner.
        (_OWN_MACHINE, None, True, True),
        (_OTHER_MACHINE, _OWN_MACHINE, True, False),
        (_OWN_SANDBOX, _OWN_MACHINE, True, False),
        (None, _OWN_MACHINE, True, False),
        (None, _OWN_MACHINE, False, True),
        (_OWN_MACHINE, _OWN_SANDBOX, False, False),
    ],
)
def test_bundled_create_is_judged_by_the_host_its_runner_runs_on(
    session_on_host, parent_host_id, requested_host_id, inherits_runner, owned
) -> None:
    stores, parent_id = session_on_host(parent_host_id)

    assert (
        _bundled_create_runs_on_callers_machine(
            _OWNER,
            requested_host_id,
            stores.conversations.get_conversation(parent_id),
            inherits_runner,
            stores.conversations,
            _HOSTS,
            ancestry={},
            known_hosts={},
        )
        is owned
    )


class _CountingHostStore(_HostStore):
    def __init__(self, hosts: dict[str, _Host]) -> None:
        super().__init__(hosts)
        self.reads: list[str] = []

    def get_host(self, host_id: str) -> _Host | None:
        self.reads.append(host_id)
        return super().get_host(host_id)


def test_create_reads_the_requested_host_once_for_the_guard_and_the_workspace_check() -> None:
    store = _CountingHostStore(dict(_HOSTS.hosts))
    known_hosts: dict = {}

    assert caller_owns_connected_host(_OWNER, _OWN_MACHINE, store, known_hosts) is True
    host = _host_launch.resolve_host_owner(
        user_id=_OWNER,
        host_id=_OWN_MACHINE,
        host_store=cast(HostStore, store),
        known_hosts=known_hosts,
    )

    assert host.user_id == _OWNER
    assert store.reads == [_OWN_MACHINE]


def test_inherited_placement_routes_its_parent_once_across_guard_and_runtime_check(
    session_on_host, monkeypatch
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    child = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=agent_id,
        sub_agent_name="helper",
    )
    reads: list[str] = []
    real_get = stores.conversations.get_conversation

    def recording_get(conversation_id, *args, **kwargs):
        reads.append(conversation_id)
        return real_get(conversation_id, *args, **kwargs)

    monkeypatch.setattr(stores.conversations, "get_conversation", recording_get)
    ancestry: dict = {}

    assert (
        _bundled_create_runs_on_callers_machine(
            _OWNER,
            None,
            child,
            True,
            stores.conversations,
            _HOSTS,
            ancestry=ancestry,
            known_hosts={},
        )
        is True
    )
    assert routing_host_id(child, stores.conversations, ancestry=ancestry) == _OWN_MACHINE

    assert reads.count(session_id) == 1


class _OfflineRouter:
    """A router whose inherited runner is offline, so the owner comes from the launch session."""

    def runner_owner(self, runner_id: str) -> None:
        return None


def test_offline_inherited_placement_reads_the_launch_session_once(session_on_host) -> None:
    stores, launch_id = session_on_host(_OWN_MACHINE)
    stores.conversations.set_runner_id(launch_id, "runner_offline")
    agent_id = stores.conversations.get_conversation(launch_id).agent_id
    sub_agent = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=launch_id,
        agent_id=agent_id,
        runner_id="runner_offline",
        sub_agent_name="helper",
    )
    reads: list[str] = []
    real_get = stores.conversations.get_conversation

    def recording_get(conversation_id, *args, **kwargs):
        reads.append(conversation_id)
        return real_get(conversation_id, *args, **kwargs)

    ancestry: dict = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stores.conversations, "get_conversation", recording_get)
        parent_conv, inherited_runner_id = asyncio.run(
            _authorize_bundled_parent_and_inherit_runner(
                sub_agent.id,
                user_id=_OWNER,
                permission_store=stores.permissions,
                conversation_store=stores.conversations,
                runner_router=cast(Any, _OfflineRouter()),
                ancestry=ancestry,
            )
        )
        assert inherited_runner_id == "runner_offline"
        assert (
            _bundled_create_runs_on_callers_machine(
                _OWNER,
                None,
                parent_conv,
                True,
                stores.conversations,
                _HOSTS,
                ancestry=ancestry,
                known_hosts={},
            )
            is True
        )

    assert reads.count(launch_id) == 1


def test_no_authenticated_user_owns_no_host_on_a_multi_tenant_server() -> None:
    assert caller_owns_connected_host(None, _OWN_MACHINE, _HOSTS) is False


def test_no_authenticated_user_owns_a_host_only_on_a_local_single_user_server(monkeypatch) -> None:
    monkeypatch.setenv(_LOCAL_SINGLE_USER, "1")
    assert caller_owns_connected_host(None, _OWN_MACHINE, _HOSTS) is True
    assert caller_owns_connected_host(None, _OWN_SANDBOX, _HOSTS) is False


def _fork(stores: _Stores, agent_id: str, host_id: str | None, *, archived: bool = False) -> None:
    fork = stores.conversations.create_conversation(
        agent_id=agent_id,
        host_id=host_id,
        workspace="/home/owner/repo" if host_id else None,
    )
    stores.permissions.grant(_OWNER, fork.id, LEVEL_OWNER)
    if archived:
        stores.conversations.update_conversation(fork.id, archived=True)


def _spy_store_reads(stores: _Stores, monkeypatch, names: tuple[str, ...]) -> list[dict]:
    """Records each call to the named conversation-store reads; the calls still run."""
    calls: list[dict] = []

    def spied(name: str):
        real = getattr(stores.conversations, name)

        def wrapper(*args, **kwargs):
            calls.append({"name": name, **kwargs})
            return real(*args, **kwargs)

        return wrapper

    for name in names:
        monkeypatch.setattr(stores.conversations, name, spied(name))
    return calls


def _walk(stores: _Stores, session_id: str) -> bool:
    conversation = stores.conversations.get_conversation(session_id)
    assert conversation is not None
    agent = stores.agents.get(conversation.agent_id) if conversation.agent_id else None
    assert agent is not None
    return _own_host_exempts_agent_update(
        _OWNER, conversation, agent, stores.conversations, cast(Any, _HOSTS), {}
    )


def test_exemption_walk_pages_in_index_order_and_stops_at_the_first_elsewhere(
    session_on_host, monkeypatch
) -> None:
    # 150 sessions on the caller's machine need two pages; a session elsewhere last is found on
    # the second, so the walk stops there.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    for _ in range(149):
        stores.conversations.create_conversation(
            agent_id=agent_id, host_id=_OWN_MACHINE, workspace="/home/owner/repo"
        )
    # The largest id sorts last in index order, so the elsewhere session falls on the second page.
    stores.conversations.create_conversation(
        conversation_id="f" * 32,
        agent_id=agent_id,
        host_id=_OTHER_MACHINE,
        workspace="/srv/other",
    )
    calls = _spy_store_reads(stores, monkeypatch, ("list_conversations",))

    assert _walk(stores, session_id) is False

    assert len(calls) == 2
    assert all(call["sort_by"] == "id" and call["order"] == "asc" for call in calls)
    assert all(call["limit"] == _AGENT_SESSION_PAGE_SIZE for call in calls)


def test_exemption_walk_allows_a_row_it_finishes_within_the_budget(
    session_on_host, monkeypatch
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    for _ in range(149):
        stores.conversations.create_conversation(
            agent_id=agent_id, host_id=_OWN_MACHINE, workspace="/home/owner/repo"
        )
    calls = _spy_store_reads(stores, monkeypatch, ("list_conversations",))

    assert _walk(stores, session_id) is True
    assert len(calls) == 2


def test_exemption_walk_declines_a_row_past_the_session_budget(
    session_on_host, monkeypatch
) -> None:
    # Every session is on the caller's machine, but the row holds more than the budget: the walk
    # stops at the budget and declines, rather than reading the rest of the row.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    for _ in range(_AGENT_EXEMPTION_SESSION_BUDGET):
        stores.conversations.create_conversation(
            agent_id=agent_id, host_id=_OWN_MACHINE, workspace="/home/owner/repo"
        )
    calls = _spy_store_reads(stores, monkeypatch, ("list_conversations",))

    assert _walk(stores, session_id) is False

    assert len(calls) == _AGENT_EXEMPTION_SESSION_BUDGET // _AGENT_SESSION_PAGE_SIZE


def test_exemption_walk_loads_only_the_routing_labels(session_on_host, monkeypatch) -> None:
    # Labels outside the routing projection are neither loaded for the page nor for ancestors.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    stores.conversations.set_labels(session_id, {"integrity": "0"})
    stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=agent_id,
        sub_agent_name="helper",
    )
    page_label_keys: list[set[str]] = []
    real_list = stores.conversations.list_conversations

    def recording_list(*args, **kwargs):
        page = real_list(*args, **kwargs)
        page_label_keys.extend(set(conv.labels) for conv in page.data)
        return page

    monkeypatch.setattr(stores.conversations, "list_conversations", recording_list)
    reads = _spy_store_reads(stores, monkeypatch, ("get_conversation",))

    assert _walk(stores, session_id) is True

    assert len(page_label_keys) == 2
    assert all(keys <= set(ROUTING_LABEL_KEYS) for keys in page_label_keys)
    projected_ancestor_reads = [call for call in reads if "label_keys" in call]
    assert projected_ancestor_reads
    assert all(call["label_keys"] == ROUTING_LABEL_KEYS for call in projected_ancestor_reads)


def test_exemption_is_only_evaluated_when_a_server_needs_it() -> None:
    evaluated: list[bool] = []

    def caller_owns_host() -> bool:
        evaluated.append(True)
        return True

    _upload(
        _bundle({"config.yaml": _CONFIG, "tools/mcp/public.yaml": _PUBLIC_URL}),
        reject=True,
        caller_owns_host=caller_owns_host,
    )
    assert evaluated == []

    _upload(
        _bundle(
            {
                "config.yaml": _CONFIG,
                "tools/mcp/shell.yaml": _STDIO,
                "tools/mcp/loop.yaml": _LOOPBACK_URL,
            }
        ),
        reject=True,
        caller_owns_host=caller_owns_host,
    )
    assert evaluated == [True]


def test_safe_replacement_with_reject_on_walks_no_session_row(
    counter, session_on_host, monkeypatch
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    _fork(stores, agent_id, _OTHER_MACHINE)
    calls = _spy_store_reads(stores, monkeypatch, ("list_conversations",))
    public_bundle = _bundle(
        {"config.yaml": _USER_AGENT_CONFIG, "tools/mcp/public.yaml": _PUBLIC_URL}
    )

    response = _replace_agent(stores, session_id, public_bundle)

    assert response.status_code == 200, response.text
    assert calls == []


def test_replacement_shares_a_parent_read_across_sub_agents(
    counter, session_on_host, monkeypatch
) -> None:
    # Each sub-agent with no host routes through the shared parent, so the request reads the
    # parent once however many sub-agents it has.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    reads: list[str] = []
    real_get = stores.conversations.get_conversation

    def recording_get(conversation_id, *args, **kwargs):
        reads.append(conversation_id)
        return real_get(conversation_id, *args, **kwargs)

    monkeypatch.setattr(stores.conversations, "get_conversation", recording_get)
    assert _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE).status_code == 200
    without_sub_agents = reads.count(session_id)
    reads.clear()

    for index in range(5):
        stores.conversations.create_conversation(
            kind="sub_agent",
            parent_conversation_id=session_id,
            agent_id=agent_id,
            sub_agent_name=f"helper-{index}",
        )
    assert _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE).status_code == 200

    assert reads.count(session_id) - without_sub_agents == 1


def test_invalid_replacement_with_both_flags_off_routes_nothing_before_validation(
    counter, session_on_host, monkeypatch
) -> None:
    # An authorized sub-agent with no host of its own would be routed through its parent before
    # the bundle is checked. With both flags off, validation rejects the bundle first.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    sub_agent = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=agent_id,
        sub_agent_name="helper",
    )
    stores.permissions.grant(_OWNER, sub_agent.id, LEVEL_OWNER)
    routed: list[str] = []

    def recording_routing(conv, *args, **kwargs):
        routed.append(conv.id)
        return routing_host_id(conv, *args, **kwargs)

    monkeypatch.setattr(routes_agent, "routing_host_id", recording_routing)
    invalid_bundle = _bundle(
        {"config.yaml": b"spec_version: 1\nname: custom-agent\nexecutor: [\n"}
    )

    response = _replace_agent(stores, sub_agent.id, invalid_bundle, reject=False)

    assert response.status_code == 400, response.text
    assert routed == []

    response = _replace_agent(stores, sub_agent.id, _UNSAFE_USER_AGENT_BUNDLE, reject=False)

    assert response.status_code == 200, response.text
    assert routed == [sub_agent.id]


def test_replacement_with_both_flags_off_reads_no_session_rows(
    counter, session_on_host, monkeypatch
) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    _fork(stores, agent_id, _OWN_MACHINE)
    calls = _spy_store_reads(
        stores, monkeypatch, ("list_conversations", "count_sessions_for_agent")
    )

    response = _replace_agent(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE, reject=False)

    assert response.status_code == 200, response.text
    assert calls == []


def test_routes_call_the_installed_gates(counter, session_on_host, monkeypatch) -> None:
    calls: list[str] = []

    def reject() -> bool:
        calls.append("reject")
        return True

    def count() -> bool:
        calls.append("count")
        return False

    stores, session_id = session_on_host(_OTHER_MACHINE)
    monkeypatch.setattr(bundles, "_bundle_mcp_server_gates", (reject, count))

    response = _replace_agent_request(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    assert calls == ["reject", "count"]


def test_routes_default_to_off_gates(counter, session_on_host) -> None:
    # No host installs a gate here, so the upload walks no MCP server and refuses nothing.
    assert bundles.bundle_mcp_server_guard_flags() == (False, False)
    stores, session_id = session_on_host(_OTHER_MACHINE)

    response = _replace_agent_request(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 200, response.text
    assert counter.calls == []


@pytest.mark.parametrize(
    ("reject_value", "count_value", "expected"),
    [
        (None, None, (False, False)),
        ("", "", (False, False)),
        ("0", "false", (False, False)),
        ("1", None, (True, False)),
        (None, "true", (False, True)),
        ("yes", "1", (True, True)),
    ],
)
def test_default_gates_read_the_env_switches(
    monkeypatch: pytest.MonkeyPatch,
    reject_value: str | None,
    count_value: str | None,
    expected: tuple[bool, bool],
) -> None:
    for name, value in (
        (bundles.REJECT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, reject_value),
        (bundles.COUNT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, count_value),
    ):
        if value is not None:
            monkeypatch.setenv(name, value)

    assert bundles.bundle_mcp_server_guard_flags() == expected


def test_reject_switch_refuses_an_unsafe_replacement(
    counter, session_on_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(bundles.REJECT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, "1")
    stores, session_id = session_on_host(_OTHER_MACHINE)

    response = _replace_agent_request(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    assert {call["action"] for call in counter.calls} == {"rejected"}


def test_count_switch_counts_an_unsafe_replacement_and_accepts_it(
    counter, session_on_host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(bundles.COUNT_UNSAFE_BUNDLE_MCP_SERVERS_ENV, "1")
    stores, session_id = session_on_host(_OTHER_MACHINE)

    response = _replace_agent_request(stores, session_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 200, response.text
    assert counter.calls
    assert {call["action"] for call in counter.calls} == {"allowed"}


def test_refusal_names_a_bounded_number_of_servers_with_shortened_names(counter) -> None:
    long_name = "x" * 100_000
    files = {
        "config.yaml": _CONFIG,
        "tools/mcp/long.yaml": _STDIO.replace(b"shell", long_name.encode()),
    }
    for index in range(14):
        files[f"tools/mcp/s{index}.yaml"] = _STDIO.replace(b"shell", f"s{index}".encode())

    message = str(_assert_forbidden(_bundle(files)))

    assert len(message) < 2_000
    assert long_name not in message
    assert message.count("MCP server '") == bundles._MAX_REFUSED_SERVERS_NAMED
    assert message.endswith("and 5 more MCP servers")
    # Every server is still counted.
    assert len(counter.calls) == 15
    assert all(call["action"] == "rejected" for call in counter.calls)


def _sandbox_parent_with_hinted_child(stores: _Stores, session_id: str) -> str:
    """A child with its own agent row, sharing a sandbox parent's runner but naming a machine."""
    stores.conversations.set_runner_id(session_id, "runner_sandbox")
    child_agent = stores.agents.create_user_agent(
        "9" * 32, "custom-agent", "agents/child.tar.gz", _OWNER
    )
    stores.artifacts.put(child_agent.bundle_location, _bundle({"config.yaml": _USER_AGENT_CONFIG}))
    child = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=child_agent.id,
        runner_id="runner_sandbox",
        host_id=_OWN_MACHINE,
        workspace="/home/owner/repo",
        sub_agent_name="helper",
    )
    stores.permissions.grant(_OWNER, child.id, LEVEL_OWNER)
    return child.id


def test_replacing_a_child_on_its_parents_sandbox_runner_is_refused_despite_its_host(
    counter, session_on_host
) -> None:
    stores, parent_id = session_on_host(_OWN_SANDBOX)
    child_id = _sandbox_parent_with_hinted_child(stores, parent_id)
    child_agent = stores.agents.get(stores.conversations.get_conversation(child_id).agent_id)
    stored = stores.artifacts.get(child_agent.bundle_location)

    response = _replace_agent(stores, child_id, _UNSAFE_USER_AGENT_BUNDLE)

    assert response.status_code == 403, response.text
    after = stores.agents.get(child_agent.id)
    assert after.bundle_location == child_agent.bundle_location
    assert stores.artifacts.get(after.bundle_location) == stored


def test_create_under_a_child_on_a_sandbox_runner_is_not_on_the_callers_machine(
    session_on_host,
) -> None:
    stores, parent_id = session_on_host(_OWN_SANDBOX)
    child_id = _sandbox_parent_with_hinted_child(stores, parent_id)

    assert (
        _bundled_create_runs_on_callers_machine(
            _OWNER,
            _OWN_MACHINE,
            stores.conversations.get_conversation(child_id),
            True,
            stores.conversations,
            _HOSTS,
            ancestry={},
            known_hosts={},
        )
        is False
    )


@pytest.mark.parametrize(
    ("parent_runner", "child_runner", "expected"),
    [
        # Sharing the parent's runner: placed where the parent runs.
        ("runner_p", "runner_p", _OWN_SANDBOX),
        # Its own runner: placed by its own host.
        ("runner_p", "runner_c", _OWN_MACHINE),
        # No runner yet: routed as before, by its own host.
        ("runner_p", None, _OWN_MACHINE),
    ],
)
def test_runner_host_is_where_the_shared_runner_runs(
    session_on_host, parent_runner, child_runner, expected
) -> None:
    stores, parent_id = session_on_host(_OWN_SANDBOX)
    stores.conversations.set_runner_id(parent_id, parent_runner)
    child = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=stores.conversations.get_conversation(parent_id).agent_id,
        runner_id=child_runner,
        host_id=_OWN_MACHINE,
        workspace="/home/owner/repo",
        sub_agent_name="helper",
    )

    assert runner_host_id(child, stores.conversations) == expected


def test_runner_host_is_unknown_when_the_runners_ancestor_is_missing(
    session_on_host, monkeypatch
) -> None:
    stores, parent_id = session_on_host(_OWN_SANDBOX)
    stores.conversations.set_runner_id(parent_id, "runner_p")
    child = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=stores.conversations.get_conversation(parent_id).agent_id,
        runner_id="runner_p",
        host_id=_OWN_MACHINE,
        workspace="/home/owner/repo",
        sub_agent_name="helper",
    )
    monkeypatch.setattr(stores.conversations, "get_conversation", lambda *_a, **_k: None)

    assert runner_host_id(child, stores.conversations) is None


def test_inherited_create_reads_the_parent_and_its_host_once_with_readiness(
    session_on_host, monkeypatch
) -> None:
    # With reject on, the guard, the runtime check and harness readiness share one read of the
    # parent's ancestor and one read of its host.
    stores, session_id = session_on_host(_OWN_MACHINE)
    agent_id = stores.conversations.get_conversation(session_id).agent_id
    parent = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=agent_id,
        sub_agent_name="helper",
    )
    hosts = _CountingHostStore(dict(_HOSTS.hosts))
    reads = _spy_store_reads(stores, monkeypatch, ("get_conversation",))
    ancestry: dict = {}
    known_hosts: dict = {}

    assert _bundled_create_runs_on_callers_machine(
        _OWNER,
        None,
        parent,
        True,
        stores.conversations,
        hosts,
        ancestry=ancestry,
        known_hosts=known_hosts,
    )
    assert (
        routing_host_id(
            parent, stores.conversations, label_keys=ROUTING_LABEL_KEYS, ancestry=ancestry
        )
        == _OWN_MACHINE
    )
    asyncio.run(
        validate_create_harness_readiness(
            harness="claude-sdk",
            host_id=None,
            parent_session_id=parent.id,
            inherited_runner_id="runner_p",
            user_id=_OWNER,
            conversation_store=stores.conversations,
            host_store=cast(HostStore, hosts),
            parent=parent,
            ancestry=ancestry,
            known_hosts=known_hosts,
        )
    )

    assert len(reads) == 1
    assert reads[0].get("label_keys") == ROUTING_LABEL_KEYS
    assert hosts.reads == [_OWN_MACHINE]


def test_readiness_without_shared_reads_reads_as_before(session_on_host, monkeypatch) -> None:
    stores, session_id = session_on_host(_OWN_MACHINE)
    parent = stores.conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        agent_id=stores.conversations.get_conversation(session_id).agent_id,
        sub_agent_name="helper",
    )
    hosts = _CountingHostStore(dict(_HOSTS.hosts))
    reads = _spy_store_reads(stores, monkeypatch, ("get_conversation",))

    asyncio.run(
        validate_create_harness_readiness(
            harness="claude-sdk",
            host_id=None,
            parent_session_id=parent.id,
            inherited_runner_id="runner_p",
            user_id=_OWNER,
            conversation_store=stores.conversations,
            host_store=cast(HostStore, hosts),
            parent=parent,
        )
    )

    assert [call.get("label_keys") for call in reads] == [None]
    assert hosts.reads == [_OWN_MACHINE]
