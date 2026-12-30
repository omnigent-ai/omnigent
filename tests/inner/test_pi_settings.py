"""Tests for managed Pi agent dir seeding (extensions / packages)."""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.inner import pi_settings
from omnigent.inner.pi_settings import prepare_managed_pi_agent_dir


def test_prepare_managed_pi_agent_dir_copies_settings_and_symlinks_npm(
    tmp_path: Path,
) -> None:
    """Gateway managed dir gets global settings metadata and npm install tree."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / "settings.json").write_text(
        json.dumps(
            {
                "extensions": ["/tmp/my-ext.ts"],
                "packages": ["npm:@foo/bar"],
            }
        ),
        encoding="utf-8",
    )
    npm_dir = global_agent / "npm" / "foo"
    npm_dir.mkdir(parents=True)

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "models.json").write_text("{}", encoding="utf-8")

    prepare_managed_pi_agent_dir(
        managed,
        overlay={"retry": {"maxRetries": 5}},
        global_agent_dir=global_agent,
    )

    written = json.loads((managed / "settings.json").read_text(encoding="utf-8"))
    assert written["extensions"] == ["/tmp/my-ext.ts"]
    assert written["packages"] == ["npm:@foo/bar"]
    assert written["retry"] == {"maxRetries": 5}
    assert (managed / "npm").is_symlink()
    assert (managed / "npm").resolve() == (global_agent / "npm").resolve()


def test_prepare_managed_pi_agent_dir_empty_global_writes_overlay_only(
    tmp_path: Path,
) -> None:
    """Missing global settings still writes the Omnigent overlay."""
    global_agent = tmp_path / "empty-global"
    global_agent.mkdir()
    managed = tmp_path / "managed"
    managed.mkdir()

    prepare_managed_pi_agent_dir(
        managed,
        overlay={"retry": {"enabled": True}},
        global_agent_dir=global_agent,
    )

    written = json.loads((managed / "settings.json").read_text(encoding="utf-8"))
    assert written == {"retry": {"enabled": True}}


def test_prepare_managed_pi_agent_dir_deep_merges_nested_overlay(tmp_path: Path) -> None:
    """Nested settings (e.g. compaction) merge like Pi project overrides."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / "settings.json").write_text(
        json.dumps({"compaction": {"enabled": True, "reserveTokens": 16384}}),
        encoding="utf-8",
    )
    managed = tmp_path / "managed"
    managed.mkdir()

    prepare_managed_pi_agent_dir(
        managed,
        overlay={"compaction": {"reserveTokens": 8192}},
        global_agent_dir=global_agent,
    )

    written = json.loads((managed / "settings.json").read_text(encoding="utf-8"))
    assert written["compaction"] == {
        "enabled": True,
        "reserveTokens": 8192,
    }


def test_prepare_managed_pi_agent_dir_links_only_supported_resources(tmp_path: Path) -> None:
    """Supported resources and context files are linked; prompts and session state are not."""
    global_agent = tmp_path / "global-agent"
    for directory in (
        "npm",
        "git",
        "skills/review",
        "extensions",
        "prompts",
        "themes",
        "sessions",
    ):
        (global_agent / directory).mkdir(parents=True)
    for name in (
        "mcp.json",
        "mcp-auth.json",
        "keybindings.json",
        "trust.json",
        "auth.json",
        "models.json",
        "AGENTS.override.md",
        "AGENTS.md",
        "CLAUDE.md",
        "SYSTEM.md",
        "APPEND_SYSTEM.md",
    ):
        (global_agent / name).write_text("{}", encoding="utf-8")
    managed = tmp_path / "managed"
    managed.mkdir()

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)

    for name in (
        "npm",
        "git",
        "mcp.json",
        "mcp-auth.json",
        "skills",
        "extensions",
        "prompts",
        "themes",
        "keybindings.json",
        "trust.json",
        "AGENTS.override.md",
        "AGENTS.md",
        "CLAUDE.md",
    ):
        assert (managed / name).readlink() == global_agent / name
    for name in (
        "sessions",
        "auth.json",
        "models.json",
        "SYSTEM.md",
        "APPEND_SYSTEM.md",
    ):
        assert not (managed / name).exists(), name
    assert not (managed / "settings.json").is_symlink()


