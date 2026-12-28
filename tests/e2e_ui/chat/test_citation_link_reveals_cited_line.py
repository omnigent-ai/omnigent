"""E2E: a chat file link citing a position targets the cited line.

Regression guard for "file links do not target the exact change": a
conversation file link took the user to the file, but not the exact change.

Agents habitually cite the place they mean as ``path:line`` (the chat
linkifier explicitly recognises and strips this suffix — ``POSITION_SUFFIX``
in ``ChatMarkdown.tsx``). The journey under test:

  1. A session's workspace contains ``src/module.py`` (400 lines).
  2. A deterministic assistant message cites ``src/module.py:350`` in
     backticks (seeded via ``external_assistant_message`` — no LLM run).
  3. The citation renders as a clickable file link (existing behaviour).
  4. Clicking it opens the FileViewer on ``src/module.py`` (existing
     behaviour — the URL gains ``?file=src/module.py``).
  5. THE POINT: the viewer must land on the cited line. Line 350 carries a
     unique marker; Monaco virtualises rendering to (roughly) the visible
     viewport, so with a 400-line file the marker only enters the DOM once
     the viewer has actually scrolled to the citation. Pre-fix the position
     is stripped and dropped (``openFile`` carries only a path, ``?file=``
     has no line component, the viewer has no line-reveal), so the viewer
     parks at line 1 and the final assertion times out.

If this goes red, either the chat linkifier stopped forwarding the cited
position, or the FileViewer stopped revealing it — both put the user back to
hunting for the exact change by hand.
"""

from __future__ import annotations

import gzip
import io
import re
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.operator_agents import post_operator_session
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import _set_flag

_AGENT_NAME = "cited_line_target_demo"
_FILE_REL = "src/module.py"
_TOTAL_LINES = 400
_TARGET_LINE = 350
# Unique to line 350 — only rendered by Monaco when the viewport reaches it.
_TARGET_MARKER = "CITED_LINE_TARGET_MARKER"
_CITATIONS = (
    ("inline colon", f"`{_FILE_REL}:{_TARGET_LINE}`", f"{_FILE_REL}:{_TARGET_LINE}"),
    (
        "inline hash range",
        f"`{_FILE_REL}#L{_TARGET_LINE}-L355`",
        f"{_FILE_REL}#L{_TARGET_LINE}-L355",
    ),
    ("markdown colon", f"[colon target]({_FILE_REL}:{_TARGET_LINE})", "colon target"),
    (
        "markdown hash range",
        f"[hash target]({_FILE_REL}#L{_TARGET_LINE}-L355)",
        "hash target",
    ),
)


def _module_source() -> str:
    """400 numbered filler lines with a unique marker on the cited line."""
    lines = [f"filler_{n} = {n}" for n in range(1, _TOTAL_LINES + 1)]
    lines[0] = '"""Top of file - the pre-fix viewer parks here."""'
    lines[_TARGET_LINE - 1] = f'{_TARGET_MARKER} = "the exact change the link cites"'
    return "\n".join(lines) + "\n"


def _agent_bundle(cwd: str) -> bytes:
    """Gzip-tar an agent YAML pinning ``os_env.cwd`` to ``cwd``.

    Mirrors the executor block of the conftest test agent so the strict
    validator accepts it; the model is never invoked (the assistant bubble is
    seeded via ``external_assistant_message``). The ``*.yaml`` arcname routes
    the bundle through the omnigent compat adapter, matching the conftest
    helpers.

    :param cwd: Absolute workspace directory the runner should use as root.
    :returns: ``.tar.gz`` bytes for multipart upload.
    """
    yaml_text = f"""\
name: {_AGENT_NAME}
prompt: You are a deterministic test assistant.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: {cwd}
  sandbox:
    type: none
"""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        data = yaml_text.encode()
        info = tarfile.TarInfo(name=f"{_AGENT_NAME}.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def cited_line_session(
    live_server: str,
    runner_id: str,
) -> Iterator[tuple[str, str]]:
    """Bind a session over a workspace with ``src/module.py`` and seed a reply.

    Creates a fresh workspace containing the 400-line module, binds a session
    to the spawned runner (the filesystem API must serve the existence check
    and the file content), then appends a deterministic assistant bubble
    citing ``src/module.py:350`` via ``external_assistant_message`` so no LLM
    turn runs.

    :param live_server: Spawned server base URL.
    :param runner_id: Token-bound runner id to bind the session to.
    :returns: ``(base_url, session_id)``.
    """
    ws = Path(tempfile.mkdtemp(prefix="omnigent-e2e-ui-cited-line-"))
    (ws / "src").mkdir()
    (ws / _FILE_REL).write_text(_module_source())

    create_resp = post_operator_session(
        httpx.post, f"{live_server}/v1/sessions", _agent_bundle(str(ws)), timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    try:
        httpx.patch(
            f"{live_server}/v1/sessions/{session_id}",
            json={"runner_id": runner_id},
            timeout=10.0,
        ).raise_for_status()

        links = "\n".join(f"- {markdown}" for _, markdown, _ in _CITATIONS)
        message_text = f"I made the change you asked for.\n\n{links}"
        httpx.post(
            f"{live_server}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {"agent": _AGENT_NAME, "text": message_text},
            },
            timeout=10.0,
        ).raise_for_status()

        yield (live_server, session_id)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        shutil.rmtree(ws, ignore_errors=True)


