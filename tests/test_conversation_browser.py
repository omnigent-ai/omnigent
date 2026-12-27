"""Tests for browser-opening helpers used by CLI frontends."""

from __future__ import annotations

import http.client
import subprocess
import time
import urllib.parse
import webbrowser
from pathlib import Path

import pytest

import omnigent.conversation_browser as browser
from tests.budgets import budget


def test_conversation_url_quotes_session_id() -> None:
    """
    Conversation URLs percent-encode ids before appending them to the base URL.

    :returns: None.
    """
    url = browser.conversation_url(
        "https://example.com/app/",
        "conv with/slash?query",
    )

    assert url == "https://example.com/app/c/conv%20with%2Fslash%3Fquery"


def test_conversation_url_prefixes_local_server_base_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conversation link for our local managed server carries its configured
    base path (else the SPA loads at a path its router basename does not match
    and renders blank); a remote --server is never prefixed. Probe-free: the
    match is against the recorded pidfile, stubbed here for determinism."""
    from omnigent.host import local_server

    monkeypatch.setattr(local_server, "_read_local_server_pid_file", lambda: (4242, 6767))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy/6767")

    # Local managed server -> link carries the prefix.
    assert (
        browser.conversation_url("http://127.0.0.1:6767", "conv_abc")
        == "http://127.0.0.1:6767/proxy/6767/c/conv_abc"
    )
    # A remote --server keeps its own root (no local prefix leaks in).
    assert (
        browser.conversation_url("https://remote.example.com", "conv_abc")
        == "https://remote.example.com/c/conv_abc"
    )


def test_open_conversation_url_uses_macos_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    macOS launches use the platform ``open`` command with the URL as one argv.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    calls: list[tuple[list[str], object, object, bool]] = []

    def fake_run(
        args: list[str],
        *,
        stdout: object,
        stderr: object,
        check: bool,
    ) -> subprocess.CompletedProcess[bytes]:
        """
        Capture the subprocess launch request.

        :param args: Command argv, e.g. ``["open", "http://..."]``.
        :param stdout: Captured stdout target.
        :param stderr: Captured stderr target.
        :param check: Whether non-zero exits should raise.
        :returns: Completed process object for the fake ``open`` command.
        """
        calls.append((args, stdout, stderr, check))
        return subprocess.CompletedProcess(args=args, returncode=0)

    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", fake_run)

    opened = browser.open_conversation_url("http://127.0.0.1:8000/c/conv_abc")

    assert opened is True
    assert calls == [
        (
            ["open", "http://127.0.0.1:8000/c/conv_abc"],
            browser.subprocess.DEVNULL,
            browser.subprocess.DEVNULL,
            False,
        )
    ]


def test_open_conversation_link_skips_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Disabled automatic browser opens return before building or opening a URL.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    warnings: list[str] = []

    def fail_open(url: str) -> bool:
        """
        Fail if the disabled guard calls the opener.

        :param url: Browser URL, e.g. ``"http://localhost/c/conv_abc"``.
        :returns: Never returns; this stub always fails the test.
        :raises AssertionError: Always raised when called.
        """
        raise AssertionError(f"disabled guard should not open {url}")

    monkeypatch.setattr(browser, "open_conversation_url", fail_open)

    browser.open_conversation_link_if_enabled(
        base_url="http://127.0.0.1:8000/",
        conversation_id="conv abc",
        enabled=False,
        warn=warnings.append,
    )

    assert warnings == []


def test_open_conversation_link_warns_when_opener_declines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Failed opener attempts surface a warning with the conversation URL.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    warnings: list[str] = []

    def fake_open(url: str) -> bool:
        """
        Simulate a platform opener that declines the URL.

        :param url: Browser URL, e.g. ``"http://localhost/c/conv_abc"``.
        :returns: ``False`` to signal that no opener accepted the URL.
        """
        return False

    monkeypatch.setattr(browser, "open_conversation_url", fake_open)

    browser.open_conversation_link_if_enabled(
        base_url="http://127.0.0.1:8000/",
        conversation_id="conv abc",
        enabled=True,
        warn=warnings.append,
    )

    assert warnings == [
        "Warning: no browser opener accepted conversation URL http://127.0.0.1:8000/c/conv%20abc"
    ]


def test_open_conversation_link_warns_when_opener_raises_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    OSError from the platform opener is surfaced through the warning callback.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    warnings: list[str] = []

    def fail_open(url: str) -> bool:
        """
        Simulate an opener executable that cannot be started.

        :param url: Browser URL, e.g. ``"http://localhost/c/conv_abc"``.
        :returns: Never returns because the opener raises.
        :raises OSError: Always raised to simulate a missing opener.
        """
        raise OSError("missing opener")

    monkeypatch.setattr(browser, "open_conversation_url", fail_open)

    browser.open_conversation_link_if_enabled(
        base_url="http://127.0.0.1:8000/",
        conversation_id="conv abc",
        enabled=True,
        warn=warnings.append,
    )

    assert warnings == [
        "Warning: failed to open conversation URL "
        "http://127.0.0.1:8000/c/conv%20abc: missing opener"
    ]


def test_conversation_url_maps_workspace_hosted_server_to_ui_mount(tmp_path, monkeypatch) -> None:
    """Workspace-hosted servers link to the SPA mount with the org selector.

    The server base is the API proxy (``/api/2.0/omnigent``) — linking
    there returns JSON, not the web UI. The browser URL must land on
    ``/omnigent`` and carry ``?o=<org>`` recorded by ``omnigent
    login`` so multi-org workspaces open in the right one.
    """
    from omnigent.cli_auth import store_databricks_auth
    from omnigent.conversation_browser import conversation_url

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )
    server = "https://example.databricks.com/api/2.0/omnigent"
    store_databricks_auth(
        server,
        "https://example.databricks.com",
        org_id="2850744067564480",
    )

    url = conversation_url(server, "conv_abc123")

    assert url == ("https://example.databricks.com/omnigent/c/conv_abc123?o=2850744067564480")


def test_conversation_url_workspace_hosted_without_org_record(tmp_path, monkeypatch) -> None:
    """No recorded org id → SPA mount link without the ?o selector.

    Single-org workspaces resolve fine without it; inventing an org id
    would be worse than omitting it.
    """
    from omnigent.conversation_browser import conversation_url

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )

    url = conversation_url("https://example.databricks.com/api/2.0/omnigent", "conv_abc123")

    assert url == "https://example.databricks.com/omnigent/c/conv_abc123"


def test_conversation_url_plain_server_unchanged(tmp_path, monkeypatch) -> None:
    """Non-workspace servers keep the plain /c/<id> link shape."""
    from omnigent.conversation_browser import conversation_url

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)

    assert (
        conversation_url("http://127.0.0.1:6767", "conv_abc123")
        == "http://127.0.0.1:6767/c/conv_abc123"
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # The URL a user copies from the address bar with a conversation open.
        (
            "https://app.databricksapps.com/c/9bed9ec6fd244725b60e159dc0052fea",
            "https://app.databricksapps.com",
        ),
        ("https://app.databricksapps.com/c/conv_abc/", "https://app.databricksapps.com"),
        ("http://127.0.0.1:6767/c/conv_abc", "http://127.0.0.1:6767"),
        # Workspace web-UI mount keeps its prefix; only the route is trimmed.
        ("https://ws.databricks.com/omnigent/c/conv_abc", "https://ws.databricks.com/omnigent"),
        # Real server bases must survive untouched.
        (
            "https://ws.databricks.com/api/2.0/omnigent",
            "https://ws.databricks.com/api/2.0/omnigent",
        ),
        ("http://127.0.0.1:6767", "http://127.0.0.1:6767"),
        # A path that merely contains /c/ elsewhere is not a conversation route.
        ("https://host.example/c/conv_abc/extra", "https://host.example/c/conv_abc/extra"),
    ],
)
def test_strip_conversation_path(url: str, expected: str) -> None:
    """A copied conversation link resolves back to the server base.

    The SPA catch-all serves its HTML shell for any GET under ``/c/<id>``, so a
    pasted conversation URL answers an auth probe with ``200`` and is accepted
    as a server; every later API call then 404s because no router owns that
    prefix. Trimming the client-side route is what keeps that URL usable.

    :param url: Input URL.
    :param expected: Expected server base.
    :returns: None.
    """
    assert browser.strip_conversation_path(url) == expected


def test_strip_conversation_path_inverts_conversation_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``strip_conversation_path`` undoes what ``conversation_url`` builds.

    These two must stay inverses: the CLI prints a conversation link with one
    and has to accept that same link back through the other. If either changes
    shape independently, a pasted link silently becomes an unusable server URL.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda _url: None)
    base = "https://app.databricksapps.com"
    link = browser.conversation_url(base, "conv_abc123")
    assert link == f"{base}/c/conv_abc123"
    assert browser.strip_conversation_path(link) == base


def test_announce_conversation_url_echo_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The announcement emits one stable, greppable line and returns the URL.

    A headless CI wrapper scrapes this line to surface the session link the
    moment the session exists (before the turn finishes), so the prefix and
    the ``<prefix><url>`` shape are a contract with that scraper.

    :returns: None.
    """
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)
    captured: list[str] = []
    url = browser.announce_conversation_url(
        base_url="http://127.0.0.1:6767",
        conversation_id="conv_abc123",
        echo=captured.append,
    )
    assert url == "http://127.0.0.1:6767/c/conv_abc123"
    assert captured == [
        f"{browser.SESSION_URL_ANNOUNCE_PREFIX}http://127.0.0.1:6767/c/conv_abc123"
    ]


