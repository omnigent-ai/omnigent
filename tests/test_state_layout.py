"""Which directories Omnigent picks for config, data, state and cache."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent import state_layout
from omnigent._platform import IS_POSIX

pytestmark = pytest.mark.skipif(not IS_POSIX, reason="Windows always uses ~/.omnigent")

_LAYOUT_ENV = (
    "OMNIGENT_CONFIG_HOME",
    "OMNIGENT_DATA_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home directory with no layout variables set."""
    for name in _LAYOUT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _resolved() -> tuple[Path, Path, Path, Path]:
    return (
        state_layout.default_config_dir(),
        state_layout.data_dir(),
        state_layout.state_dir(),
        state_layout.cache_dir(),
    )


def _xdg_defaults(home: Path) -> tuple[Path, Path, Path, Path]:
    return (
        home / ".config" / "omnigent",
        home / ".local" / "share" / "omnigent",
        home / ".local" / "state" / "omnigent",
        home / ".cache" / "omnigent",
    )


def _legacy(home: Path) -> tuple[Path, Path, Path, Path]:
    tree = home / ".omnigent"
    return (tree, tree, tree, tree / "cache")


def test_new_install_uses_the_xdg_defaults(home: Path) -> None:
    assert _resolved() == _xdg_defaults(home)


def test_resolving_creates_nothing(home: Path) -> None:
    _resolved()
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("name", [".omnigent", ".omnigents", ".omniagents"])
def test_existing_install_keeps_the_single_tree(home: Path, name: str) -> None:
    """Pre-rename directories count: the CLI moves them to ``~/.omnigent``."""
    (home / name).mkdir()
    assert _resolved() == _legacy(home)


def test_symlinked_legacy_directory_keeps_the_single_tree(home: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (home / ".omnigent").symlink_to(target)
    assert _resolved() == _legacy(home)


@pytest.mark.parametrize(
    "marker", [".local/share/omnigent/chat.db", ".config/omnigent/config.yaml"]
)
def test_legacy_directory_created_later_does_not_hide_an_xdg_install(
    home: Path, marker: str
) -> None:
    """Project config written while working in the home directory creates ``~/.omnigent``."""
    path = home / marker
    path.parent.mkdir(parents=True)
    path.touch()
    (home / ".omnigent").mkdir()
    assert _resolved() == _xdg_defaults(home)


def test_directories_legacy_installs_also_have_do_not_select_xdg(home: Path) -> None:
    (home / ".omnigent").mkdir()
    (home / ".config" / "omnigent" / "azure-devops").mkdir(parents=True)
    (home / ".cache" / "omnigent" / "model-catalog").mkdir(parents=True)
    assert _resolved() == _legacy(home)


def test_xdg_variables_move_each_category(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{kind}_HOME", str(tmp_path / kind.lower()))
    assert _resolved() == tuple(
        tmp_path / kind / "omnigent" for kind in ("config", "data", "state", "cache")
    )


@pytest.mark.parametrize("value", ["", "relative/dir"])
def test_invalid_xdg_values_fall_back_to_the_defaults(
    home: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
        monkeypatch.setenv(f"XDG_{kind}_HOME", value)
    assert _resolved() == _xdg_defaults(home)


@pytest.mark.parametrize("legacy", [False, True])
def test_data_dir_override_keeps_runtime_files_in_one_tree(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    """The override moves data, state and cache together, but never config."""
    if legacy:
        (home / ".omnigent").mkdir()
    override = tmp_path / "override"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(override))
    config = (_legacy(home) if legacy else _xdg_defaults(home))[0]
    assert _resolved() == (config, override, override, override / "cache")


def test_override_at_the_xdg_data_directory_keeps_the_existing_config(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pointing the override there was possible before; config stayed in ``~/.omnigent``."""
    data = home / ".local" / "share" / "omnigent"
    data.mkdir(parents=True)
    (home / ".omnigent").mkdir()
    monkeypatch.setenv("OMNIGENT_DATA_DIR", "~/.local/share/omnigent")
    assert _resolved() == (home / ".omnigent", data, data, data / "cache")


def test_override_at_the_legacy_directory_keeps_config_there_from_the_start(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise config would move as soon as the first process creates the directory."""
    tree = home / ".omnigent"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tree))
    before = _resolved()
    tree.mkdir()
    assert before == _resolved() == _legacy(home)


def test_default_data_dir_ignores_the_override(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "override"))
    assert state_layout.default_data_dir() == _xdg_defaults(home)[1]
