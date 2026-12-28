"""E2E: workspace file paths in chat responses render as clickable links.

Regression guard for the home-relative (``~/...``) and absolute path
resolution layered on top of the chat path-linkification feature. A deterministic assistant message
(seeded via the ``external_assistant_message`` event — no LLM run)
mentions three paths in backticks:

  - ``~/<rel>/README.md`` — home-relative, resolves to the workspace root
    file ``README.md`` → link. This is the fix and the exact case the bug
    report hit; it exercises BOTH halves end-to-end: the runner emitting
    ``metadata.home`` and the frontend expanding ``~`` and stripping the root.
  - ``<abs-root>/README.md`` — absolute and under the root, resolves to
    ``README.md`` → link (the absolute-path half of the same fix; was
    rejected outright before).
  - ``/etc/hosts`` — absolute and OUTSIDE the workspace but present on the
    host → links too, opening through the host-absolute (``base=host``)
    routing the files panel already uses. Outside-workspace citations used
    to be dropped outright, leaving dead text.
  - ``/nonexistent-omnigent-e2e/absent.txt`` — absolute, outside, and
    ABSENT → stays inert code (nothing openable must ever linkify).

It also links ``./README.md`` from a markdown link, which must open the same
root file rather than report an unopenable path.

``~`` expansion can only land inside the workspace when the root is itself
under the runner's home. The default e2e workspace lives under ``$TMPDIR``
(not home), so this test pins the agent's ``os_env.cwd`` to a fresh directory
under ``Path.home()``: with no ``OMNIGENT_RUNNER_WORKSPACE`` set (the e2e
runner inherits none), ``compute_default_env_root`` uses that absolute cwd, so
the root is deterministically under home in both CI and local runs. The tilde
and absolute paths are still derived from the *live* ``metadata.root`` /
``metadata.home`` the runner reports, and the test skips with a clear reason
if the root somehow isn't under home (e.g. an unusual local layout).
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
from playwright.sync_api import Browser, Page, expect

from tests._helpers.operator_agents import post_operator_session
from tests._helpers.session import bind_session_runner

_ROOT_FILE = "README.md"
_README_CONTENT = "# Readme\n\nWorkspace-root file for the e2e link test.\n"
_AGENT_NAME = "filepath_links_demo"
_DOT_SLASH_LINK_TEXT = "the readme"


def _agent_bundle(cwd: str) -> bytes:
    """Gzip-tar an agent YAML pinning ``os_env.cwd`` to ``cwd``.

    Mirrors the executor block of the conftest test agent so the strict
    validator accepts it; the model is never invoked (output is seeded via
    ``external_assistant_message``). The ``*.yaml`` arcname routes the bundle
    through the omnigent compat adapter, matching the conftest helpers.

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
def linkify_session(
    live_server: str,
    runner_id: str,
) -> Iterator[tuple[str, str, str, str]]:
    """Bind a session whose workspace root is under ``$HOME`` and seed a reply.

    Creates a fresh workspace under ``Path.home()`` with a root-level
    ``README.md``, binds a session to the spawned runner, reads the live
    ``metadata.root`` / ``metadata.home``, derives a ``~/...`` and an absolute
    path pointing at that ``README.md``, then appends a deterministic assistant
    bubble mentioning them (plus ``/etc/hosts`` as the outside-workspace
    negative) via ``external_assistant_message`` so no LLM turn runs.

    :param live_server: Spawned server base URL.
    :param runner_id: Token-bound runner id to bind the session to.
    :returns: ``(base_url, session_id, tilde_path, abs_path)``.
    """
    # Under $HOME so the runner's default-env root is under home — the
    # precondition for "~" expansion to resolve inside the workspace.
    ws = Path(tempfile.mkdtemp(prefix="omnigent-e2e-ui-links-", dir=Path.home()))
    (ws / _ROOT_FILE).write_text(_README_CONTENT)

    create_resp = post_operator_session(
        httpx.post, f"{live_server}/v1/sessions", _agent_bundle(str(ws)), timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    try:
        bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)

        env_resp = httpx.get(
            f"{live_server}/v1/sessions/{session_id}/resources/environments/default",
            timeout=10.0,
        )
        env_resp.raise_for_status()
        metadata = env_resp.json().get("metadata", {})
        root = metadata.get("root")
        home = metadata.get("home")
        # ``home`` is the field the fix adds — its absence means pre-fix code.
        assert root, "environment must report metadata.root"
        assert home, "environment must report metadata.home (the field the fix adds)"
        # "~" expands to home, so the resolved path only lands inside the root
        # when root is under home. Pinning os_env.cwd under home should make
        # this hold; skip (don't fail) on an unusual layout where it doesn't.
        if not (root == home or root.startswith(f"{home}/")):
            pytest.skip(
                f"workspace root ({root!r}) is not under runner home ({home!r}); "
                "cannot exercise '~' expansion in this environment"
            )

        rel_from_home = root[len(home) :].lstrip("/")
        tilde_path = f"~/{rel_from_home}/{_ROOT_FILE}" if rel_from_home else f"~/{_ROOT_FILE}"
        abs_path = f"{root}/{_ROOT_FILE}"

        message_text = (
            f"Files I referenced:\n\n- `{tilde_path}`\n- `{abs_path}`\n- `/etc/hosts`\n"
            "- `/nonexistent-omnigent-e2e/absent.txt`\n"
            f"- [{_DOT_SLASH_LINK_TEXT}](./{_ROOT_FILE})\n"
        )
        event_resp = httpx.post(
            f"{live_server}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {"agent": _AGENT_NAME, "text": message_text},
            },
            timeout=10.0,
        )
        event_resp.raise_for_status()

        yield (live_server, session_id, tilde_path, abs_path)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        shutil.rmtree(ws, ignore_errors=True)