def test_announce_conversation_url_defaults_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no echo sink the line goes to stderr, never stdout.

    A one-shot ``-p`` run prints only the final answer to stdout; the session
    announcement must not intermix with it, so it defaults to stderr.

    :param capsys: Pytest capture fixture.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.host.local_server._read_local_server_pid_file", lambda: None)
    browser.announce_conversation_url(
        base_url="http://127.0.0.1:6767",
        conversation_id="x",
    )
    out, err = capsys.readouterr()
    assert out == ""
    assert err.strip() == f"{browser.SESSION_URL_ANNOUNCE_PREFIX}http://127.0.0.1:6767/c/x"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # A plain conversation link keeps host + route only.
        ("http://127.0.0.1:6767/c/conv_abc", "omnigent://127.0.0.1:6767/c/conv_abc"),
        # Mounts and selectors cannot be represented faithfully.
        (
            "https://ws.databricks.com/omnigent/c/conv_abc?o=123",
            None,
        ),
        # Local base paths are not discoverable by the desktop.
        (
            "http://127.0.0.1:6767/proxy/6767/c/conv_abc",
            None,
        ),
        # Server-home URLs (what `omnigent start` opens) map to the root link.
        ("http://127.0.0.1:6767", "omnigent://127.0.0.1:6767/"),
        ("https://ws.databricks.com/omnigent/", None),
        ("https://example.com/", "omnigent://example.com/"),
        ("http://localhost:6767/?o=123", None),
        ("http://localhost:6767/#settings", None),
        ("http://user:password@localhost:6767/", None),
        ("http://[invalid/", None),
        # The desktop shell would infer the wrong scheme, so keep the browser URL.
        ("http://10.0.0.5:6767/c/conv_abc", None),
        ("https://localhost:6767/c/conv_abc", None),
        ("http://[::1]:6767/", "omnigent://[::1]:6767/"),
        # Non-http(s) input has no deep link.
        ("omnigent://x/c/y", None),
        ("not a url", None),
    ],
)
def test_deep_link_url(url: str, expected: str | None) -> None:
    """Web UI URLs rewrite to omnigent:// deep links carrying host + SPA route.

    :param url: Input browser URL.
    :param expected: Expected deep link, or None.
    :returns: None.
    """
    assert browser.deep_link_url(url) == expected