@pytest.mark.parametrize(("_label", "_markdown", "accessible_name"), _CITATIONS)
def test_chat_file_link_opens_viewer_at_cited_line(
    page: Page,
    cited_line_session: tuple[str, str],
    _label: str,
    _markdown: str,
    accessible_name: str,
) -> None:
    """Clicking a ``path:line`` citation reveals the cited line, not the top."""
    base_url, session_id = cited_line_session
    page.goto(f"{base_url}/c/{session_id}")

    # The citation linkifies (existing behaviour): the span shows exactly what
    # the agent wrote, position suffix included.
    link = page.get_by_test_id("assistant-text-section").last.get_by_role(
        "button", name=accessible_name
    )
    expect(link).to_be_visible(timeout=30_000)
    link.click()

    # The FileViewer opens on the resolved path and carries the citation's
    # first line separately (react-router may encode "/" as %2F).
    page.wait_for_url(
        re.compile(r"[?&]file=src(?:%2F|/)module\.py&line=350(?:&|$)"),
        timeout=15_000,
    )

    # The desktop viewer renders src files in Monaco. Wait for real content so
    # a slow file fetch can't masquerade as the bug.
    file_viewer = page.locator('[data-testid="file-viewer"]:visible')
    expect(file_viewer.locator(".monaco-editor")).to_be_visible(timeout=20_000)
    expect(file_viewer.locator(".view-lines")).to_contain_text("filler_", timeout=20_000)

    # THE BUG: the viewer must land on the cited line. Monaco only
    # renders the (roughly) visible viewport, so the line-350 marker is in the
    # DOM iff the viewer scrolled to the citation. Pre-fix the position is
    # stripped from the click target and never forwarded, the viewer parks at
    # line 1, and this times out.
    expect(file_viewer.locator(".view-lines")).to_contain_text(_TARGET_MARKER, timeout=10_000)


def test_chat_file_link_menu_opens_the_cited_line_and_copies_paths(
    page: Page,
    cited_line_session: tuple[str, str],
) -> None:
    """With the tabs sidebar, a link's menu opens the cited line and copies its workspace path."""
    base_url, session_id = cited_line_session
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    _set_flag(page, True)
    page.goto(f"{base_url}/c/{session_id}")
    link = page.get_by_test_id("assistant-text-section").last.get_by_role(
        "button", name="colon target"
    )
    expect(link).to_be_visible(timeout=30_000)

    link.click(button="right")
    page.get_by_role("menuitem", name="Copy relative path", exact=True).click()
    expect(page.get_by_text("Copied relative path", exact=True)).to_be_visible(timeout=10_000)
    assert page.evaluate("() => navigator.clipboard.readText()") == _FILE_REL

    link.click(button="right")
    page.get_by_role("menuitem", name="Copy path", exact=True).click()
    expect(page.get_by_text("Copied path", exact=True)).to_be_visible(timeout=10_000)
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert copied.startswith("/") and copied.endswith(f"/{_FILE_REL}"), copied

    link.click(button="right")
    page.get_by_role("menuitem", name="Open file", exact=True).click()
    # The file opens scrolled to the cited line: the editor renders only the lines in view.
    expect(page.get_by_text(_TARGET_MARKER).first).to_be_visible(timeout=30_000)
