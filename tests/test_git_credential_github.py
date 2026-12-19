"""Tests for the sandbox-side GitHub credential helper + host git setup."""

from __future__ import annotations

import io
import sys
import threading
from collections.abc import Callable

import httpx
import pytest
import yaml

import omnigent.git_credential_github as h
from omnigent.host.identity import HOST_TOKEN_ENV_VAR


@pytest.fixture(autouse=True)
def _force_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    # The broker host integrations are sandbox-only; default every test to the
    # in-sandbox path. The not-in-sandbox no-op test clears IS_SANDBOX explicitly.
    monkeypatch.setenv("IS_SANDBOX", "1")
    # What the process learned about the server's GitHub host is per test.
    monkeypatch.setattr(h, "_discovered_hosts", {})
    monkeypatch.setattr(h, "_broker_hosts", {})


def test_get_prints_credentials_for_github(monkeypatch: pytest.MonkeyPatch) -> None:
    cred = {"connected": True, "username": "x-access-token", "token": "T"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    monkeypatch.setattr(sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    rc = h.main(["--server", "http://s", "--host-id", "hid", "--host-token", "tok", "get"])
    assert rc == 0
    assert "username=x-access-token" in out.getvalue()
    assert "password=T" in out.getvalue()


def test_get_declines_for_non_github_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("protocol=https\nhost=gitlab.com\n\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    rc = h.main(["--server", "http://s", "--host-id", "hid", "--host-token", "tok", "get"])
    assert rc == 0 and out.getvalue() == ""  # declined → git falls through


def test_get_fails_closed_on_missing_host_or_non_https(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fail closed: an empty/missing host or a non-https protocol must decline
    # (no output) so the brokered token never leaks to an unintended host.
    for stdin in ("protocol=https\n\n", "protocol=http\nhost=github.com\n\n", "\n"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        rc = h.main(["--server", "http://s", "--host-id", "h", "--host-token", "t", "get"])
        assert rc == 0 and out.getvalue() == ""


def test_store_and_erase_are_noops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    for op in ("store", "erase"):
        assert h.main(["--server", "http://s", "--host-id", "h", "--host-token", "t", op]) == 0


def test_configure_host_git_resets_then_adds_broker_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    cred = {"connected": True, "owner": "alice@example.com", "login": "octo"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    h.configure_host_git("http://srv", "host1")

    # The github.com helper chain is reset (empty value) BEFORE the broker helper
    # is --add'ed, so a wider-scope $GIT_TOKEN helper cannot shadow the broker.
    key = "credential.https://github.com.helper"
    reset_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--replace-all", key] and c[-1] == ""
    )
    add_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1]
    )
    assert reset_idx < add_idx
    # Commit identity attributed to the connected owner.
    flat = [" ".join(c) for c in calls]
    assert any("user.email alice@example.com" in c for c in flat)
    assert any("user.name octo" in c for c in flat)


def test_configure_host_git_noop_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    h.configure_host_git("http://srv", "host1")
    assert calls == []  # no token → nothing configured


def test_configure_host_git_clears_stale_broker_when_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scoping: a confirmed not-connected owner (shared-$GIT_TOKEN / local model)
    # must NOT install the broker. It must also CLEAR any stale broker a prior
    # (inconclusive) clone probe installed — otherwise the reset it left strands
    # in-session git behind a declining broker. So the one and only write is the
    # unset that restores the ambient/shared helper; no --add, no identity.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    assert calls == [["git", "config", "--global", "--unset-all", key]]
    flat = [" ".join(c) for c in calls]
    assert not any("--add" in c for c in flat)
    assert not any("user.email" in c for c in flat)


def test_credential_url_targets_the_generic_provider_path() -> None:
    # The helper hits the provider-generic broker with provider=github.
    assert h._credential_url("http://s", "hid") == "http://s/v1/hosts/hid/credentials/github"
    assert h._credential_url("http://s/", "hid") == "http://s/v1/hosts/hid/credentials/github"


def test_fetch_sends_launch_token_as_header_not_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the real request construction (the other tests stub _fetch): the
    # launch token must ride the header so it can't land in server access logs.
    seen: dict = {}

    class _Resp:
        status_code = 200

        def json(self) -> dict:
            return {"connected": True, "token": "T", "username": "x-access-token"}

    def fake_get(url: str, headers: dict, timeout: float, params: None) -> _Resp:
        seen["url"], seen["headers"] = url, headers
        return _Resp()

    monkeypatch.setattr(h.httpx, "get", fake_get)
    data = h._fetch("http://s", "hid", "launch-tok")
    assert data is not None and data["token"] == "T"
    assert seen["url"] == "http://s/v1/hosts/hid/credentials/github"
    assert seen["headers"][h.MANAGED_HOST_TOKEN_HEADER] == "launch-tok"
    assert "launch-tok" not in seen["url"]


def test_configure_clone_credentials_wires_broker_when_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": True, "owner": "a@b.com"})
    assert h.configure_clone_credentials("http://srv", "host1") is True
    key = "credential.https://github.com.helper"
    reset_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--replace-all", key] and c[-1] == ""
    )
    add_idx = next(
        i
        for i, c in enumerate(calls)
        if c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1]
    )
    assert reset_idx < add_idx


def test_configure_clone_credentials_noop_when_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not connected → leave the ambient (image GIT_TOKEN) helper intact; no git config.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []


def test_configure_clone_credentials_noop_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []


def test_configure_clone_credentials_fails_closed_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A transient probe failure (``_fetch`` -> None) is indistinguishable from
    # "not linked", so fail closed: install the broker anyway rather than let the
    # clone silently fall back to the shared $GIT_TOKEN identity for what may be a
    # linked owner. Only a *successful* ``connected: false`` keeps the fallback.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: None)
    assert h.configure_clone_credentials("http://srv", "host1") is True
    key = "credential.https://github.com.helper"
    assert any(
        c[:5] == ["git", "config", "--global", "--add", key] and "host1" in c[-1] for c in calls
    )


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, '{"detail":"unknown credential provider"}', {"connected": False}),
        (404, '{"detail":"Not Found"}', None),
        (404, "<html>Not Found</html>", None),
        (404, "", None),
        (404, "[]", None),
        (404, '"unknown credential provider"', None),
        (401, '{"detail":"unknown credential provider"}', None),
        (503, '{"detail":"unknown credential provider"}', None),
        (200, '{"connected":true,"token":"T"}', {"connected": True, "token": "T"}),
        (200, '{"connected":false}', {"connected": False}),
        (200, "[]", None),
        (200, "invalid JSON", None),
    ],
)
def test_fetch_classifies_provider_response(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, expected: dict | None
) -> None:
    response = httpx.Response(status, content=body)
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    assert h._fetch("http://s", "hid", "tok") == expected


