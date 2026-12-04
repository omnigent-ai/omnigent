"""``dev/branch-server.sh down`` stops processes left from its run, and only those."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "dev" / "branch-server.sh"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bash") is None,
    reason="reads /proc environments",
)


def _run_dir(root: Path, name: str) -> Path:
    run = root / f"omnigent-branch-{name}"
    (run / "data").mkdir(parents=True)
    (run / "state").write_text("SERVER_PID=\nHOST_PID=\n")
    return run


def _daemon(run: Path) -> subprocess.Popen[bytes]:
    """A process that left every group, as an agent's tmux server does, from *run*."""
    env = {**os.environ, "OMNIGENT_DATA_DIR": f"{run}/data"}
    return subprocess.Popen(["sleep", "300"], env=env, start_new_session=True)


def test_down_stops_its_runs_leftover_processes_and_leaves_other_runs_alone(tmp_path):
    mine, other = _run_dir(tmp_path, "mine"), _run_dir(tmp_path, "other")
    # A run whose name only starts like this one's must not match it either.
    prefix_sibling = _run_dir(tmp_path, "mine-2")
    leftover = _daemon(mine)
    kept = [_daemon(other), _daemon(prefix_sibling)]
    try:
        result = subprocess.run(
            ["bash", str(SCRIPT), "down", str(mine)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "stopping 1 leftover process(es)" in result.stderr
        assert leftover.wait(timeout=15) is not None
        assert not mine.exists()
        # custom-lint: disable-next=sleep-then-assert -- a stray signal needs a moment to land
        time.sleep(0.2)
        assert all(process.poll() is None for process in kept)
    finally:
        for process in [leftover, *kept]:
            if process.poll() is None:
                process.kill()
                process.wait()