def test_chat_linkifies_workspace_paths_including_home_relative(
    page: Page,
    linkify_session: tuple[str, str, str, str],
) -> None:
    """Tilde + absolute workspace paths in a chat reply linkify; outside paths don't."""
    base_url, session_id, tilde_path, abs_path = linkify_session
    page.goto(f"{base_url}/c/{session_id}")

    # The home-relative span is a clickable link. Its accessible name is the
    # original text the agent wrote (``~/<root>/README.md``); a failure here
    # means either the runner didn't emit metadata.home or the frontend didn't
    # expand "~" / strip the root — the exact regression the bug report hit.
    tilde_link = page.get_by_role("button", name=tilde_path)
    expect(tilde_link).to_be_visible(timeout=30_000)

    # The absolute-under-root form resolves the same way (was rejected outright
    # before the fix because it starts with "/").
    expect(page.get_by_role("button", name=abs_path)).to_be_visible()

    # An absolute path OUTSIDE the workspace that exists on the host links
    # too: the existence check lists its absolute parent via base=host, so the
    # span earns the same clickable affordance. Silence here was the bug —
    # outside-workspace citations rendered as dead text.
    hosts_link = page.get_by_role("button", name="/etc/hosts")
    expect(hosts_link).to_be_visible(timeout=30_000)

    # The negative: an outside-workspace path that does NOT exist must never
    # linkify — a backtick span with nothing openable stays inert code.
    absent = "/nonexistent-omnigent-e2e/absent.txt"
    expect(page.get_by_role("button", name=absent)).to_have_count(0)
    absent_span = page.get_by_text(absent, exact=True)
    expect(absent_span).to_be_visible()
    assert absent_span.evaluate("el => el.tagName") == "CODE", (
        "an absent outside-workspace path should stay an inert <code> span, "
        "not a link — a different tag means we linkified something unopenable."
    )

    # Clicking the tilde link opens the FileViewer on the RESOLVED relative path
    # (README.md), not the literal "~/..." text. The clinching assertion is the
    # URL: openFile writes the opened path to ``?file=<path>``, so a ``file=README.md``
    # query proves the link target was resolved to the workspace-relative form
    # (README.md lives only at the workspace root) rather than the raw ``~/...``.
    # We assert the URL (not FileViewer visibility) because the viewer mounts as
    # two testid="file-viewer" asides (mobile + desktop rail) and its slide-in
    # transition makes a ``.last`` + to_be_visible() check flaky in CI; the URL
    # is the deterministic signal of what this test actually verifies.
    tilde_link.click()
    page.wait_for_url(re.compile(r"[?&]file=README\.md(?:&|$)"), timeout=15_000)
    # Secondary confirmation the viewer mounted on the resolved file. to_contain_text
    # auto-waits on text content without requiring the flaky visibility state.
    expect(page.get_by_test_id("file-viewer").last).to_contain_text(_ROOT_FILE, timeout=15_000)

    # Clicking the outside-workspace link opens the viewer on the
    # host-absolute path itself (?file=%2Fetc%2Fhosts) — the base=host wire
    # form end to end, not a workspace-relative mangling of it.
    hosts_link.click()
    page.wait_for_url(re.compile(r"[?&]file=%2Fetc%2Fhosts(?:&|$)"), timeout=15_000)
    expect(page.get_by_test_id("file-viewer").last).to_contain_text("localhost", timeout=15_000)

    page.get_by_role("button", name=_DOT_SLASH_LINK_TEXT, exact=True).click()
    page.wait_for_url(re.compile(r"[?&]file=README\.md(?:&|$)"), timeout=15_000)
    expect(page.get_by_test_id("file-viewer").last).to_contain_text(
        "Workspace-root file for the e2e link test.", timeout=15_000
    )
    expect(page.get_by_text("doesn't resolve to an openable file path")).to_have_count(0)