def test_open_conversation_url_desktop_falls_back_to_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deep link no app accepts (desktop app not installed) opens the web URL.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        """
        Reject ``omnigent://`` URLs the way ``open`` does with no handler.

        :param args: Opener argv, e.g. ``["open", "omnigent://h/c/x"]``.
        :param kwargs: Ignored subprocess options.
        :returns: A completed process; non-zero for deep links.
        """
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if args[1].startswith("omnigent:") else 0)

    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", fake_run)

    opened = browser.open_conversation_url("http://127.0.0.1:6767/c/conv_abc", desktop=True)

    assert opened is True
    assert len(calls) == 2
    assert calls[0][0] == "open"
    assert calls[0][1].startswith("omnigent://127.0.0.1:6767/c/conv_abc?desktop_ack=")
    assert calls[1] == ["open", "http://127.0.0.1:6767/c/conv_abc"]


@pytest.mark.parametrize("handler", ["current", "older", "missing", "wrong-token", "expired"])
def test_desktop_requires_acknowledgment(monkeypatch: pytest.MonkeyPatch, handler: str) -> None:
    """Only an app accepting this invocation suppresses the browser fallback."""
    # "current" wakes immediately on ack, so give it a scaled budget instead of
    # racing a tight 0.3s deadline under CI load.
    monkeypatch.setattr(
        browser, "_DESKTOP_ACK_TIMEOUT", budget(2.0) if handler == "current" else 0.3
    )
    opened: list[str] = []

    def open_url(url: str) -> bool:
        """Emulate installed handlers, including one that ignores root links."""
        opened.append(url)
        if not url.startswith("omnigent:"):
            return True
        if handler == "missing":
            raise FileNotFoundError("no opener")
        if handler == "older":
            return True
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        port, token = query["desktop_ack"][0].split(":")
        if handler == "wrong-token":
            token = "wrong"
        if handler == "expired":
            time.sleep(0.4)
        connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=budget(2.0))
        try:
            connection.request("POST", f"/desktop-open/{token}")
            response = connection.getresponse()
            assert response.status == {"current": 204, "wrong-token": 404, "expired": 410}[handler]
            response.read()
            if handler == "current":
                connection.request("POST", f"/desktop-open/{token}")
                replay = connection.getresponse()
                assert replay.status == 410
                replay.read()
        finally:
            connection.close()
        return True

    monkeypatch.setattr(browser, "_open_with_platform_opener", open_url)
    assert browser.open_conversation_url("http://localhost:6767/", desktop=True)
    port = int(
        urllib.parse.parse_qs(urllib.parse.urlsplit(opened[0]).query)["desktop_ack"][0].split(":")[
            0
        ]
    )
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=budget(2.0))
    with pytest.raises(ConnectionRefusedError):
        connection.connect()
    connection.close()
    assert len(opened) == (1 if handler == "current" else 2)
    if handler != "current":
        assert opened[-1] == "http://localhost:6767/"