@pytest.mark.parametrize("configure", [h.configure_clone_credentials, h.configure_host_git])
def test_unknown_404_keeps_broker_authoritative(
    monkeypatch: pytest.MonkeyPatch, configure: Callable[[str, str], object]
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GIT_TOKEN", "shared-test-token")
    response = httpx.Response(404, json={"detail": "Not Found"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(h, "_git_config", lambda *args: calls.append(args))

    configure("http://srv", "host1")

    key = "credential.https://github.com.helper"
    assert len(calls) == 2
    assert calls[0] == ("--replace-all", key, "")
    assert calls[1][:2] == ("--add", key)
    assert "omnigent.git_credential_github" in calls[1][2]


def test_configure_clone_credentials_keeps_shared_helper_on_provider_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    response = httpx.Response(404, json={"detail": "unknown credential provider"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    assert h.configure_clone_credentials("http://srv", "host1") is False
    assert calls == []  # ambient/shared helper chain untouched


def test_configure_host_git_clears_stale_broker_on_provider_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    response = httpx.Response(404, json={"detail": "unknown credential provider"})
    monkeypatch.setattr(h.httpx, "get", lambda *a, **k: response)
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    assert calls == [["git", "config", "--global", "--unset-all", key]]


def test_configure_host_gh_writes_hosts_yml(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # A connected owner: gh's hosts.yml is materialized with the brokered token
    # and the owner's login, 0600, so `gh api` authenticates as them.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setattr(
        h,
        "_fetch",
        lambda *a, **k: {"connected": True, "token": "gho_user", "login": "octo"},
    )
    assert h.configure_host_gh("http://srv", "host1") is True
    hosts_path = tmp_path / "gh" / "hosts.yml"
    written = yaml.safe_load(hosts_path.read_text())
    assert written["github.com"] == {
        "oauth_token": "gho_user",
        "user": "octo",
        "git_protocol": "https",
    }
    # The credential file is owner-only (0600) — never a world-readable window.
    assert (hosts_path.stat().st_mode & 0o777) == 0o600


def test_configure_host_gh_preserves_other_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Merge, don't truncate: an existing GitHub Enterprise entry (or a second
    # account) must survive — hosts.yml is a multi-host map, and the host's
    # GH_CONFIG_DIR can resolve to the developer's real ~/.config/gh.
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "hosts.yml").write_text(
        "github.mycompany.com:\n    oauth_token: enterprise-tok\n    user: alice\n"
    )
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(gh_dir))
    monkeypatch.setattr(
        h, "_fetch", lambda *a, **k: {"connected": True, "token": "gho_user", "login": "octo"}
    )
    assert h.configure_host_gh("http://srv", "host1") is True
    written = yaml.safe_load((gh_dir / "hosts.yml").read_text())
    # The enterprise host survives; github.com is added.
    assert written["github.mycompany.com"]["oauth_token"] == "enterprise-tok"
    assert written["github.com"]["oauth_token"] == "gho_user"


def test_configure_host_gh_noop_when_not_connected(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Not linked → leave any ambient gh auth untouched; write nothing.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": False})
    assert h.configure_host_gh("http://srv", "host1") is False
    assert not (tmp_path / "gh" / "hosts.yml").exists()


def test_configure_host_gh_noop_without_token(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    assert h.configure_host_gh("http://srv", "host1") is False
    assert not (tmp_path / "gh" / "hosts.yml").exists()


def test_begin_host_github_setup_configures_git_and_gh_from_one_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Host startup waits on the broker before it can dial, so git and gh share
    # one request, and nothing is written until the caller finishes the setup.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    git_calls: list[list[str]] = []
    apply_threads: set[threading.Thread] = set()

    def record_git(args: list[str], **_kwargs: object) -> None:
        git_calls.append(args)
        apply_threads.add(threading.current_thread())

    monkeypatch.setattr(h.subprocess, "run", record_git)
    fetches: list[tuple[object, ...]] = []
    released = threading.Event()
    fetch_threads: list[threading.Thread] = []
    fetching = threading.Event()

    def fetch(*args: object) -> dict[str, object]:
        fetches.append(args)
        fetch_threads.append(threading.current_thread())
        fetching.set()
        assert released.wait(timeout=10)
        return {"connected": True, "token": "gho_user", "login": "octo", "owner": "a@example.com"}

    monkeypatch.setattr(h, "_fetch", fetch)

    finish = h.begin_host_github_setup("http://srv", "host1")
    # The caller gets control back while the broker has not answered yet.
    assert git_calls == []
    assert fetching.wait(timeout=10)
    released.set()
    fetch_threads[0].join(timeout=10)
    # A finished fetch still writes nothing: only finish() applies it, on its caller's thread.
    assert git_calls == []
    assert not (tmp_path / "gh" / "hosts.yml").exists()
    finish()

    assert fetches == [("http://srv", "host1", "launch-tok")]
    assert apply_threads == {threading.current_thread()}
    assert any("user.name octo" in " ".join(call) for call in git_calls)
    written = yaml.safe_load((tmp_path / "gh" / "hosts.yml").read_text())
    assert written["github.com"]["oauth_token"] == "gho_user"


def test_begin_host_github_setup_raises_a_fetch_crash_when_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An unexpected failure on the fetch thread must still reach host startup's
    # crash reporting rather than vanish with the thread.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")

    def fetch(*_args: object) -> dict[str, object]:
        raise RuntimeError("fetch exploded")

    monkeypatch.setattr(h, "_fetch", fetch)
    finish = h.begin_host_github_setup("http://srv", "host1")
    with pytest.raises(RuntimeError, match="fetch exploded"):
        finish()


def test_host_integrations_are_noops_outside_sandbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # NOT in a managed sandbox → every auto-apply is a complete no-op even for a
    # connected owner, so a local `omnigent host` never touches the developer's
    # real ~/.gitconfig or ~/.config/gh.
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    calls: list[object] = []
    monkeypatch.setattr(h.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(
        h, "_fetch", lambda *a, **k: {"connected": True, "token": "t", "login": "o"}
    )
    h.configure_host_git("http://srv", "host1")
    assert h.configure_host_gh("http://srv", "host1") is False
    h.begin_host_github_setup("http://srv", "host1")()
    assert h.start_host_gh_refresh("http://srv", "host1") is None
    assert calls == []  # no git config writes
    assert not (tmp_path / "gh" / "hosts.yml").exists()  # no hosts.yml write


def test_gh_refresh_interval_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(h._GH_REFRESH_INTERVAL_ENV_VAR, raising=False)
    assert h._gh_refresh_interval_s() == h._GH_REFRESH_DEFAULT_S
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "60")
    assert h._gh_refresh_interval_s() == 60
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "garbage")
    assert h._gh_refresh_interval_s() == h._GH_REFRESH_DEFAULT_S


def test_start_host_gh_refresh_disabled_when_nonpositive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-positive interval disables the refresher (returns no thread).
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "0")
    assert h.start_host_gh_refresh("http://srv", "host1") is None


def test_start_host_gh_refresh_rewrites_hosts_on_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The daemon loop re-materializes hosts.yml each tick. Drive exactly one
    # refresh, then park the (daemon) thread harmlessly on a never-set event so
    # the loop neither spins nor raises.
    import threading as _threading

    calls: list[tuple[str, str]] = []
    refreshed = _threading.Event()
    parked = _threading.Event()
    monkeypatch.setenv(h._GH_REFRESH_INTERVAL_ENV_VAR, "1")

    def _record(server: str, host_id: str) -> bool:
        calls.append((server, host_id))
        refreshed.set()
        return True

    monkeypatch.setattr(h, "configure_host_gh", _record)

    ticks = {"n": 0}

    def fake_sleep(_secs: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= 2:  # after one refresh, park forever (daemon → harmless)
            parked.wait()

    monkeypatch.setattr(h.time, "sleep", fake_sleep)
    t = h.start_host_gh_refresh("http://srv", "host1")
    assert t is not None
    assert refreshed.wait(timeout=5), "refresher never re-materialized hosts.yml"
    assert calls == [("http://srv", "host1")]


# ── GitHub Enterprise Server host ───────────────────────────────


def test_get_vends_only_for_the_configured_enterprise_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cred = {"connected": True, "username": "x-access-token", "token": "T"}
    cred["host"] = "ghe.example.com"
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    argv = ["--server", "http://s", "--host-id", "hid", "--host-token", "tok"]
    argv += ["--github-host", "ghe.example.com", "get"]
    for host, vends in (("ghe.example.com", True), ("github.com", False)):
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"protocol=https\nhost={host}\n\n"))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        assert h.main(argv) == 0
        assert ("password=T" in out.getvalue()) is vends


def test_configure_host_git_scopes_helper_to_enterprise_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    cred = {"connected": True, "owner": "alice@example.com", "login": "octo"}
    cred["host"] = "ghe.example.com"
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://ghe.example.com.helper"
    adds = [c for c in calls if c[:5] == ["git", "config", "--global", "--add", key]]
    assert len(adds) == 1
    assert adds[0][-1].endswith(" --github-host ghe.example.com")
    flat = [" ".join(c) for c in calls]
    assert not any("credential.https://github.com.helper" in c for c in flat)


def test_default_helper_command_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: {"connected": True})
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    adds = [c for c in calls if c[:5] == ["git", "config", "--global", "--add", key]]
    assert adds[0][-1] == (
        "!python3 -m omnigent.git_credential_github "
        "--server http://srv --host-id host1 --host-token launch-tok"
    )


def test_payload_host_ignores_values_that_are_not_hosts() -> None:
    assert h._payload_host(None) == "github.com"
    assert h._payload_host({"host": "https://evil.example.com/x"}) == "github.com"
    assert h._payload_host({"host": "GHE.example.com"}) == "ghe.example.com"


def test_configure_host_gh_writes_enterprise_host_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    cred = {"connected": True, "token": "gho_user", "login": "octo", "host": "ghe.example.com"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: cred)
    assert h.configure_host_gh("http://srv", "host1") is True
    written = yaml.safe_load((tmp_path / "gh" / "hosts.yml").read_text())
    assert set(written) == {"ghe.example.com"}
    assert written["ghe.example.com"]["oauth_token"] == "gho_user"


def test_configure_clone_credentials_scopes_enterprise_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    installed: list[tuple] = []
    monkeypatch.setattr(h, "_install_broker_helper", lambda *a: installed.append(a))
    monkeypatch.setattr(
        h, "_fetch", lambda *a, **k: {"connected": True, "host": "ghe.example.com"}
    )
    assert h.configure_clone_credentials("http://srv", "host1") is True
    assert installed == [("http://srv", "host1", "launch-tok", "ghe.example.com")]


def test_github_com_helper_never_vends_an_enterprise_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An inconclusive probe scopes the helper to github.com. Once the broker
    # answers again, its GitHub Enterprise Server secret must not go to github.com.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: None)
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://github.com.helper"
    assert [c[3:5] for c in calls] == [["--replace-all", key], ["--add", key]]

    asked: list[str | None] = []

    def recovered(
        _server: str, _host_id: str, _token: str, github_host: str | None = None
    ) -> dict:
        asked.append(github_host)
        return {"connected": True, "token": "ghes-secret", "host": "ghe.example.com"}

    monkeypatch.setattr(h, "_fetch", recovered)
    monkeypatch.setattr(sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n"))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert h.main(["--server", "http://s", "--host-id", "hid", "--host-token", "tok", "get"]) == 0
    assert out.getvalue() == ""
    # Asked on behalf of github.com, which the server also reads from an unnamed request.
    assert asked == ["github.com"]


def test_fetch_names_the_host_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict] = []

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        seen.append(kwargs)
        return httpx.Response(200, json={"connected": False})

    monkeypatch.setattr(h.httpx, "get", fake_get)
    h._fetch("http://s", "hid", "launch-tok")
    h._fetch("http://s", "hid", "launch-tok", "github.com")
    h._fetch("http://s", "hid", "launch-tok", "ghe.example.com")
    # github.com is the server's default, so its request stays as it always was.
    assert seen[0]["params"] is None
    assert seen[1]["params"] is None
    assert seen[2]["params"] == {"credential_host": "ghe.example.com"}


def test_configure_host_git_clears_enterprise_broker_when_unlinked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A linked owner had the broker on the enterprise host; after unlinking, the
    # server still names the host, so that helper (and its chain reset) is removed.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)
    linked = {"connected": True, "host": "ghe.example.com"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: linked)
    h.configure_host_git("http://srv", "host1")
    key = "credential.https://ghe.example.com.helper"
    assert [c[3:5] for c in calls] == [["--replace-all", key], ["--add", key]]

    calls.clear()
    unlinked = {"connected": False, "host": "ghe.example.com"}
    monkeypatch.setattr(h, "_fetch", lambda *a, **k: unlinked)
    h.configure_host_git("http://srv", "host1")
    assert calls == [["git", "config", "--global", "--unset-all", key]]


def _enterprise_broker(
    monkeypatch: pytest.MonkeyPatch, *, host: str = "ghe.example.com"
) -> list[str | None]:
    """Answer broker requests the way a GitHub Enterprise Server deployment does.

    :returns: The ``credential_host`` each request named, in order.
    """
    named: list[str | None] = []

    def get(url: str, *, params: dict | None = None, **_kwargs: object) -> httpx.Response:
        asked = (params or {}).get("credential_host")
        named.append(asked)
        body = {"connected": True, "owner": "a@example.com", "login": "octo", "host": host}
        if asked == host:
            body["token"] = "gho_user"
        return httpx.Response(200, json=body)

    monkeypatch.setattr(h.httpx, "get", get)
    return named


def test_configure_host_gh_asks_an_enterprise_server_again_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # The hostless probe learns the host but gets no secret; gh needs the secret.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    named = _enterprise_broker(monkeypatch)
    assert h.configure_host_gh("http://srv", "host1") is True
    assert named == [None, "ghe.example.com"]
    written = yaml.safe_load((tmp_path / "gh" / "hosts.yml").read_text())
    assert written["ghe.example.com"]["oauth_token"] == "gho_user"

    # The host is discovered once: each later refresh is a single request.
    named.clear()
    assert h.configure_host_gh("http://srv", "host1") is True
    assert h.configure_host_gh("http://srv", "host1") is True
    assert named == ["ghe.example.com", "ghe.example.com"]


def test_a_server_that_moves_host_is_rediscovered_and_never_vended_across(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    _enterprise_broker(monkeypatch)
    assert h.configure_host_gh("http://srv", "host1") is True

    named = _enterprise_broker(monkeypatch, host="ghe2.example.com")
    assert h.configure_host_gh("http://srv", "host1") is True
    # Named the remembered host, got an answer for another, then rediscovered.
    assert named == ["ghe.example.com", None, "ghe2.example.com"]
    written = yaml.safe_load((tmp_path / "gh" / "hosts.yml").read_text())
    assert written["ghe2.example.com"]["oauth_token"] == "gho_user"


def test_refresh_moves_git_to_the_enterprise_host_after_a_failed_startup_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-tok")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    calls: list[list[str]] = []
    monkeypatch.setattr(h.subprocess, "run", lambda args, **k: calls.append(args) or None)

    def unreachable(*_args: object, **_kwargs: object) -> httpx.Response:
        raise httpx.ConnectError("broker down")

    # Startup cannot learn the host, so the broker fails closed on github.com.
    monkeypatch.setattr(h.httpx, "get", unreachable)
    h.configure_host_git("http://srv", "host1")
    public = "credential.https://github.com.helper"
    assert [c[3:5] for c in calls] == [["--replace-all", public], ["--add", public]]

    calls.clear()
    _enterprise_broker(monkeypatch)
    assert h.configure_host_gh("http://srv", "host1") is True
    enterprise = "credential.https://ghe.example.com.helper"
    helper = (
        "!python3 -m omnigent.git_credential_github --server http://srv --host-id host1 "
        "--host-token launch-tok --github-host ghe.example.com"
    )
    assert calls == [
        # github.com gets its ambient helper chain back.
        ["git", "config", "--global", "--unset-all", public],
        ["git", "config", "--global", "--replace-all", enterprise, ""],
        ["git", "config", "--global", "--add", enterprise, helper],
        ["git", "config", "--global", "user.email", "a@example.com"],
        ["git", "config", "--global", "user.name", "octo"],
    ]

    # Settled: a later refresh leaves git alone.
    calls.clear()
    assert h.configure_host_gh("http://srv", "host1") is True
    assert calls == []
