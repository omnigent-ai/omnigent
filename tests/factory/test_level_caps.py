"""The cap parser accepts only the server's supported access levels."""

import pytest

from omnigent.errors import OmnigentError
from omnigent.factory.notifications import read_level_cap
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ


@pytest.mark.parametrize("cap", [LEVEL_READ, LEVEL_EDIT])
def test_supported_caps_are_read(cap: int) -> None:
    assert read_level_cap(str(cap)) == cap


@pytest.mark.parametrize("written", ["", "editor", "0", str(LEVEL_MANAGE), str(LEVEL_OWNER)])
def test_an_unreadable_cap_refuses(written: str) -> None:
    with pytest.raises(OmnigentError, match="can't be read"):
        read_level_cap(written)
