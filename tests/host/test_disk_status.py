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