def test_prepare_managed_pi_agent_dir_replaces_stale_links_on_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed session drops links to a previous root or removed source but keeps its files."""
    previous_root = tmp_path / "previous-agent"
    previous_root.mkdir()
    (previous_root / "mcp.json").write_text("{}", encoding="utf-8")
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / "mcp.json").write_text("{}", encoding="utf-8")
    (global_agent / "mcp-auth.json").write_text("{}", encoding="utf-8")
    (global_agent / "trust.json").write_text("{}", encoding="utf-8")

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "mcp.json").symlink_to(previous_root / "mcp.json")
    (managed / "mcp-auth.json").symlink_to(tmp_path / "removed-auth.json")
    (managed / "git").symlink_to(global_agent / "git", target_is_directory=True)
    (managed / "npm").mkdir()
    (managed / "trust.json").write_text('{"/projects/repo": true}', encoding="utf-8")
    inspected_stores: list[Path] = []
    can_use_trust_store = pi_settings._pi_can_use_trust_store
    monkeypatch.setattr(
        pi_settings,
        "_pi_can_use_trust_store",
        lambda path: inspected_stores.append(path) or can_use_trust_store(path),
    )

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)

    assert (managed / "mcp.json").readlink() == global_agent / "mcp.json"
    assert (managed / "mcp-auth.json").readlink() == global_agent / "mcp-auth.json"
    assert not (managed / "git").is_symlink() and not (managed / "git").exists()
    assert not (managed / "npm").is_symlink() and (managed / "npm").is_dir()
    assert not (managed / "trust.json").is_symlink()
    assert (managed / "trust.json").read_text(encoding="utf-8") == '{"/projects/repo": true}'
    # The session's own store is kept without reading the user's.
    assert inspected_stores == []


def test_prepare_managed_pi_agent_dir_keeps_links_resolving_to_the_source(tmp_path: Path) -> None:
    """A link to an alias of its source (as AGENTS.MD is on macOS) is not replaced."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / "AGENTS.md").write_text("global", encoding="utf-8")
    alias = tmp_path / "alias.md"
    alias.symlink_to(global_agent / "AGENTS.md")
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "AGENTS.md").symlink_to(alias)

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)

    assert (managed / "AGENTS.md").readlink() == alias


def test_prepare_managed_pi_agent_dir_links_trust_store_before_pi_creates_it(
    tmp_path: Path,
) -> None:
    """A trust answer in one session is saved where the next session reads it."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    first_session = tmp_path / "first-session"

    # Resuming before any answer prepares the dir again while the link is dangling.
    for _ in range(2):
        prepare_managed_pi_agent_dir(first_session, global_agent_dir=global_agent)
    # Pi saves a project-trust answer with a plain write to <agent dir>/trust.json.
    (first_session / "trust.json").write_text('{"/projects/repo": true}\n', encoding="utf-8")
    next_session = tmp_path / "next-session"
    prepare_managed_pi_agent_dir(next_session, global_agent_dir=global_agent)

    assert (first_session / "trust.json").readlink() == global_agent / "trust.json"
    assert (next_session / "trust.json").read_text(encoding="utf-8") == (
        '{"/projects/repo": true}\n'
    )


@pytest.mark.parametrize("store_is_link", [False, True])
def test_prepare_managed_pi_agent_dir_links_trust_store_pi_reads_with_bom_and_nulls(
    tmp_path: Path, store_is_link: bool
) -> None:
    """Pi strips a byte-order mark, accepts null decisions and follows a link to a file."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    contents = tmp_path / "dotfiles-trust.json" if store_is_link else global_agent / "trust.json"
    contents.write_text('\ufeff{"/projects/repo": null}', encoding="utf-8")
    if store_is_link:
        (global_agent / "trust.json").symlink_to(contents)
    managed = tmp_path / "managed"

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)

    assert (managed / "trust.json").readlink() == global_agent / "trust.json"


_SKIP_UNLESS_PERMISSIONS_APPLY = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="file permissions do not restrict this user",
)


