"""Local Ollama detection adopts only a listener owned by the user (or root/the Ollama account)."""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from omnigent.host.connect import _RUNNER_ENV_ALLOWLIST
from omnigent.llms.adapters.openai import _http_client
from omnigent.onboarding import ambient

# A literal, not the module constant, so the fixture also loads against the pre-fix module.
_CHECK_ENV = "OMNIGENT_OLLAMA_LISTENER_CHECK"
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/net/tcp")


@pytest.fixture(autouse=True)
def _fresh_verdict_state(monkeypatch: pytest.MonkeyPatch) -> None:
    # Per-process state must not leak between tests: a remembered foreign
    # verdict would change the next test's outcome.
    monkeypatch.setattr(ambient, "_foreign_listener_seen_at", None)


@pytest.fixture
def local_listener(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """Listen on an ephemeral loopback port and point the Ollama probe at it."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    monkeypatch.setattr(ambient, "_OLLAMA_HOST", "127.0.0.1")
    monkeypatch.setattr(ambient, "_OLLAMA_PORT", port)
    monkeypatch.delenv(_CHECK_ENV, raising=False)
    try:
        yield port
    finally:
        server.close()


def _ollama_detected() -> bool:
    return any(detection.name == "ollama" for detection in ambient.detect_providers())


@linux_only
def test_listener_owned_by_another_account_is_not_adopted(
    local_listener: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The listener's real owner (this process) is treated as another account.
    monkeypatch.setattr(
        ambient, "_trusted_listener_uids", lambda: frozenset({os.geteuid() + 1}), raising=False
    )

    assert not _ollama_detected()


@linux_only
def test_listener_owned_by_the_user_is_adopted(local_listener: int) -> None:
    assert _ollama_detected()
    ollama = next(
        detection for detection in ambient.detect_providers() if detection.name == "ollama"
    )
    assert ollama.source == ambient._OLLAMA_URL == "http://127.0.0.1:11434"


@linux_only
def test_off_mode_adopts_any_listener(
    local_listener: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({os.geteuid() + 1}))
    monkeypatch.setenv(_CHECK_ENV, "off")

    assert _ollama_detected()


@pytest.mark.parametrize("listing", [None, []], ids=["unreadable", "empty"])
@pytest.mark.parametrize(
    ("mode", "detected"), [(None, False), ("strict", False), ("typo", False), ("foreign", True)]
)
def test_unverified_owner_is_not_adopted_by_default(
    local_listener: int,
    monkeypatch: pytest.MonkeyPatch,
    listing: list[int] | None,
    mode: str | None,
    detected: bool,
) -> None:
    # Windows, an unreadable table, or an empty listing: no owner can be verified.
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: listing)
    if mode is not None:
        monkeypatch.setenv(_CHECK_ENV, mode)

    assert _ollama_detected() is detected


def test_lsof_listing_without_root_is_unknown_not_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without root, lsof shows only the user's own sockets, so a listing that
    # contains only the user's uid proves nothing about hidden accounts.
    own_uid = os.geteuid()
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: [own_uid])
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({own_uid, 0}))
    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset())
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: False)

    assert ambient._ollama_listener_owner() == "unknown"


def test_complete_listing_of_trusted_owners_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    own_uid = os.geteuid()
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: [own_uid])
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({own_uid, 0}))
    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset())
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: True)

    assert ambient._ollama_listener_owner() == "trusted"


def test_foreign_uid_in_partial_lsof_listing_is_still_foreign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A partial listing is still evidence: any visible foreign listener rejects the probe.
    own_uid = os.geteuid()
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: [own_uid, own_uid + 1])
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({own_uid, 0}))
    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset())
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: False)
    # A real other account has a passwd entry; without this the fake uid would
    # look like a container's.
    monkeypatch.setattr(ambient, "_has_passwd_entry", lambda uid: True)

    assert ambient._ollama_listener_owner() == "foreign"


def test_non_linux_listing_completeness_requires_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    assert not ambient._listing_shows_all_accounts()

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert ambient._listing_shows_all_accounts()


def test_probe_is_pinned_to_ipv4_loopback_and_ignores_ipv6_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another account on [::1]:port must not be reached through ``localhost``.
    try:
        ipv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        ipv6.bind(("::1", 0))
    except OSError:
        pytest.skip("no IPv6 loopback available")
    ipv6.listen()
    port = ipv6.getsockname()[1]
    monkeypatch.setattr(ambient, "_OLLAMA_PORT", port)
    monkeypatch.delenv(_CHECK_ENV, raising=False)
    try:
        assert ambient._OLLAMA_HOST == "127.0.0.1"
        assert not ambient._ollama_reachable()
    finally:
        ipv6.close()


def test_no_listener_is_not_adopted(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setattr(ambient, "_OLLAMA_HOST", "127.0.0.1")
    monkeypatch.setattr(ambient, "_OLLAMA_PORT", port)

    assert not ambient._ollama_reachable()


def test_overflow_uid_inside_user_namespace_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: [65534])
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({1000, 0}))
    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset({65534}))
    assert ambient._ollama_listener_owner() == "unknown"

    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset())
    assert ambient._ollama_listener_owner() == "foreign"


def _proc_v4(address: str, port: int) -> str:
    word = struct.unpack("=I", socket.inet_aton(address))[0]
    return f"{word:08X}:{port:04X}"


def _proc_v6(address: str, port: int) -> str:
    raw = socket.inet_pton(socket.AF_INET6, address)
    words = struct.unpack("=4I", raw)
    return "".join(f"{word:08X}" for word in words) + f":{port:04X}"


def _proc_row(local: str, state: str, uid: int) -> str:
    return (
        f"   0: {local} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000"
        f" {uid:>5} 0 1 1 0 100 0 0 10 0"
    )


_PROC_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode"
)


def test_proc_net_parser_counts_only_127_0_0_1_reachable_listeners(tmp_path: Path) -> None:
    port = 11434
    (tmp_path / "tcp").write_text(
        "\n".join(
            [
                _PROC_HEADER,
                _proc_row(_proc_v4("127.0.0.1", port), "0A", 1001),
                _proc_row(_proc_v4("0.0.0.0", port), "0A", 1002),
                _proc_row(_proc_v4("127.0.0.2", port), "0A", 1003),
                _proc_row(_proc_v4("10.0.0.5", port), "0A", 1004),
                _proc_row(_proc_v4("127.0.0.1", port + 1), "0A", 1005),
                _proc_row(_proc_v4("127.0.0.1", port), "01", 1006),
            ]
        )
    )
    (tmp_path / "tcp6").write_text(
        "\n".join(
            [
                _PROC_HEADER,
                _proc_row(_proc_v6("::1", port), "0A", 1007),
                _proc_row(_proc_v6("::", port), "0A", 1008),
                _proc_row(_proc_v6("::ffff:127.0.0.1", port), "0A", 1009),
                _proc_row(_proc_v6("fe80::1", port), "0A", 1010),
            ]
        )
    )

    # The probe connects to 127.0.0.1 only, so the ::1 listener (1007) is not counted.
    assert sorted(ambient._proc_net_listener_uids(port, proc_net_dir=tmp_path)) == [
        1001,
        1002,
        1008,
        1009,
    ]


def test_proc_net_parser_reports_unreadable_tables(tmp_path: Path) -> None:
    assert ambient._proc_net_listener_uids(11434, proc_net_dir=tmp_path / "missing") is None


def test_lsof_parser_counts_only_127_0_0_1_reachable_listeners() -> None:
    output = "\n".join(
        [
            "p100",
            "u501",
            "f5",
            "n127.0.0.1:11434",
            "p200",
            "u502",
            "f7",
            "n*:11434",
            "p300",
            "u503",
            "f3",
            "n[::1]:11434",
            "p400",
            "u504",
            "f4",
            "n192.168.1.2:11434",
            "p500",
            "u505",
            "f9",
            "n127.0.0.1:11435",
        ]
    )

    assert ambient._parse_lsof_listener_uids(output, 11434) == [501, 502]


def test_mode_switch_reaches_spawned_runners() -> None:
    assert ambient.OLLAMA_LISTENER_CHECK_ENV in _RUNNER_ENV_ALLOWLIST


def test_loopback_base_url_bypasses_http_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ok(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/models"
    dead_proxy = socket.socket()
    dead_proxy.bind(("127.0.0.1", 0))
    proxy_url = f"http://127.0.0.1:{dead_proxy.getsockname()[1]}"
    dead_proxy.close()  # nothing listens here, so any request routed through it fails
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, proxy_url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "localhost")

    async def _get(client_factory: Callable[[], httpx.AsyncClient]) -> int:
        async with client_factory() as client:
            return (await client.get(url)).status_code

    try:
        # Control: a plain client does go through the proxy, so the test can fail.
        with pytest.raises(httpx.TransportError):
            asyncio.run(_get(lambda: httpx.AsyncClient(timeout=5)))
        assert asyncio.run(_get(lambda: _http_client(url, 5))) == 200
    finally:
        server.shutdown()
        server.server_close()


def test_non_loopback_base_url_keeps_environment_proxies() -> None:
    client = _http_client("https://api.example.com/v1", 5)
    assert all(pattern.pattern != "all://api.example.com" for pattern in client._mounts)


# ---- Lookup skip and per-process cache ----


def test_strict_non_root_skips_the_owner_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: False)
    monkeypatch.setattr(
        ambient, "_listener_uids", lambda port: calls.append(port) or [os.geteuid()]
    )
    monkeypatch.delenv(_CHECK_ENV, raising=False)

    assert ambient._ollama_owner_for_adoption() == "unknown"
    assert calls == []


def test_foreign_mode_skips_the_owner_lookup_when_listing_is_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-root lsof shows only this account's sockets, so its listing can't change the verdict.
    calls: list[int] = []
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: False)
    monkeypatch.setattr(
        ambient, "_listener_uids", lambda port: calls.append(port) or [os.geteuid()]
    )
    monkeypatch.setenv(_CHECK_ENV, "foreign")

    assert ambient._ollama_owner_for_adoption() == "unknown"
    assert calls == []


def test_foreign_verdict_is_cached_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    verdicts = iter(["foreign", "trusted"])
    calls: list[int] = []

    def _owner() -> str:
        calls.append(1)
        return next(verdicts)

    now = [1000.0]
    monkeypatch.setattr(ambient.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ambient, "_ollama_listener_owner", _owner)
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: True)

    assert ambient._ollama_owner_for_adoption() == "foreign"
    now[0] += ambient._FOREIGN_VERDICT_TTL_S - 1
    assert ambient._ollama_owner_for_adoption() == "foreign"
    assert len(calls) == 1
    # Once the other account's listener is gone, a long-running process sees the user's own.
    now[0] += 2
    assert ambient._ollama_owner_for_adoption() == "trusted"
    assert len(calls) == 2


def test_trusted_verdict_is_reread_so_a_replacement_listener_is_not_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdicts = iter(["trusted", "foreign"])
    monkeypatch.setattr(ambient, "_ollama_listener_owner", lambda: next(verdicts))
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: True)

    assert ambient._ollama_owner_for_adoption() == "trusted"
    assert ambient._ollama_owner_for_adoption() == "foreign"


# ---- Host-network containers: trusted only under the explicit foreign opt-in ----


def _passwdless_listener(monkeypatch: pytest.MonkeyPatch, tmp_path, uid: int, subuid: str) -> None:
    # The listener must not be the test process's own uid, which is always trusted. Moving
    # to the next uid keeps it inside the same subordinate range, or outside every range.
    listener_uid = uid if uid != os.geteuid() else uid + 1
    monkeypatch.setattr(ambient, "_listener_uids", lambda port: [listener_uid])
    monkeypatch.setattr(ambient, "_trusted_listener_uids", lambda: frozenset({os.geteuid(), 0}))
    monkeypatch.setattr(ambient, "_unmapped_listener_uids", lambda: frozenset())
    monkeypatch.setattr(ambient, "_listing_shows_all_accounts", lambda: True)
    monkeypatch.setattr(ambient, "_has_passwd_entry", lambda u: False)
    subuid_file = tmp_path / "subuid"
    subuid_file.write_text(subuid)
    monkeypatch.setattr(ambient, "_SUBUID_PATH", subuid_file)
    monkeypatch.delenv(_CHECK_ENV, raising=False)


def test_uid_in_another_accounts_subuid_range_is_foreign_under_strict_and_trusted_under_foreign(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Another account's rootless user namespace on the host network shows a uid
    # from that account's subordinate range, which has no passwd entry.
    _passwdless_listener(
        monkeypatch, tmp_path, 200042, f"{os.geteuid()}:100000:65536\nmallory:200000:65536\n"
    )

    assert ambient._ollama_listener_owner() == "foreign"
    monkeypatch.setattr(ambient, "_ollama_connects", lambda: True)
    assert not ambient._ollama_reachable()

    monkeypatch.setenv(_CHECK_ENV, "foreign")
    assert ambient._ollama_listener_owner() == "trusted"


@pytest.mark.parametrize(
    ("uid", "subuid"),
    [
        # Rootless Podman --network=host with a non-root container user: the user's own range.
        (100042, f"{os.geteuid()}:100000:65536\nmallory:200000:65536\n"),
        # Rootful docker --user 1001, or a DynamicUser unit without nss-systemd: no range.
        (1001, "mallory:200000:65536\n"),
        # No /etc/subuid entries at all.
        (4242, ""),
    ],
)
def test_passwdless_uid_outside_other_accounts_ranges_is_unknown_and_offered(
    monkeypatch: pytest.MonkeyPatch, tmp_path, uid: int, subuid: str
) -> None:
    _passwdless_listener(monkeypatch, tmp_path, uid, subuid)

    assert ambient._ollama_listener_owner() == "unknown"


def test_subuid_ranges_skip_the_current_user_and_malformed_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    subuid_file = tmp_path / "subuid"
    subuid_file.write_text(
        f"{os.geteuid()}:100000:65536\nbroken line\nmallory:x:1\nmallory:200000:65536\n"
    )
    monkeypatch.setattr(ambient, "_SUBUID_PATH", subuid_file)

    assert ambient._other_accounts_subuid_ranges() == [(200000, 65536)]