def test_desktop_linux_delayed_opener_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A successful BackgroundBrowser launch is insufficient to accept a link."""
    opener = tmp_path / "xdg-open"
    opener.write_text("#!/bin/sh\nsleep 0.1\nexit 1\n")
    opener.chmod(0o755)
    controller = webbrowser.BackgroundBrowser(str(opener))
    opened: list[str] = []

    def open_url(url: str) -> bool:
        """Use the real asynchronous controller for desktop dispatch."""
        opened.append(url)
        if url.startswith("omnigent:"):
            assert controller.open(url) is True
        return True

    monkeypatch.setattr(browser.sys, "platform", "linux")
    monkeypatch.setattr(browser.webbrowser, "open", open_url)
    monkeypatch.setattr(browser, "_DESKTOP_ACK_TIMEOUT", 0.3)
    assert browser.open_conversation_url("http://localhost:6767/", desktop=True)
    assert len(opened) == 2
    assert opened[-1] == "http://localhost:6767/"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:6767/proxy/6767/",
        "https://workspace.example.com/omnigent/?o=123",
        "https://localhost:6767/",
    ],
)
def test_desktop_preserves_unrepresentable_browser_url(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """Fallback opens the original destination without discarding routing data."""
    opened: list[str] = []
    monkeypatch.setattr(
        browser, "_open_with_platform_opener", lambda target: opened.append(target) or True
    )
    assert browser.open_conversation_url(url, desktop=True)
    assert opened == [url]