def _write_store(contents: str, mode: int = 0o600) -> Callable[[Path], None]:
    def write(store: Path) -> None:
        store.write_text(contents, encoding="utf-8")
        store.chmod(mode)

    return write


def _link_store_into_missing_dir(store: Path) -> None:
    store.symlink_to(store.parent / "missing" / "trust.json")


def _link_store_to_itself(store: Path) -> None:
    store.symlink_to(store)


def _tree_state(root: Path) -> list[tuple[str, int, int, int]]:
    """*root* and every entry under it with its lstat, to show nothing there changed."""
    entries: list[tuple[str, int, int, int]] = []
    if os.path.lexists(root):
        stat = root.lstat()
        entries.append((".", stat.st_mode, stat.st_size, stat.st_mtime_ns))
    for directory, dir_names, file_names in os.walk(root):
        for name in [*dir_names, *file_names]:
            entry = Path(directory) / name
            stat = entry.lstat()
            entries.append(
                (str(entry.relative_to(root)), stat.st_mode, stat.st_size, stat.st_mtime_ns)
            )
    return sorted(entries)


@pytest.mark.parametrize(
    ("agent_dir_mode", "make_store"),
    [
        pytest.param(None, None, id="missing-agent-dir"),
        pytest.param(0o500, None, id="read-only-agent-dir", marks=_SKIP_UNLESS_PERMISSIONS_APPLY),
        pytest.param(
            0o700,
            _write_store("{}", mode=0o444),
            id="read-only-store",
            marks=_SKIP_UNLESS_PERMISSIONS_APPLY,
        ),
        pytest.param(
            0o700,
            _write_store("{}", mode=0o000),
            id="unreadable-store",
            marks=_SKIP_UNLESS_PERMISSIONS_APPLY,
        ),
        pytest.param(0o700, _write_store("{not json"), id="malformed-store"),
        pytest.param(0o700, _write_store("[]"), id="non-object-store"),
        pytest.param(0o700, _write_store('{"/projects/repo": 1}'), id="non-boolean-decision"),
        pytest.param(0o700, _write_store("[" * 100_000 + "]" * 100_000), id="deeply-nested-store"),
        pytest.param(0o700, _link_store_into_missing_dir, id="dangling-store-link"),
        pytest.param(0o700, _link_store_to_itself, id="looping-store-link"),
    ],
)
def test_prepare_managed_pi_agent_dir_keeps_trust_store_local_when_pi_cannot_use_it(
    tmp_path: Path, agent_dir_mode: int | None, make_store: Callable[[Path], None] | None
) -> None:
    """Pi exits when it cannot read or save its trust store, so that store is not linked."""
    global_agent = tmp_path / "global-agent"
    store = global_agent / "trust.json"
    if agent_dir_mode is not None:
        global_agent.mkdir()
        if make_store is not None:
            make_store(store)
        global_agent.chmod(agent_dir_mode)
    managed = tmp_path / "managed"
    managed.mkdir()
    # A session resumed after the store became unusable drops its earlier link.
    (managed / "trust.json").symlink_to(store)
    user_agent_before = _tree_state(global_agent)

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)
    assert not (managed / "trust.json").is_symlink()
    # Pi then keeps this session's answer in a file of its own.
    (managed / "trust.json").write_text('{"/projects/repo": true}', encoding="utf-8")

    assert (managed / "trust.json").read_text(encoding="utf-8") == '{"/projects/repo": true}'
    assert _tree_state(global_agent) == user_agent_before


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX-only")
@pytest.mark.parametrize("store_kind", ["fifo", "link-to-fifo", "fifo-holding-a-store"])
def test_prepare_managed_pi_agent_dir_does_not_read_a_fifo_trust_store(
    tmp_path: Path, store_kind: str
) -> None:
    """A FIFO at, or linked from, the trust store path would block a read and stall the runner."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    store = global_agent / "trust.json"
    pipe = tmp_path / "pipe" if store_kind == "link-to-fifo" else store
    os.mkfifo(pipe)
    if store_kind == "link-to-fifo":
        store.symlink_to(pipe)
    held_writer = None
    if store_kind == "fifo-holding-a-store":
        # Data a non-blocking read would get, so only the regular-file check refuses it.
        held_writer = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        os.write(held_writer, b'{"/projects/repo": true}')
    managed = tmp_path / "managed"
    preparing = threading.Thread(
        target=prepare_managed_pi_agent_dir,
        args=(managed,),
        kwargs={"global_agent_dir": global_agent},
        daemon=True,
    )

    try:
        preparing.start()
        preparing.join(timeout=30)
        stalled = preparing.is_alive()
        if stalled:
            # Give a reader blocked on the pipe a writer so the thread can finish.
            with contextlib.suppress(OSError):
                os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
    finally:
        if held_writer is not None:
            os.close(held_writer)

    assert not stalled
    assert not (managed / "trust.json").is_symlink()


@pytest.mark.parametrize("name", ["AGENTS.MD", "CLAUDE.MD"])
def test_prepare_managed_pi_agent_dir_links_uppercase_context_files(
    tmp_path: Path, name: str
) -> None:
    """Pi also reads uppercase context file names from the global agent dir."""
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / name).write_text("global", encoding="utf-8")
    managed = tmp_path / "managed"
    managed.mkdir()

    prepare_managed_pi_agent_dir(managed, global_agent_dir=global_agent)

    assert (managed / name).is_symlink()
    assert (managed / name).samefile(global_agent / name)


@pytest.mark.parametrize("parent_relative_root", [False, True])
def test_relative_settings_keep_their_original_root(
    tmp_path: Path, parent_relative_root: bool
) -> None:
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    settings = {
        "extensions": [
            "./custom/demo.js",
            "!custom/disabled.js",
            "-extensions/off.js",
            "-builtin:mcp",
            "-" + str(global_agent / "extensions/disabled.js"),
        ],
        "skills": ["../shared-skills", "/absolute/skills", "~/skills"],
        "packages": [
            "npm:@example/package",
            "./local-package",
            {"source": "../package", "skills": []},
        ],
    }
    settings_path = global_agent / "settings.json"
    settings_path.write_text(json.dumps(settings))
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "settings.json").symlink_to(settings_path)

    (tmp_path / "workspace").mkdir()
    root = tmp_path / "workspace/../global-agent" if parent_relative_root else global_agent
    prepare_managed_pi_agent_dir(managed, global_agent_dir=root)

    written = json.loads((managed / "settings.json").read_text())
    assert written["extensions"] == [
        str(global_agent / "custom/demo.js"),
        "!custom/disabled.js",
        "!" + str(global_agent / "custom/disabled.js"),
        "-extensions/off.js",
        "-" + str(global_agent / "extensions/off.js"),
        "-builtin:mcp",
        "-" + str(global_agent / "extensions/disabled.js"),
        "-" + str(managed / "extensions/disabled.js"),
    ]
    assert written["skills"] == [
        str(global_agent / "../shared-skills"),
        "/absolute/skills",
        "~/skills",
    ]
    assert written["packages"] == [
        "npm:@example/package",
        str(global_agent / "local-package"),
        {"source": str(global_agent / "../package"), "skills": []},
    ]
    assert json.loads(settings_path.read_text()) == settings
    assert not (managed / "settings.json").is_symlink()


@pytest.mark.parametrize("content", [b"{invalid", b"[]", b"\xff"])
def test_invalid_settings_do_not_hide_resources(tmp_path: Path, content: bytes) -> None:
    global_agent = tmp_path / "global-agent"
    global_agent.mkdir()
    (global_agent / "settings.json").write_bytes(content)
    (global_agent / "mcp.json").write_text("{malformed; Pi validates this}")
    managed = tmp_path / "managed"

    prepare_managed_pi_agent_dir(
        managed, global_agent_dir=global_agent, overlay={"retry": {"enabled": True}}
    )

    assert json.loads((managed / "settings.json").read_text()) == {"retry": {"enabled": True}}
    assert (managed / "mcp.json").is_symlink()


def test_source_is_never_rewritten_in_place(tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}")
    prepare_managed_pi_agent_dir(
        tmp_path, global_agent_dir=tmp_path, overlay={"retry": {"enabled": True}}
    )
    assert settings_path.read_text() == "{}"
