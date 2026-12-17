"""Guard disk-pressure thresholds across percentage and absolute-size limits."""

import pytest

from omnigent.host.disk_status import disk_level


# The boundary grid guards strict thresholds and GiB caps that are easy to confuse.
@pytest.mark.parametrize(
    "total_gib,free_gib,expected",
    [
        (100, 10, 0),
        (100, 10 - 1 / 1024**3, 1),
        (100, 3, 1),
        (100, 3 - 1 / 1024**3, 2),
        (100, 0, 2),
        (4000, 100, 0),
        (4000, 100 - 1 / 1024**3, 1),
        (4000, 20, 1),
        (4000, 20 - 1 / 1024**3, 2),
        (4000, 0, 2),
    ],
)
def test_disk_threshold_grid(total_gib: float, free_gib: float, expected: int) -> None:
    assert disk_level(int(free_gib * 1024**3), int(total_gib * 1024**3)) == expected


# A long-lived daemon must not retain unsupported or unlimited workspace paths.
@pytest.mark.parametrize("supported,expected", [(False, 0), (True, 64)])
def test_workspace_path_accumulation_is_bounded(tmp_path, supported: bool, expected: int) -> None:
    from omnigent.host.connect import HostProcess
    from omnigent.host.frames import SERVER_CAP_DISK_STATUS
    from omnigent.host.identity import HostIdentity

    host = HostProcess(
        HostIdentity(host_id="disk-path-grid", name="example-host"),
        "http://localhost:8000",
        interactive_shells=["bash"],
    )
    host._server_capabilities = frozenset({SERVER_CAP_DISK_STATUS}) if supported else frozenset()
    for index in range(1024):
        host._remember_disk_path(tmp_path / str(index))
    assert len(host._disk_paths) == expected
