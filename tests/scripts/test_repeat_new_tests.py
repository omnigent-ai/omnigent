"""The check that repeats new and changed tests in a pull request."""

from __future__ import annotations

import importlib
import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts/ci"

_BEFORE = """import os
from pathlib import Path
import unittest
import pytest

def test_untouched():
    assert False

@pytest.mark.parametrize("value", [1])
def test_new_case(value):
    assert value == 1

def test_removed_setup():
    value = 1
    value = 2
    assert value == 1
"""
_AFTER = (
    _BEFORE.replace("[1]", "[1, 2]").replace("    value = 2\n", "")
    + """
class Base(unittest.TestCase):
    pass

class Inherited(Base):
    def test_inherited(self):
        assert False

class Helper:
    def test_connection(self):
        pass

class TestAdded:
    @pytest.mark.flaky(reruns=2)
    def test_flaky(self):
        marker = Path("marker")
        if not marker.exists():
            marker.touch()
            pytest.fail("every other attempt")
        marker.unlink()

    def test_crash(self):
        Path(os.environ["PYTEST_XDIST_WORKER"]).touch()
        crash = Path("crash")
        if crash.exists():
            os._exit(0)
        crash.touch()
"""
)


def test_warns_about_new_tests_that_fail_when_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    script = importlib.import_module("repeat_new_tests")
    monkeypatch.setattr(script, "RUNS", 3)
    monkeypatch.setattr(script, "PARALLEL_RUNS", 1)
    monkeypatch.setattr("sys.argv", ["repeat_new_tests.py", "HEAD^"])
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:structlog_config")
    monkeypatch.chdir(tmp_path)
    git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    module = tmp_path / "tests/unit/test_sample.py"
    module.parent.mkdir(parents=True)
    for text in (_BEFORE, _AFTER):
        module.write_text(text)
        subprocess.run([*git, "add", "tests"], check=True)
        subprocess.run([*git, "commit", "-qm", "change"], check=True)

    module.with_name("test_unimportable.py").write_text("import missing\n\ndef test_x(): pass\n")
    subprocess.run([*git, "add", "tests"], check=True)
    subprocess.run([*git, "commit", "-q", "--amend", "--no-edit"], check=True)

    script.main()

    assert sorted(path.name for path in tmp_path.glob("gw*")) == ["gw0", "gw1", "gw2"]
    output = capsys.readouterr().out.splitlines()
    assert "Repeated 5 tests 1-3 times." in output
    path = "tests/unit/test_sample.py"
    assert [line for line in output if "::warning" in line] == [
        "::warning title=Some new tests were not repeated::pytest could not collect them",
        "::warning title=Repeat stopped early::pytest exited with code 0",
        "::warning title=Repeat stopped early::pytest exited with code 0",
        f"::warning file={path},line=21,title=Possibly flaky test::"
        f"{path}::Inherited::test_inherited failed 3 of 3 repeats: assert False",
        f"::warning file={path},line=30,title=Possibly flaky test::"
        f"{path}::TestAdded::test_flaky failed 2 of 3 repeats: Failed: every other attempt",
        f"::warning file={path},line=10,title=Possibly flaky test::"
        f"{path}::test_new_case[2] failed 3 of 3 repeats: assert 2 == 1",
    ]