def test_chat_link_opens_file_beyond_first_large_directory_page(
    page: Page,
    live_server: str,
    runner_id: str,
    tmp_path: Path,
) -> None:
    large = tmp_path / "large"
    large.mkdir()
    for i in range(500):
        (large / (f"{i:04d}-" + "x" * 180 + ".txt")).touch()
    target = large / "zzzz-target.md"
    target.write_text("# File beyond the first page\n")

    create_resp = post_operator_session(
        httpx.post, f"{live_server}/v1/sessions", _agent_bundle(str(tmp_path)), timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]
    try:
        bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)
        event_resp = httpx.post(
            f"{live_server}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {"agent": _AGENT_NAME, "text": "See `large/zzzz-target.md`."},
            },
            timeout=10.0,
        )
        event_resp.raise_for_status()

        page.goto(f"{live_server}/c/{session_id}")
        link = page.get_by_role("button", name="large/zzzz-target.md")
        expect(link).to_be_visible(timeout=30_000)
        link.click()
        page.wait_for_url(re.compile(r"[?&]file=large%2Fzzzz-target\.md(?:&|$)"))
        expect(page.get_by_test_id("file-viewer").last).to_contain_text(
            "File beyond the first page"
        )
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


def test_chat_link_to_folder_browses_it_in_files_tree(
    request: pytest.FixtureRequest,
    live_server: str,
    runner_id: str,
    tmp_path: Path,
) -> None:
    """A chat link to an existing folder opens it in the Files tree, not a "wasn't found" toast."""
    folder = tmp_path / "experimental" / "data" / "mobile-touch-targets"
    folder.mkdir(parents=True)
    (folder / "touch-targets.md").write_text("# Touch targets\n")

    create_resp = post_operator_session(
        httpx.post, f"{live_server}/v1/sessions", _agent_bundle(str(tmp_path)), timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]
    try:
        bind_session_runner(httpx.patch, live_server, session_id, runner_id, timeout=10.0)
        env_resp = httpx.get(
            f"{live_server}/v1/sessions/{session_id}/resources/environments/default",
            timeout=10.0,
        )
        env_resp.raise_for_status()
        root = env_resp.json()["metadata"]["root"]
        link_target = f"{root}/experimental/data/mobile-touch-targets"
        event_resp = httpx.post(
            f"{live_server}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {
                    "agent": _AGENT_NAME,
                    "text": f"Results are in [mobile-touch-targets]({link_target}).",
                },
            },
            timeout=10.0,
        )
        event_resp.raise_for_status()

        page: Page = request.getfixturevalue("page")
        page.goto(f"{live_server}/c/{session_id}")
        link = page.get_by_role("button", name="mobile-touch-targets", exact=True)
        expect(link).to_be_visible(timeout=30_000)
        link.click()

        rail = page.get_by_role("complementary", name="Workspace")
        expect(rail.get_by_text("touch-targets.md")).to_be_visible(timeout=30_000)
        expect(page.get_by_text("wasn't found")).to_have_count(0)
    finally:
        httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)


# A phone-sized touch context: no hover affordance exists there, so a file
# link that does not react to a tap reads as simply broken.
_MOBILE_CTX = {
    "viewport": {"width": 390, "height": 844},
    "has_touch": True,
    "is_mobile": True,
    "user_agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
}


def test_chat_file_link_opens_on_mobile_tap(
    browser: Browser,
    linkify_session: tuple[str, str, str, str],
) -> None:
    """A tap on a chat file link opens the FileViewer in a touch viewport.

    The tap-path of the same journey: the outside-workspace link must react
    to a touch tap (mobile has no hover tooltip to fall back on), opening the
    viewer on the host-absolute path.
    """
    base_url, session_id, _tilde_path, _abs_path = linkify_session
    ctx = browser.new_context(**_MOBILE_CTX)
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/c/{session_id}")
        hosts_link = page.get_by_role("button", name="/etc/hosts")
        expect(hosts_link.first).to_be_visible(timeout=30_000)
        hosts_link.first.tap()
        page.wait_for_url(re.compile(r"[?&]file=%2Fetc%2Fhosts(?:&|$)"), timeout=15_000)
        expect(page.get_by_test_id("file-viewer").last).to_contain_text(
            "localhost", timeout=15_000
        )
    finally:
        ctx.close()
